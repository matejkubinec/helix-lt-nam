#!/usr/bin/env python3
"""lt_dsp_meter.py - add the Live DSP % Meter to any Helix LT 3.80.0 firmware (.hxf or .l6ia).

Works on stock Helix LT 3.80.0, CANARY, NAM2_PERSONAL, NAM4_LAYERS, or custom splash images:
  1. Appends tools/ramboot/dsp-meter-lt.bin (~944 B, position-independent Thumb-2) into
     Entry 0 seg0's free SRAM0 cave (aligned 16 B after seg0's current end, < 0x10020000).
  2. Chains signalFlowView_paint pointer at 0x28093c48 (stock 0x280d72e5) -> cave_addr | 1.

What it draws on the Signal Flow screen:
  - Per-block DSP % in crisp white on a compact dark pill inside each occupied 48x48 block icon.
  - Path 1 total ("1:XX/75") at top-right above Path 1 (y=56) and Path 2 total ("2:XX/75")
    between Path 1 and Path 2 (y=194), color-coded by load (white < 50, amber 50..64, red >= 65).

Usage:
  python3 helix-lt/lt_dsp_meter.py helix-lt/build/Helix_LT_v3.80.0_NAM2_SPLASH.l6ia \\
      -o helix-lt/build/Helix_LT_v3.80.0_NAM2_CUSTOMOS.l6ia
  tools/lt_ramrun.sh helix-lt/build/Helix_LT_v3.80.0_NAM2_CUSTOMOS.l6ia Helix_LT_v3.80.0_0x7d01f5efb.hxf
"""
import argparse
import os
import struct
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import hxf  # noqa: E402
import l6ia  # noqa: E402

SEG0_BASE = 0x10000000
SEG0_LIMIT = 0x10020000
SEG2_BASE = 0x28000000
SFV_PAINT_LIT = 0x28093C48
SFV_PAINT_STOCK = 0x280D72E5
DEFAULT_BIN = os.path.join(ROOT, "tools", "ramboot", "dsp-meter-lt.bin")


def patch_e0(e0, meter_bin):
    """Append position-independent meter_bin to seg0 cave and hook SFV_PAINT_LIT."""
    assert len(meter_bin) > 0 and len(meter_bin) % 4 == 0, "meter_bin must be non-empty 4-byte aligned"

    h = struct.unpack_from("<13I", e0, 0)
    magic, size, crc, kind, nseg, _entry = h[:6]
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

    # 1. Append meter_bin to seg0 cave (16-byte aligned)
    assert segs[0][0] == SEG0_BASE
    cur_end = SEG0_BASE + len(segs[0][1])
    cave_addr = (cur_end + 15) & ~15
    assert cave_addr + len(meter_bin) <= SEG0_LIMIT, (
        f"seg0 cave full: need {cave_addr + len(meter_bin):#x} <= {SEG0_LIMIT:#x}"
    )
    segs[0][1].extend(b"\x00" * (cave_addr - cur_end))
    segs[0][1].extend(meter_bin)

    # 2. Hook signalFlowView_paint pointer in seg2
    assert segs[2][0] == SEG2_BASE
    s2off = SFV_PAINT_LIT - SEG2_BASE
    cur_ptr = struct.unpack_from("<I", segs[2][1], s2off)[0]
    if cur_ptr != SFV_PAINT_STOCK:
        raise SystemExit(
            f"lt_dsp_meter: unexpected pointer at {SFV_PAINT_LIT:#x}: {cur_ptr:#010x} "
            f"(expected stock {SFV_PAINT_STOCK:#010x})"
        )
    struct.pack_into("<I", segs[2][1], s2off, cave_addr | 1)

    # 3. Reassemble Entry 0 with updated segment nxt offsets, total size, and CRC32
    body_out = bytearray()
    pos = 0x34
    for dst, body in segs:
        nxt = pos + 12 + len(body)
        body_out += struct.pack("<3I", len(body), dst, nxt) + body
        pos = nxt
    new_size = 0x34 + len(body_out)
    new_crc = zlib.crc32(body_out) & 0xFFFFFFFF
    hdr_out = bytearray(e0[:0x34])
    struct.pack_into("<II", hdr_out, 4, new_size, new_crc)
    return bytes(hdr_out) + bytes(body_out), cave_addr


def _read_l6ia(path):
    raw = open(path, "rb").read()
    if raw[:4] == b"FORM":
        ch = {c: b for c, p, s, b in hxf._chunks(raw)}
        product = struct.unpack_from(">H", ch[b"HEAD"], 0x0A)[0]
        if product != 0x0004:
            raise SystemExit(f"{path}: product {product:#06x} is not Helix LT (0x0004)")
        return zlib.decompress(ch[b"data"]), raw
    if raw[:4] == b"L6IA":
        return raw, None
    raise SystemExit(f"{path}: neither an .hxf nor an .l6ia archive")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("input", help="input Helix LT .hxf or .l6ia (stock, CANARY, NAM2, NAM4, splash)")
    ap.add_argument("-o", "--output", required=True, help="output .l6ia (fast for RAM) or .hxf")
    ap.add_argument("--bin", default=DEFAULT_BIN, help="compiled dsp-meter-lt.bin")
    ap.add_argument("--donor", help="stock .hxf donor header (only needed for .l6ia -> .hxf)")
    args = ap.parse_args()

    meter_bin = open(args.bin, "rb").read()
    data, donor_raw = _read_l6ia(args.input)
    ents = l6ia.parse(data)
    assert len(ents) == 16, f"expected 16 L6IA entries (Helix LT), got {len(ents)}"

    e0 = l6ia.swap32(data[ents[0]["payload_off"]: ents[0]["payload_off"] + ents[0]["payload_len"]])
    e0_new, cave_addr = patch_e0(e0, meter_bin)
    data, _, _ = l6ia.rebuild_archive(data, {0: e0_new})

    # Verify all 16 L6IA entries
    ents = l6ia.parse(data)
    for i, e in enumerate(ents):
        body = data[e["off"] + l6ia.EH: e["payload_off"] + e["payload_len"]]
        assert l6ia.fletcher_words(body) == (e["h1"], e["h2"]), f"entry {i} fletcher mismatch"
        pl_le = l6ia.swap32(data[e["payload_off"]: e["payload_off"] + e["payload_len"]])
        assert (zlib.crc32(pl_le) & 0xFFFFFFFF) == e["crc32"], f"entry {i} CRC mismatch"
        if i == 0:
            sz = struct.unpack_from("<I", pl_le, 4)[0]
            assert zlib.crc32(pl_le[0x34:sz]) == struct.unpack_from("<I", pl_le, 8)[0], "entry 0 CRC mismatch"

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    if args.output.lower().endswith(".l6ia"):
        open(args.output, "wb").write(data)
    else:
        donor_path = args.donor or (args.input if donor_raw is not None else None)
        if not donor_path:
            raise SystemExit("lt_dsp_meter: writing .hxf from .l6ia input requires --donor <stock.hxf>")
        hxf.pack_hxf(data, donor_path, args.output)

    print(
        f"[+] patched {args.output}: dsp-meter-lt.bin ({len(meter_bin)} B) @ {cave_addr:#x} "
        f"(spare {SEG0_LIMIT - (cave_addr + len(meter_bin))} B), hooked {SFV_PAINT_LIT:#x} -> {cave_addr | 1:#x}"
    )


if __name__ == "__main__":
    main()
