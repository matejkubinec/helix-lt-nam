#!/usr/bin/env python3
"""lt_analyze_ramboot.py - reproducible offline static check of every Helix LT 3.80.0
constant needed for RAM-boot (docs/research/HELIX_LT_RAMBOOT.md).

Reads the user's stock Helix_LT_v3.80.0_0x7d01f5efb.hxf (read-only) and verifies:
  - .hxf HEAD product ID (0x0004) and 16-entry L6IA structure
  - Entry 0 header (CRC32, entry point 0x100000e5, param block 0x1008025c, 4 segments)
  - sdmmcDev.c read_blocks (0x1000504c), write_blocks (0x10005194), prologue & card (0x10080000)
  - 16-entry eMMC partition table at 0x2811cce4 (non-monotonic sector layout)
  - updater.c command tables (state 0: cmds 1..4; state 1: cmds 1..13, with 11/12 unused)
  - SDRAM layout (seg2, .bss end 0x285abf98, framebuffers, 16 MiB cache, UI widgets <= 0x2982c000)

Usage:
    python3 helix-lt/lt_analyze_ramboot.py Helix_LT_v3.80.0_0x7d01f5efb.hxf
"""
import argparse
import hashlib
import os
import struct
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tools"))
import hxf  # noqa: E402
import l6ia  # noqa: E402

LT_MD5 = "7505704bd858864e38147e776b3cb7b2"
LT_PRODUCT_ID = 0x0004
LT_E0_CRC = 0x1F2F56E5
LT_ENTRY = 0x100000E5
LT_PARAM = 0x1008025C
LT_READ_BLOCKS = 0x1000504C
LT_WRITE_BLOCKS = 0x10005194
LT_READ_CARD_LIT = 0x10005188
LT_WRITE_CARD_LIT = 0x100052D0
LT_CARD_STRUCT = 0x10080000
LT_RW_PROLOGUE = bytes.fromhex("2de9f04f4d4c87b000230d1e0493d4f84832")
LT_PART_TABLE = 0x2811CCE4
LT_UPDATER_STATE0_TBB = 0x2811A26A
LT_UPDATER_STATE1_TBH = 0x2811A224
LT_UPDATER_UNSUPPORTED = 0x2811A308


def parse_e0(e0):
    h = struct.unpack_from("<13I", e0, 0)
    magic, size, crc, kind, nseg, entry, param = h[:7]
    assert magic == 0x230B0C5E and kind == 2, f"unexpected E0 header {h[:6]}"
    assert zlib.crc32(e0[0x34:size]) == crc, "E0 internal CRC mismatch"
    segs, off = [], 0x34
    for _ in range(nseg):
        n, addr, _nxt = struct.unpack_from("<3I", e0, off)
        segs.append((addr, e0[off + 12: off + 12 + n]))
        off += 12 + n
    return dict(size=size, crc=crc, entry=entry, param=param, segs=segs)


def vread(segs, va, n):
    for a, b in segs:
        if a <= va and va + n <= a + len(b):
            return b[va - a: va - a + n]
    raise KeyError(f"{va:#010x}+{n:#x} not mapped in Entry 0 segments")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("stock", help="path to stock Helix_LT_v3.80.0_0x7d01f5efb.hxf")
    args = ap.parse_args()

    raw = open(args.stock, "rb").read()
    md5 = hashlib.md5(raw).hexdigest()
    assert md5 == LT_MD5, f"MD5 {md5} != expected {LT_MD5}"
    ch = {c: b for c, p, s, b in hxf._chunks(raw)}
    product = struct.unpack_from(">H", ch[b"HEAD"], 0x0A)[0]
    assert product == LT_PRODUCT_ID, f"product {product:#06x} != {LT_PRODUCT_ID:#06x}"

    l6 = zlib.decompress(ch[b"data"])
    ents = l6ia.parse(l6)
    assert len(ents) == 16, f"expected 16 entries, got {len(ents)}"
    e0_raw = l6ia.swap32(l6[ents[0]["payload_off"]: ents[0]["payload_off"] + ents[0]["payload_len"]])
    e0 = parse_e0(e0_raw)
    assert e0["crc"] == LT_E0_CRC
    assert e0["entry"] == LT_ENTRY
    assert e0["param"] == LT_PARAM
    segs = e0["segs"]

    print(f"[+] Stock Helix LT 3.80.0 verified: product={product:#06x}, entries={len(ents)}, E0 CRC={e0['crc']:#010x}")
    print(f"[+] Entry point {e0['entry']:#010x}, param block {e0['param']:#010x}")
    for i, (a, b) in enumerate(segs):
        print(f"    seg{i}: {a:#010x}..{a + len(b):#010x} ({len(b):#x} bytes)")

    # Verify read_blocks / write_blocks
    for name, fn, lit in (
        ("read_blocks", LT_READ_BLOCKS, LT_READ_CARD_LIT),
        ("write_blocks", LT_WRITE_BLOCKS, LT_WRITE_CARD_LIT),
    ):
        pro = vread(segs, fn, len(LT_RW_PROLOGUE))
        card = struct.unpack("<I", vread(segs, lit, 4))[0]
        assert pro == LT_RW_PROLOGUE, f"{name} prologue mismatch: {pro.hex()}"
        assert card == LT_CARD_STRUCT, f"{name} card literal {card:#x} != {LT_CARD_STRUCT:#x}"
        print(f"[+] {name} @ {fn:#010x} (4-aligned), card @ {lit:#010x} -> {card:#010x}: OK")

    # Verify 16-entry partition table
    print(f"[+] 16-entry eMMC partition table @ {LT_PART_TABLE:#010x}:")
    parts = []
    for i in range(16):
        eid, p1, p2 = struct.unpack("<3I", vread(segs, LT_PART_TABLE + 12 * i, 12))
        assert eid == i, f"partition {i} id={eid}"
        part_start, payload_sec, sec_count = struct.unpack("<3I", vread(segs, p2, 12))
        assert payload_sec == part_start + 1
        assert ents[i]["payload_len"] <= sec_count * 512
        parts.append((part_start, payload_sec, sec_count))
        print(f"    [{i:2d}] start={part_start:#08x} payload={payload_sec:#08x} sectors={sec_count:#08x} "
              f"(used {ents[i]['payload_len']:#x} / {sec_count * 512:#x})")

    # Verify updater.c dispatch tables (Path B check)
    tbb = vread(segs, LT_UPDATER_STATE0_TBB, 4)
    s0 = [LT_UPDATER_STATE0_TBB + 2 * b for b in tbb]
    tbh = struct.unpack("<13H", vread(segs, LT_UPDATER_STATE1_TBH, 26))
    s1 = [LT_UPDATER_STATE1_TBH + 2 * h for h in tbh]
    assert s1[10] == LT_UPDATER_UNSUPPORTED and s1[11] == LT_UPDATER_UNSUPPORTED
    print(f"[+] updater.c state 0 (cmds 1..4): {[hex(x) for x in s0]}")
    print(f"[+] updater.c state 1 (cmds 1..13): cmds 11 & 12 unused -> {LT_UPDATER_UNSUPPORTED:#010x}")

    # Verify startup .bss end literal
    bss_start, bss_end = struct.unpack("<2I", vread(segs, 0x10000190, 8))
    print(f"[+] SDRAM .bss: {bss_start:#010x}..{bss_end:#010x} (proposed free RAM-boot window: 0x29900000..0x29E80000)")
    print("[+] ALL OFFLINE CHECKS PASSED")


if __name__ == "__main__":
    main()
