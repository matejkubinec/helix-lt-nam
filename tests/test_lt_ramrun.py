"""Helix LT 3.80.0 RAM-boot offline tests + Unicorn Cortex-M4 emulation of the real
patched LT read_blocks/write_blocks with tools/ramboot/ramboot-hook-lt.bin.

Set HELIX_LT_HXF=/path/to/Helix_LT_v3.80.0_0x7d01f5efb.hxf (or place it in repo root)
to run the firmware-dependent planning and Unicorn emulation tests.
"""
import os
import struct
import sys
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "helix-lt"))

import hxf_ram  # noqa: E402
import l6ia  # noqa: E402

STOCK_DEFAULT = ROOT / "Helix_LT_v3.80.0_0x7d01f5efb.hxf"


def lt_stock():
    p = os.environ.get("HELIX_LT_HXF")
    if p and os.path.isfile(p):
        return p
    if STOCK_DEFAULT.is_file():
        return str(STOCK_DEFAULT)
    pytest.skip("stock Helix_LT_v3.80.0_0x7d01f5efb.hxf not present")


def test_lt_hook_header():
    hook = (ROOT / "tools/ramboot/ramboot-hook-lt.bin").read_bytes()
    magic, ver, rhook, whook = struct.unpack_from("<4I", hook, 0)
    assert (magic, ver) == (hxf_ram.HOOK_MAGIC, 1)
    assert hxf_ram.LT_HOOK_BASE <= (rhook & ~1) < hxf_ram.LT_STAGE_BASE
    assert hxf_ram.LT_HOOK_BASE <= (whook & ~1) < hxf_ram.LT_STAGE_BASE
    assert (rhook & 1) == 1 and (whook & 1) == 1


def test_lt_plan_stock_and_canary(tmp_path):
    stock = lt_stock()
    # 1. Stock against stock: 0 overlay sectors, valid 4-segment layout
    regions, checks, summary = hxf_ram.plan(stock, stock)
    assert summary["unit"] == "Helix LT"
    assert summary["entry"] == 0x100000E5
    assert summary["changed"] == []
    assert summary["overlay_sectors"] == 0
    assert summary["layout"] == (hxf_ram.LT_HOOK_BASE, hxf_ram.LT_STAGE_BASE, hxf_ram.LT_DESC, hxf_ram.LT_FREE_END)
    assert summary["end"] <= hxf_ram.LT_STAGE_BASE
    assert checks == []

    # Check boot descriptor
    desc = dict((a, b) for a, b, _ in regions)[hxf_ram.LT_DESC]
    magic, entry, ncopies, param = struct.unpack_from("<4I", desc, 0)
    assert magic == hxf_ram.DESC_MAGIC
    assert entry == 0x100000E5
    assert ncopies == 3  # seg0 (0x10000000), seg1 (0x10088a10), seg3 (0x20000000)
    assert param == 0x1008025C


def test_lt_plan_synthetic_overlay_and_subheader(tmp_path):
    """Modifying Entry 2 (SHARC LDR) adds both changed payload sectors AND the updated
    little-endian 512-byte sub-header at PART_START[2] (0x8006) to the overlay."""
    stock = lt_stock()
    import hxf
    raw = Path(stock).read_bytes()
    ch = {c: b for c, p, s, b in hxf._chunks(raw)}
    l6 = zlib.decompress(ch[b"data"])
    ents = l6ia.parse(l6)

    # Patch first 4 bytes of Entry 2 payload and append 16 bytes (grows Entry 2!)
    e2 = bytearray(l6ia.swap32(l6[ents[2]["payload_off"]: ents[2]["payload_off"] + ents[2]["payload_len"]]))
    e2[0:4] = b"NAML"
    e2.extend(b"\xAA\xBB\xCC\xDD" * 4)
    new_l6, _, _ = l6ia.rebuild_archive(l6, {2: bytes(e2)})
    mod_path = tmp_path / "mod_e2.l6ia"
    mod_path.write_bytes(new_l6)

    regions, checks, summary = hxf_ram.plan(str(mod_path), stock)
    assert [i for i, *_ in summary["changed"]] == [2]
    # Sub-header (0x8006) + first payload sector (0x8007) + last sector (grew by 16B)
    assert summary["overlay_sectors"] >= 3
    assert summary["end"] <= hxf_ram.LT_STAGE_BASE
    assert len(checks) == 1 and checks[0][0] == 0x8007 and checks[0][3] == 2


def test_lt_hook_unicorn_emulation(tmp_path):
    """Run the REAL patched Helix LT read_blocks/write_blocks + ramboot-hook-lt.bin in Unicorn."""
    unicorn = pytest.importorskip("unicorn", reason="no unicorn")
    from unicorn import arm_const as A

    stock = lt_stock()
    import hxf
    raw = Path(stock).read_bytes()
    ch = {c: b for c, p, s, b in hxf._chunks(raw)}
    l6 = zlib.decompress(ch[b"data"])
    ents = l6ia.parse(l6)

    # Modify Entry 2 sector 0 (0x8007) -> also updates sub-header at 0x8006
    e2_orig = l6ia.swap32(l6[ents[2]["payload_off"]: ents[2]["payload_off"] + ents[2]["payload_len"]])
    e2_mod = bytearray(e2_orig)
    e2_mod[0:512] = bytes([(i * 7 + 3) & 0xFF for i in range(512)])
    new_l6, _, _ = l6ia.rebuild_archive(l6, {2: bytes(e2_mod)})
    mod_path = tmp_path / "mod_e2_emu.l6ia"
    mod_path.write_bytes(new_l6)

    regions, _, summary = hxf_ram.plan(str(mod_path), stock, writes="ram", pool_sectors=64)
    by_addr = {a: b for a, b, _ in regions}
    hook_region = by_addr[hxf_ram.LT_HOOK_BASE]
    desc = by_addr[hxf_ram.LT_DESC]

    # Locate staged seg0 (dst == 0x10000000)
    _, _, ncopies, _ = struct.unpack_from("<4I", desc, 0)
    seg0_bytes = None
    for k in range(ncopies):
        dst, src, ln = struct.unpack_from("<3I", desc, 16 + 12 * k)
        if dst == 0x10000000:
            seg0_bytes = by_addr[src][:ln]
    assert seg0_bytes is not None

    # Set up Unicorn Cortex-M4 with seg0, card struct, SDRAM hook/overlay/pool, stack & IO buffer
    uc = unicorn.Uc(unicorn.UC_ARCH_ARM, unicorn.UC_MODE_THUMB | unicorn.UC_MODE_MCLASS)
    uc.mem_map(0x10000000, 0x00020000)     # SRAM0 (seg0)
    uc.mem_map(0x10080000, 0x00012000)     # SRAM1 (card struct + stack)
    uc.mem_map(0x29900000, 0x00480000)     # SDRAM hook + overlay + write pool
    uc.mem_map(0x29E00000, 0x00010000)     # test scratch buffers + return sentinel

    uc.mem_write(0x10000000, seg0_bytes)
    uc.mem_write(hxf_ram.LT_HOOK_BASE, hook_region)

    RETURN = 0x29E0F000
    STACK = 0x10091000
    BUF = 0x29E00000
    READ_FN, WRITE_FN = 0x1000504C, 0x10005194
    READ_CONT, WRITE_CONT = READ_FN + 8, WRITE_FN + 8

    # Fake backing eMMC store (stock data)
    backing = {
        0x8006: bytes([0x11] * 512),
        0x8007: bytes([0x22] * 512),
        0x8008: bytes([0x33] * 512),
        0x9999: bytes([0x44] * 512),
    }
    orig_calls = []

    # Epilogue at READ_CONT / WRITE_CONT: `add sp, #0x1c; pop.w {r4-r11, pc}`
    EPILOGUE = bytes.fromhex("07b0bde8f08f")
    uc.mem_write(READ_CONT, EPILOGUE)
    uc.mem_write(WRITE_CONT, EPILOGUE)

    def on_orig_read(u, addr, size, data):
        assert u.reg_read(A.UC_ARM_REG_R4) == 0x10080000, "r4 must hold LT card struct 0x10080000"
        buf = u.reg_read(A.UC_ARM_REG_R0)
        sec = u.reg_read(A.UC_ARM_REG_R1)
        cnt = u.reg_read(A.UC_ARM_REG_R2)
        orig_calls.append(("read", sec, cnt))
        for i in range(cnt):
            u.mem_write(buf + 512 * i, backing.get(sec + i, bytes([0xEE] * 512)))
        u.reg_write(A.UC_ARM_REG_R0, cnt * 512)

    def on_orig_write(u, addr, size, data):
        assert u.reg_read(A.UC_ARM_REG_R4) == 0x10080000, "r4 must hold LT card struct 0x10080000"
        buf = u.reg_read(A.UC_ARM_REG_R0)
        sec = u.reg_read(A.UC_ARM_REG_R1)
        cnt = u.reg_read(A.UC_ARM_REG_R2)
        orig_calls.append(("write", sec, cnt))
        for i in range(cnt):
            backing[sec + i] = bytes(u.mem_read(buf + 512 * i, 512))
        u.reg_write(A.UC_ARM_REG_R0, cnt * 512)

    uc.hook_add(unicorn.UC_HOOK_CODE, on_orig_read, begin=READ_CONT, end=READ_CONT)
    uc.hook_add(unicorn.UC_HOOK_CODE, on_orig_write, begin=WRITE_CONT, end=WRITE_CONT)

    def call(fn, buf, sec, cnt):
        uc.reg_write(A.UC_ARM_REG_R0, buf)
        uc.reg_write(A.UC_ARM_REG_R1, sec)
        uc.reg_write(A.UC_ARM_REG_R2, cnt)
        uc.reg_write(A.UC_ARM_REG_SP, STACK)
        uc.reg_write(A.UC_ARM_REG_LR, RETURN | 1)
        kept = {r: 0x12340000 + i for i, r in enumerate((
            A.UC_ARM_REG_R4, A.UC_ARM_REG_R5, A.UC_ARM_REG_R6, A.UC_ARM_REG_R7,
            A.UC_ARM_REG_R8, A.UC_ARM_REG_R9, A.UC_ARM_REG_R10, A.UC_ARM_REG_R11,
        ))}
        for r, v in kept.items():
            uc.reg_write(r, v)
        uc.emu_start(fn | 1, RETURN, count=500_000)
        assert uc.reg_read(A.UC_ARM_REG_PC) == RETURN
        assert uc.reg_read(A.UC_ARM_REG_SP) == STACK
        for r, v in kept.items():
            assert uc.reg_read(r) == v
        return uc.reg_read(A.UC_ARM_REG_R0)

    # 1. Pure stock read -> hits orig_read, returns backing data
    orig_calls.clear()
    assert call(READ_FN, BUF, 0x9999, 1) == 512
    assert orig_calls == [("read", 0x9999, 1)]
    assert bytes(uc.mem_read(BUF, 512)) == backing[0x9999]

    # 2. Pure overlay read (updated sub-header at 0x8006 + modified sector 0x8007) -> NO orig_read!
    orig_calls.clear()
    assert call(READ_FN, BUF, 0x8006, 2) == 1024
    assert orig_calls == []
    got_sub = bytes(uc.mem_read(BUF, 512))
    got_sec0 = bytes(uc.mem_read(BUF + 512, 512))
    assert struct.unpack_from("<I", got_sub, 0)[0] == 0x56112603  # valid LE sub-header magic!
    assert struct.unpack_from("<I", got_sub, 8)[0] == zlib.crc32(e2_mod) & 0xFFFFFFFF
    assert got_sec0 == bytes(e2_mod[:512])

    # 3. Mixed multi-sector read (0x8007 overlay + 0x8008 stock) -> 1 orig_read + overlay merge
    orig_calls.clear()
    assert call(READ_FN, BUF, 0x8007, 2) == 1024
    assert orig_calls == [("read", 0x8007, 2)]
    assert bytes(uc.mem_read(BUF, 512)) == bytes(e2_mod[:512])
    assert bytes(uc.mem_read(BUF + 512, 512)) == backing[0x8008]

    # 4. Write to non-overlay sector in --writes ram mode -> NEVER touches eMMC, readable from pool!
    orig_calls.clear()
    written = bytes([(i * 13 + 5) & 0xFF for i in range(512)])
    uc.mem_write(BUF, written)
    assert call(WRITE_FN, BUF, 0x9999, 1) == 512
    assert orig_calls == []
    assert backing[0x9999] == bytes([0x44] * 512)  # backing eMMC untouched!

    uc.mem_write(BUF, b"\x00" * 512)
    assert call(READ_FN, BUF, 0x9999, 1) == 512
    assert orig_calls == []  # served from SDRAM write pool!
    assert bytes(uc.mem_read(BUF, 512)) == written


def test_lt_ramstub_build_and_verify(tmp_path):
    """Build Helix_LT_v3.80.0_RAMSTUB.hxf, verify L6IA checksums & Entries 1..15 unchanged."""
    stock = lt_stock()
    import hxf
    import ramstub

    out_hxf = tmp_path / "Helix_LT_v3.80.0_RAMSTUB.hxf"
    img, stub_len = ramstub.build(stock, str(out_hxf))
    assert stub_len == (ROOT / "tools/ramboot/ramboot-lt-sram.bin").stat().st_size
    assert out_hxf.read_bytes() == img

    # Verify with tools/l6ia_verify.py
    import subprocess
    l6_path = tmp_path / "ramstub.l6ia"
    ch = {c: b for c, p, s, b in hxf._chunks(img)}
    l6_path.write_bytes(zlib.decompress(ch[b"data"]))
    r = subprocess.run([sys.executable, str(ROOT / "tools/l6ia_verify.py"), str(l6_path)],
                       capture_output=True, text=True)
    assert r.returncode == 0 and "ALL OK" in r.stdout, r.stdout + r.stderr


def test_lt_ramstub_trigger_and_boot_stub_unicorn(tmp_path):
    """Unicorn-emulate BOTH:
    1) Patched updater.c cmd 11 (0x2811a308) -> ramboot_lt_entry (0x100112b0) -> ramboot_lt_main
       (verifies PRIMASK=1, CONTROL=0, MSP=0x10020000, and full .bss zeroing 0x10012000..0x10015000);
    2) ramboot_stub copied to 0x10090000 executing the real LT boot descriptor from hxf_ram.plan()
       (verifies seg0/seg1/seg3 copy, param block 0x1008025c init, r0=3, and jump to 0x100000e5)."""
    unicorn = pytest.importorskip("unicorn", reason="no unicorn")
    from unicorn import arm_const as A
    import hxf
    import ramstub

    stock = lt_stock()
    stub_bin = (ROOT / "tools/ramboot/ramboot-lt-sram.bin").read_bytes()

    # Build RAMSTUB Entry 0
    raw = Path(stock).read_bytes()
    l6 = zlib.decompress({c: b for c, p, s, b in hxf._chunks(raw)}[b"data"])
    ents = l6ia.parse(l6)
    e0 = l6ia.swap32(l6[ents[0]["payload_off"]: ents[0]["payload_off"] + ents[0]["payload_len"]])
    patched_e0 = ramstub.patch_e0(e0, stub_bin)
    segs, _ = hxf_ram.app_segments(patched_e0)
    seg_by_addr = dict(segs)

    # --- Part 1: Emulate cmd 11 trigger at 0x2811a308 -> ramboot_lt_entry -> ramboot_lt_main ---
    uc = unicorn.Uc(unicorn.UC_ARCH_ARM, unicorn.UC_MODE_THUMB | unicorn.UC_MODE_MCLASS)
    uc.mem_map(0x10000000, 0x00020000)   # SRAM0 (seg0 + embedded ramboot-lt-sram + .bss + stack)
    uc.mem_map(0x28000000, 0x00160000)   # SDRAM (seg2 with hooked cmd 11 @ 0x2811a308)
    uc.mem_write(0x10000000, seg_by_addr[0x10000000])
    uc.mem_write(0x28000000, seg_by_addr[0x28000000])

    # Dirty .bss (0x10012000..0x10015000) with sentinel bytes to prove ramboot_lt_entry zeroes all of it
    uc.mem_write(0x10012000, b"\xA5" * 0x3000)

    # Find bl ramboot_lt_main target right inside ramboot_lt_entry (at 0x100112d6)
    # Stop as soon as PC enters ramboot_lt_main (first instruction after 0x100112e8..0x10012000)
    entered_main = []

    def stop_at_main(u, addr, size, data):
        # ramboot_lt_entry is 0x100112b0..0x100112e8; stop as soon as bl leaves ramboot_lt_entry
        if 0x10011328 <= addr < 0x10012000:
            entered_main.append(addr)
            u.emu_stop()

    uc.hook_add(unicorn.UC_HOOK_CODE, stop_at_main)
    # Simulate RTOS thread state (CONTROL=2 using PSP in SDRAM, PRIMASK=0)
    uc.reg_write(A.UC_ARM_REG_CONTROL, 2)
    uc.reg_write(A.UC_ARM_REG_PSP, 0x2815F000)
    uc.reg_write(A.UC_ARM_REG_MSP, 0x1001F000)
    uc.reg_write(A.UC_ARM_REG_PRIMASK, 0)
    uc.emu_start(ramstub.CMD11_SITE | 1, 0x10012000, count=100_000)

    assert len(entered_main) == 1, f"did not reach ramboot_lt_main: pc={uc.reg_read(A.UC_ARM_REG_PC):#x}"
    assert uc.reg_read(A.UC_ARM_REG_PRIMASK) == 1
    assert uc.reg_read(A.UC_ARM_REG_CONTROL) == 0
    assert uc.reg_read(A.UC_ARM_REG_MSP) == 0x10020000
    assert uc.reg_read(A.UC_ARM_REG_SP) == 0x10020000
    assert bytes(uc.mem_read(0x10012000, 0x3000)) == b"\x00" * 0x3000

    # --- Part 2: Emulate ramboot_stub at 0x10090000 with real LT boot descriptor ---
    regions, _, summary = hxf_ram.plan(stock, stock)
    by_addr = {a: b for a, b, _ in regions}

    uc2 = unicorn.Uc(unicorn.UC_ARCH_ARM, unicorn.UC_MODE_THUMB | unicorn.UC_MODE_MCLASS)
    uc2.mem_map(0x10000000, 0x00020000)   # SRAM0 dst
    uc2.mem_map(0x10080000, 0x00012000)   # SRAM1 dst + param block + LT_STUB_ADDR (0x10090000)
    uc2.mem_map(0x20000000, 0x00010000)   # AHB SRAM dst (M0 seg3)
    uc2.mem_map(0x29D80000, 0x00080000)   # SDRAM staging + LT_DESC (0x29DFF000)

    for a, b in by_addr.items():
        if a >= 0x29D80000:
            uc2.mem_write(a, b)

    # Extract ramboot_stub (offset 0x38..0x78 inside ramboot-lt-sram.bin, 0x100112e8..0x10011328)
    stub_code = stub_bin[0x38:0x78]
    assert stub_code[:2] == bytes.fromhex("72b6"), "expected cpsid i at start of ramboot_stub"
    uc2.mem_write(0x10090000, stub_code)

    # Pre-dirty param block to confirm ramboot_stub initializes it cleanly
    uc2.mem_write(0x1008025C, b"\xFF" * 32)
    uc2.reg_write(A.UC_ARM_REG_R0, hxf_ram.LT_DESC)
    uc2.reg_write(A.UC_ARM_REG_SP, 0x10091F00)
    uc2.emu_start(0x10090001, 0x100000E4, count=2_000_000)

    assert uc2.reg_read(A.UC_ARM_REG_PC) == 0x100000E4
    assert uc2.reg_read(A.UC_ARM_REG_R0) == 3
    # Verify param block (0x1008025c): param[1] = param + 16, *(param + 16) = 0
    p1 = struct.unpack("<I", bytes(uc2.mem_read(0x1008025C + 4, 4)))[0]
    p4 = struct.unpack("<I", bytes(uc2.mem_read(0x1008025C + 16, 4)))[0]
    assert p1 == 0x1008025C + 16 and p4 == 0
    # Verify all 3 SRAM segments copied byte-for-byte
    desc = by_addr[hxf_ram.LT_DESC]
    _, _, ncopies, _ = struct.unpack_from("<4I", desc, 0)
    assert ncopies == 3
    for k in range(ncopies):
        dst, src, ln = struct.unpack_from("<3I", desc, 16 + 12 * k)
        assert bytes(uc2.mem_read(dst, ln)) == by_addr[src][:ln]


def test_lt_ram_trigger_dry_run():
    import subprocess
    r = subprocess.run([sys.executable, str(ROOT / "tools/lt_ram_trigger.py"), "--dry-run"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "EnterRamBoot (cmd 11)" in r.stdout
    assert "re-enumerates as 1209:0001" in r.stdout


def test_lt_keep_stub_chainload_unicorn():
    """Unicorn-emulate --keep-stub chainloading from a RAM-booted Helix LT image:
    cmd 11 @ 0x2811a308 -> SDRAM trampoline @ 0x29dfe000 -> copies ramboot-lt-sram.bin
    into 0x100112b0 (overwriting dirty SRAM0 tables like NAM2's) -> jumps to ramboot_lt_entry
    -> sets PRIMASK=1, CONTROL=0, MSP=0x10020000, zeroes .bss, enters ramboot_lt_main."""
    unicorn = pytest.importorskip("unicorn", reason="no unicorn")
    from unicorn import arm_const as A

    stock = lt_stock()
    stub_bin = (ROOT / "tools/ramboot/ramboot-lt-sram.bin").read_bytes()

    regions, _, summary = hxf_ram.plan(stock, stock, keep_stub=True)
    assert summary["keep_stub"] is True
    by_addr = {a: b for a, b, _ in regions}
    assert hxf_ram.LT_CHAIN_BASE in by_addr
    assert hxf_ram.LT_DESC in by_addr
    # Confirm no overlap between staged regions, chainload slot, and boot descriptor
    spans = sorted((a, a + len(b), lbl) for a, b, lbl in regions)
    for (a1, e1, l1), (a2, e2, l2) in zip(spans, spans[1:]):
        assert e1 <= a2, f"region overlap: {l1} ({a1:#x}..{e1:#x}) vs {l2} ({a2:#x}..{e2:#x})"

    uc = unicorn.Uc(unicorn.UC_ARCH_ARM, unicorn.UC_MODE_THUMB | unicorn.UC_MODE_MCLASS)
    uc.mem_map(0x10000000, 0x00020000)   # SRAM0 (dirty with simulated NAM2 tables)
    uc.mem_map(0x28000000, 0x00160000)   # SDRAM seg2 (hooked cmd 11 @ 0x2811a308)
    uc.mem_map(0x29D80000, 0x00080000)   # SDRAM staging + LT_CHAIN_BASE + LT_DESC

    uc.mem_write(0x100112B0, b"\xDD" * 0x4000)  # dirty SRAM0 cave + .bss
    uc.mem_write(0x28000000, by_addr[0x28000000])
    uc.mem_write(hxf_ram.LT_CHAIN_BASE, by_addr[hxf_ram.LT_CHAIN_BASE])

    entered_main = []

    def stop_at_main(u, addr, size, data):
        if 0x10011328 <= addr < 0x10012000:
            entered_main.append(addr)
            u.emu_stop()

    uc.hook_add(unicorn.UC_HOOK_CODE, stop_at_main)
    uc.reg_write(A.UC_ARM_REG_CONTROL, 2)
    uc.reg_write(A.UC_ARM_REG_PSP, 0x2815F000)
    uc.reg_write(A.UC_ARM_REG_MSP, 0x1001F000)
    uc.reg_write(A.UC_ARM_REG_PRIMASK, 0)
    uc.emu_start(hxf_ram.LT_CMD11_SITE | 1, 0x10012000, count=200_000)

    assert len(entered_main) == 1, f"did not reach ramboot_lt_main: pc={uc.reg_read(A.UC_ARM_REG_PC):#x}"
    assert bytes(uc.mem_read(hxf_ram.LT_STUB_SRAM_ADDR, len(stub_bin))) == stub_bin
    assert uc.reg_read(A.UC_ARM_REG_PRIMASK) == 1
    assert uc.reg_read(A.UC_ARM_REG_CONTROL) == 0
    assert uc.reg_read(A.UC_ARM_REG_MSP) == 0x10020000
    assert uc.reg_read(A.UC_ARM_REG_SP) == 0x10020000
    assert bytes(uc.mem_read(0x10012000, 0x3000)) == b"\x00" * 0x3000


def test_lt_splash_export_patch_and_plan(tmp_path):
    """Export stock HelixLT_Splash (800x350 RGB555), patch picture + title + text,
    verify L6IA checksums with l6ia_verify.py, and confirm hxf_ram.plan(--keep-stub)."""
    import subprocess
    stock = lt_stock()
    png = tmp_path / "splash.png"
    out_l6 = tmp_path / "splash_test.l6ia"

    r1 = subprocess.run([sys.executable, str(ROOT / "helix-lt/lt_splash.py"),
                         "export", stock, str(png)], capture_output=True, text=True)
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert png.stat().st_size > 10_000

    # Patch using the exported PNG + custom title & text
    r2 = subprocess.run([sys.executable, str(ROOT / "helix-lt/lt_splash.py"),
                         "patch", stock, "-o", str(out_l6),
                         "--image", str(png),
                         "--title", "NAM A2 Lite",
                         "--text", "CustomOS v3.80.0"], capture_output=True, text=True)
    assert r2.returncode == 0, r2.stdout + r2.stderr

    r3 = subprocess.run([sys.executable, str(ROOT / "tools/l6ia_verify.py"), str(out_l6)],
                        capture_output=True, text=True)
    assert r3.returncode == 0 and "ALL OK" in r3.stdout, r3.stdout + r3.stderr

    regions, _, summary = hxf_ram.plan(str(out_l6), stock, pool_sectors=None, keep_stub=True)
    assert summary["keep_stub"] is True
    assert summary["unit"] == "Helix LT"
    by_addr = {a: b for a, b, _ in regions}
    seg2 = by_addr[0x28000000]
    assert seg2[0x2811BA6C - 0x28000000: 0x2811BA6C - 0x28000000 + 12] == b"NAM A2 Lite\x00"
    assert seg2[0x2811BD50 - 0x28000000: 0x2811BD50 - 0x28000000 + 17] == b"CustomOS v3.80.0\x00"


def test_lt_dsp_meter_unicorn(tmp_path):
    """Unicorn-emulate dsp-meter-lt.bin relocated at 0x1001ec50 (NAM2 seg0 cave):
    verifies exact lock order (dsp_lock -> dsp_unlock -> widget_lock -> widget_unlock),
    return value preservation, per-block % pills strictly inside 48x48 icons,
    skipping empty (0x99) and hidden slots, and Path 1/2 color-coded totals."""
    unicorn = pytest.importorskip("unicorn", reason="no unicorn")
    from unicorn import arm_const as A
    import subprocess

    stock = lt_stock()
    out_l6 = tmp_path / "dsp_meter_test.l6ia"
    r = subprocess.run([sys.executable, str(ROOT / "helix-lt/lt_dsp_meter.py"),
                        stock, "-o", str(out_l6)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    rv = subprocess.run([sys.executable, str(ROOT / "tools/l6ia_verify.py"), str(out_l6)],
                        capture_output=True, text=True)
    assert rv.returncode == 0 and "ALL OK" in rv.stdout, rv.stdout + rv.stderr

    # Verify hxf_ram.plan(--keep-stub) accepts it
    regions, _, summary = hxf_ram.plan(str(out_l6), stock, pool_sectors=None, keep_stub=True)
    assert summary["keep_stub"] is True

    meter_bin = (ROOT / "tools/ramboot/dsp-meter-lt.bin").read_bytes()
    CAVE = 0x1001EC50  # simulate NAM2_PERSONAL relocated cave!

    uc = unicorn.Uc(unicorn.UC_ARCH_ARM, unicorn.UC_MODE_THUMB | unicorn.UC_MODE_MCLASS)
    uc.mem_map(0x10000000, 0x00020000)   # SRAM0 (meter_bin + stack)
    uc.mem_map(0x28080000, 0x000D0000)   # stub hooks (0x2808cff8..0x28145000)
    uc.mem_map(0x28400000, 0x00100000)   # mock DSP model, node table, nodes, view, DSP_MODEL_PTR

    uc.mem_write(CAVE, meter_bin)

    MODEL = 0x28410000
    NODE_TAB = 0x28420000
    NODES = 0x28430000
    VIEW = 0x28440000
    FB = 0x285ACCD8

    # Point DSP_MODEL_PTR (0x284ee4e0) -> MODEL, and MODEL+0x5060 -> NODE_TAB
    uc.mem_write(0x284EE4E0, struct.pack("<I", MODEL))
    uc.mem_write(MODEL + 0x5060, struct.pack("<I", NODE_TAB))
    # Default all 32 block handles to 0xFFFFFFFF (empty)
    for idx in range(32):
        uc.mem_write(MODEL + idx * 0x54 + 0x14, struct.pack("<I", 0xFFFFFFFF))

    def add_block(path, slot, handle, cost, img_id=0x84, visible=1):
        idx = path * 16 + slot
        uc.mem_write(MODEL + idx * 0x54 + 0x14, struct.pack("<I", handle))
        node_addr = NODES + handle * 0x80
        uc.mem_write(NODE_TAB + handle * 4 + 0x24, struct.pack("<I", node_addr))
        uc.mem_write(node_addr + 5, b"\x01")  # kind = 1 (block)
        uc.mem_write(node_addr + 0x44, struct.pack("<I", cost))
        w = VIEW + 0x64 + path * 0x4C0 + slot * 0x4C
        x = 103 + (slot & 7) * 85
        y = (90 if slot < 8 else 162) if path == 0 else (234 if slot < 8 else 306)
        uc.mem_write(w + 0x04, struct.pack("<I", img_id))
        uc.mem_write(w + 0x0C, struct.pack("<iiii", x, y, 48, 48))
        uc.mem_write(w + 0x1C, bytes([4, visible]))  # anchor=4 (center), visible

    # Path 1: NAM A2 Lite (3600 -> 36%), IR (250 -> 3%), Reverb (750 -> 8%) => sum = 47/75
    add_block(0, 2, 1, 3600)
    add_block(0, 3, 2, 250)
    add_block(0, 5, 3, 750)
    # Empty slot (img_id=0x99) and hidden slot (visible=0) that must be skipped!
    add_block(0, 0, 4, 500, img_id=0x99, visible=1)
    add_block(0, 8, 5, 900, img_id=0x84, visible=0)
    # Path 2: Delay (1100 -> 11%) => sum = 11/75
    add_block(1, 0, 6, 1100)

    events = []
    rects = []
    STUBS = {
        0x280D72E4: "stock_paint",
        0x28144FD4: "dsp_lock",
        0x28144FEC: "dsp_unlock",
        0x2808EF1C: "widget_lock",
        0x2808EF28: "widget_unlock",
        0x2808CFF8: "fill_rect",
    }
    for addr in STUBS:
        uc.mem_write(addr, bytes.fromhex("7047"))  # bx lr

    def on_stub(u, addr, size, data):
        name = STUBS.get(addr)
        if not name:
            return
        if name == "stock_paint":
            assert u.reg_read(A.UC_ARM_REG_R0) == FB
            assert u.reg_read(A.UC_ARM_REG_R1) == VIEW
            u.reg_write(A.UC_ARM_REG_R0, 0x1234)  # sentinel return value
            events.append(name)
        elif name == "fill_rect":
            sp = u.reg_read(A.UC_ARM_REG_SP)
            h, col, anc = struct.unpack("<iIi", bytes(u.mem_read(sp, 12)))
            rects.append((
                u.reg_read(A.UC_ARM_REG_R0),
                u.reg_read(A.UC_ARM_REG_R1),
                u.reg_read(A.UC_ARM_REG_R2),
                u.reg_read(A.UC_ARM_REG_R3),
                h, col, anc,
            ))
        else:
            events.append(name)

    uc.hook_add(unicorn.UC_HOOK_CODE, on_stub, begin=0x28080000, end=0x28150000)

    STOP = 0x1001FFF0
    uc.reg_write(A.UC_ARM_REG_R0, FB)
    uc.reg_write(A.UC_ARM_REG_R1, VIEW)
    uc.reg_write(A.UC_ARM_REG_SP, 0x1001FE00)
    uc.reg_write(A.UC_ARM_REG_LR, STOP | 1)
    uc.emu_start(CAVE | 1, STOP, count=200_000)

    assert uc.reg_read(A.UC_ARM_REG_R0) == 0x1234
    assert events == ["stock_paint", "dsp_lock", "dsp_unlock", "widget_lock", "widget_unlock"]
    # Confirm 4 block pills (color 0x080808) + 2 total clear boxes (color 0x000000) + digits!
    pills = [rc for rc in rects if rc[5] == 0x080808]
    assert len(pills) == 4, f"expected 4 occupied visible block pills, got {len(pills)}"
    # Verify every pill stays strictly inside its 48x48 icon rect and has anchor=0
    expected_centers = [(103 + 2 * 85, 90), (103 + 3 * 85, 90), (103 + 5 * 85, 90), (103 + 0 * 85, 234)]
    for (fb, x, y, w, h, col, anc), (cx, cy) in zip(pills, expected_centers):
        assert fb == FB and anc == 0
        assert cx - 24 <= x and x + w <= cx + 24
        assert cy - 24 <= y and y + h <= cy + 24
    # Confirm both Path 1 (y=54..68) and Path 2 (y=192..206) total boxes were cleared & drawn
    clear_boxes = [rc for rc in rects if rc[5] == 0x000000]
    assert [(rc[2], rc[4]) for rc in clear_boxes] == [(54, 14), (192, 14)]
    # Path 1 sum = 36+3+8+5+9 = 61 -> amber 0xFFCC33! Path 2 sum = 11 -> light cyan 0xE8F4FF!
    assert any(rc[5] == 0xFFCC33 and 56 <= rc[2] < 66 for rc in rects)
    assert any(rc[5] == 0xE8F4FF and 194 <= rc[2] < 204 for rc in rects)


def test_lt_metronome_sharc_sim():
    """Assemble src/sharc/metronome_lt.asm and simulate 2+ seconds in ssim.py:
    verify dead-PM bounds (<= 94 instrs @ 0x8ea00), register & MODE1 preservation,
    sample-exact 120 BPM beat timing, beat-1 accent, uniform mode, and Dry Thru."""
    sys.path.insert(0, str(ROOT / "tools" / "sharc"))
    import numpy as np
    import sasm
    import ssim

    asm_path = ROOT / "src" / "sharc" / "metronome_lt.asm"
    secs, syms = sasm.assemble(asm_path.read_text(), asm_path.name)
    assert len(secs) == 1 and secs[0].kind == "pm"
    assert secs[0].addr == 0x08EA00
    assert len(secs[0].words) <= 94

    def f2u(x):
        return struct.unpack("<I", struct.pack("<f", float(x)))[0]

    def u2f(u):
        return struct.unpack("<f", struct.pack("<I", u & 0xFFFFFFFF))[0]

    def run(speed_hz, beats, tone, level, dry_thru, n_blocks, dry_val=0.0):
        sim = ssim.Sim()
        sim.strict_cbufen = True
        sim.load(secs)
        i0, inp, outp = 0x98000, 0x98100, 0x98120
        for k in range(0x91):
            sim.wr(i0 + k, 0)
        sim.wr(i0 + 5, f2u(speed_hz))
        sim.wr(i0 + 6, int(beats))
        sim.wr(i0 + 7, f2u(tone))
        sim.wr(i0 + 8, f2u(level))
        sim.wr(i0 + 9, int(dry_thru))
        for k in range(16):
            sim.wr(inp + k, f2u(dry_val))
        sim.set(0x10 + 0, i0)
        sim.set(0x10 + 1, inp)
        sim.set(0x10 + 2, outp)
        sim.set(0x30 + 1, 16)         # nonzero L1 must be ignored via CBUFEN=0
        sim.set(0x40 + 1, inp)
        sim.set(0x70, 0x01200000)     # CBUFEN | PEYEN active on entry
        for r in range(9):
            sim.setR(r, 0xCAFE0000 + r)
        buf = []
        for blk in range(n_blocks):
            sim.call(syms["METRONOME_ENTRY"])
            if blk == 0:
                assert sim.get(0x10 + 0) == i0
                assert sim.get(0x10 + 1) == inp
                assert sim.get(0x10 + 2) == outp
                assert sim.get(0x70) == 0x01200000
                for r in range(9):
                    assert sim.R(r) == 0xCAFE0000 + r
            for k in range(16):
                buf.append(u2f(sim.rd(outp + k)))
        return np.array(buf, dtype=np.float32)

    # 120 BPM (2.0 Hz), 4/4, click only
    y = run(2.0, 4, 0.5, 1.0, 0, n_blocks=6100)
    beats = []
    i = 0
    while i < len(y):
        if abs(y[i]) > 0.05:
            win = y[i:i + 256]
            pk = float(np.max(np.abs(win)))
            zc = int(np.sum((win[:-1] <= 0) & (win[1:] > 0)))
            beats.append((i, pk, zc * 48000.0 / 256.0))
            i += 12000
        else:
            i += 1
    assert len(beats) == 5
    assert [b[0] for b in beats] == [0, 24000, 48000, 72000, 96000]
    # Beat 1 & Beat 5 are accented (~1.5x pitch and louder than beats 2, 3, 4)
    assert beats[0][1] > beats[1][1] * 1.25
    assert beats[0][2] > beats[1][2] * 1.35
    assert abs(beats[0][1] - beats[4][1]) < 0.01
    assert abs(beats[1][1] - beats[2][1]) < 0.01

    # Beats=1 (Off) produces uniform unaccented clicks
    y_uni = run(2.0, 1, 0.5, 1.0, 0, n_blocks=1600)
    pk1 = float(np.max(np.abs(y_uni[:256])))
    pk2 = float(np.max(np.abs(y_uni[24000:24256])))
    assert abs(pk1 - pk2) < 0.01

    # Dry Thru = 1 vs 0
    y_dry = run(2.0, 4, 0.5, 0.0, 1, n_blocks=8, dry_val=0.25)
    assert np.allclose(y_dry, 0.25, atol=1e-6)
    y_click_only = run(2.0, 4, 0.5, 0.0, 0, n_blocks=8, dry_val=0.25)
    assert np.allclose(y_click_only, 0.0, atol=1e-6)


def test_lt_metronome_patch_and_plan(tmp_path):
    """Patch Metronome onto stock Helix LT 3.80.0 (and NAM2_CUSTOMOS if built),
    verify all 16 L6IA checksums, model DB, and RAM-boot --keep-stub plan."""
    import importlib.util
    import subprocess
    import patch_amp as pa

    spec = importlib.util.spec_from_file_location("lt_metronome", ROOT / "helix-lt" / "lt_metronome.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    stock = lt_stock()
    out_stock = tmp_path / "metro_stock.l6ia"
    res = mod.patch_image(str(stock), str(out_stock))
    assert res["e2"]["expanded_blob0"] is True
    assert res["e4"]["model_id"] == 863
    assert res["e0"]["preset_id"] == 380

    vr = subprocess.run([sys.executable, str(ROOT / "tools" / "l6ia_verify.py"), str(out_stock)],
                        capture_output=True, text=True)
    assert vr.returncode == 0 and "ALL OK" in vr.stdout, vr.stdout + vr.stderr

    regions, _, summary = hxf_ram.plan(out_stock, stock, keep_stub=True)
    assert summary["keep_stub"] is True
    assert summary["pool"][2] >= 512

    customos = ROOT / "helix-lt" / "build" / "Helix_LT_v3.80.0_NAM2_CUSTOMOS.l6ia"
    if customos.exists():
        out_cos = tmp_path / "metro_customos.l6ia"
        res2 = mod.patch_image(str(customos), str(out_cos))
        assert res2["e2"]["expanded_blob0"] is False
        assert res2["e4"]["model_id"] == 864
        assert res2["e0"]["preset_id"] == 381
        assert "in-place" in res2["e0"]["mode"]
        vr2 = subprocess.run([sys.executable, str(ROOT / "tools" / "l6ia_verify.py"), str(out_cos)],
                             capture_output=True, text=True)
        assert vr2.returncode == 0 and "ALL OK" in vr2.stdout, vr2.stdout + vr2.stderr
        # Confirm Blob 0 prefix (NAM DDR2 tables) untouched except [15, 16]
        def _b0(p):
            d, _ = pa.load_l6ia_from_any(str(p))
            e5 = pa.get_entry_swapped(d, 5)
            w = struct.unpack("<%dI" % (len(e5) // 4), e5)
            return w[w[w[3] + 1]: w[w[3] + 1] + w[w[3]]]
        b0_pre, b0_post = _b0(customos), _b0(out_cos)
        assert [i for i in range(len(b0_pre)) if b0_pre[i] != b0_post[i]] == [0x0F, 0x10]
        _, _, sum2 = hxf_ram.plan(out_cos, stock, pool_sectors=None, keep_stub=True)
        assert sum2["keep_stub"] is True and sum2["pool"][2] >= 512
