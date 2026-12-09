#!/usr/bin/env python3
"""ramstub.py - build the one-time minimal Helix LT 3.80.0 RAM-loader stub image.

Takes the user's stock Helix_LT_v3.80.0_0x7d01f5efb.hxf (MD5 7505704bd858864e38147e776b3cb7b2)
and makes ONLY two tiny changes inside Entry 0:
  1. Appends tools/ramboot/ramboot-lt-sram.bin (~3.3 KiB, read-only eMMC, zero
     flash-write code) to seg0's proven-free cave at 0x100112B0 (TEST1_SEG0 already
     verified the LT bootloader accepts a grown seg0 and that 0x100112A8..0x10020000
     is unused by the stock app).
  2. Patches 8 bytes at 0x2811a308 (unused updater.c state-1 command 11/12 error arm,
     4-byte aligned) to `ldr.w pc, [pc, #0]; .word 0x100112b1`.

Everything else stays 100% stock:
  - Normal booting, audio, presets, HX Edit, and Line 6 Updater (cmds 1..10, 13)
    behave identically to stock 3.80.0.
  - Entry 1 (the LT's stock fallback app copy) and Entries 2..15 are asserted
    byte-for-byte identical to stock.
  - Footswitches 6 + 12 recovery in Line 6 Updater Offline Mode stays untouched.

Once flashed once, every future custom Helix LT firmware build can be loaded
directly into SDRAM via `tools/lt_ramrun.sh` with zero further flashing.

Usage:
    python3 helix-lt/ramstub.py Helix_LT_v3.80.0_0x7d01f5efb.hxf [-o out.hxf]
"""
import argparse
import hashlib
import os
import struct
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, HERE)
import canary  # noqa: E402
import hxf  # noqa: E402
import l6ia  # noqa: E402

LT_MD5 = "7505704bd858864e38147e776b3cb7b2"
SEG0_BASE = 0x10000000
SEG0_STOCK_LEN = 0x112A8
STUB_ADDR = 0x100112B0                  # 8 bytes above stock seg0 end (16-byte aligned)
STUB_LIMIT = 0x10012000                 # .bss starts at 0x10012000 in ramboot_lt_sram.ld
CMD11_SITE = 0x2811A308                 # 4-byte aligned unused updater.c state-1 cmd 11/12 arm
CMD11_STOCK = bytes.fromhex("40f24b6241466ff02c00")   # movw r2,#0x64b; mov r1,r8; mvn r0,#0x2c
DEFAULT_STUB_BIN = os.path.join(ROOT, "tools", "ramboot", "ramboot-lt-sram.bin")


def patch_e0(e0, stub_bytes):
    """Grow seg0 to embed stub_bytes at STUB_ADDR and hook CMD11_SITE -> STUB_ADDR|1."""
    assert len(stub_bytes) > 0 and STUB_ADDR + len(stub_bytes) <= STUB_LIMIT, (
        f"ramboot-lt-sram.bin ({len(stub_bytes)} B) exceeds {STUB_LIMIT - STUB_ADDR} B before .bss"
    )
    assert len(stub_bytes) % 4 == 0, "stub_bytes must be 4-byte aligned"

    h = struct.unpack_from("<13I", e0, 0)
    magic, size, crc, kind, nseg, entry = h[:6]
    assert magic == 0x230B0C5E and kind == 2 and nseg == 4
    assert size == len(e0) and zlib.crc32(e0[0x34:size]) == crc

    segs = []
    off = 0x34
    for _ in range(nseg):
        sl, dst, nxt = struct.unpack_from("<3I", e0, off)
        body = bytearray(e0[off + 12: off + 12 + sl])
        assert off + 12 + sl == nxt, f"unexpected segment nxt {nxt:#x}"
        segs.append([dst, body])
        off = nxt
    assert off == size

    # 1. Grow seg0 and embed ramboot-lt-sram.bin at STUB_ADDR (0x100112B0)
    assert segs[0][0] == SEG0_BASE and len(segs[0][1]) == SEG0_STOCK_LEN
    pad = STUB_ADDR - (SEG0_BASE + SEG0_STOCK_LEN)
    assert pad == 8
    segs[0][1].extend(b"\x00" * pad)
    segs[0][1].extend(stub_bytes)

    # 2. Hook unused updater.c cmd 11/12 site (0x2811a308, 4-byte aligned)
    seg2_base, seg2 = segs[2]
    assert seg2_base == 0x28000000 and CMD11_SITE % 4 == 0
    s2off = CMD11_SITE - seg2_base
    assert bytes(seg2[s2off: s2off + len(CMD11_STOCK)]) == CMD11_STOCK, (
        f"unexpected bytes at {CMD11_SITE:#x}: {seg2[s2off: s2off + len(CMD11_STOCK)].hex()}"
    )
    tramp = bytes.fromhex("dff800f0") + struct.pack("<I", STUB_ADDR | 1)
    seg2[s2off: s2off + 8] = tramp

    # 3. Reassemble Entry 0 with updated segment `nxt` offsets, total size, and CRC32
    out = bytearray(e0[:0x34])
    cur = 0x34
    for dst, body in segs:
        nxt = cur + 12 + len(body)
        out += struct.pack("<3I", len(body), dst, nxt)
        out += body
        cur = nxt
    struct.pack_into("<I", out, 4, len(out))
    return l6ia.fix_internal_crcs(bytes(out))


def build(stock_path, out_path, stub_bin=DEFAULT_STUB_BIN):
    raw = open(stock_path, "rb").read()
    if hashlib.md5(raw).hexdigest() != LT_MD5:
        sys.exit(f"{stock_path}: not the stock Helix LT 3.80.0 file (MD5 {LT_MD5})")
    if not os.path.isfile(stub_bin):
        sys.exit(f"{stub_bin} missing (build src/ramboot/ramboot_lt_sram.c first)")
    stub_bytes = open(stub_bin, "rb").read()

    payload = zlib.decompress([b for c, p, s, b in hxf._chunks(raw) if c == b"data"][0])
    assert canary.pack(payload, raw) == raw, "stock LT .hxf did not round-trip byte for byte"

    ents = l6ia.parse(payload)
    e0 = l6ia.swap32(payload[ents[0]["payload_off"]: ents[0]["payload_off"] + ents[0]["payload_len"]])
    new_e0 = patch_e0(e0, stub_bytes)
    new_l6, _, _ = l6ia.rebuild_archive(payload, {0: new_e0})

    # Verify Entries 1..15 are byte-for-byte untouched
    new_ents = l6ia.parse(new_l6)
    assert len(new_ents) == 16
    for i in range(1, 16):
        a = payload[ents[i]["payload_off"]: ents[i]["payload_off"] + ents[i]["payload_len"]]
        b = new_l6[new_ents[i]["payload_off"]: new_ents[i]["payload_off"] + new_ents[i]["payload_len"]]
        assert a == b, f"Entry {i} unexpectedly changed!"

    # Verify Entry 0 Fletcher + CRC32 + internal CRC32 directly
    e0_ent = new_ents[0]
    e0_body = new_l6[e0_ent["off"] + l6ia.EH: e0_ent["payload_off"] + e0_ent["payload_len"]]
    assert l6ia.fletcher_words(e0_body) == (e0_ent["h1"], e0_ent["h2"])
    e0_sw = l6ia.swap32(new_l6[e0_ent["payload_off"]: e0_ent["payload_off"] + e0_ent["payload_len"]])
    assert (zlib.crc32(e0_sw) & 0xFFFFFFFF) == e0_ent["crc32"]
    assert zlib.crc32(e0_sw[0x34:struct.unpack_from("<I", e0_sw, 4)[0]]) == struct.unpack_from("<I", e0_sw, 8)[0]

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    img = canary.pack(new_l6, raw)
    open(out_path, "wb").write(img)
    return img, len(stub_bytes)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("stock", help="path to stock Helix_LT_v3.80.0_0x7d01f5efb.hxf")
    ap.add_argument("-o", "--output", default=os.path.join(HERE, "build", "Helix_LT_v3.80.0_RAMSTUB.hxf"))
    ap.add_argument("--stub", default=DEFAULT_STUB_BIN, help="path to ramboot-lt-sram.bin")
    a = ap.parse_args()
    img, stub_len = build(a.stock, a.output, a.stub)
    print(f"[+] {a.output}: embedded {stub_len} B RAM loader @ {STUB_ADDR:#x}, hooked cmd 11 @ {CMD11_SITE:#x}")
    print(f"[+] Only Entry 0 changed (Entries 1..15 byte-for-byte stock); MD5 {hashlib.md5(img).hexdigest()}")
    print("[+] Personal build: never share it.")


if __name__ == "__main__":
    main()
