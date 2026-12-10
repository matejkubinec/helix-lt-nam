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
