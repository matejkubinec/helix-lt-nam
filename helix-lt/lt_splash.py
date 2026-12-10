#!/usr/bin/env python3
"""lt_splash.py - customize the Helix LT 3.80.0 boot splash picture and boot text.

Works on stock Helix LT 3.80.0, CANARY, NAM2_PERSONAL, or NAM4_LAYERS (.hxf or .l6ia).
Outputting .l6ia is ~10x faster for RAM testing via `tools/lt_ramrun.sh`, while .hxf
produces a Line 6 Updater-compatible archive.

Usage:
  # Export the current 800x350 splash image as a PNG template:
  python3 helix-lt/lt_splash.py export Helix_LT_v3.80.0_0x7d01f5efb.hxf splash_stock.png

  # Patch picture and/or boot screen text (accepts any PNG/JPEG/HEIC on macOS via sips):
  python3 helix-lt/lt_splash.py patch helix-lt/build/Helix_LT_v3.80.0_NAM2_PERSONAL.hxf \\
      -o helix-lt/build/Helix_LT_NAM_SPLASH.l6ia \\
      --image my_logo.png --fit fill \\
      --title "NAM A2 Lite" --text "Helix LT  v3.80.0"

  # Run immediately from RAM (no flashing!):
  tools/lt_ramrun.sh helix-lt/build/Helix_LT_NAM_SPLASH.l6ia Helix_LT_v3.80.0_0x7d01f5efb.hxf

Helix LT 3.80.0 boot screen details (verified on stock 0x7d01f5efb):
  - Splash image: Entry 8 (image index) + Entry 9 (pixels), record 'HelixLT_Splash'
    800x350 row-major 16-bit RGB555 (0_RRRRR_GGGGG_BBBBB, bit 15 = 0), 560,000 B (0x88b80)
    at Entry 9 offset 0x0030811c (stock MD5 1d0926b94565...).
  - Boot title line (grey 0xB1B1B1): seg2 @ 0x2811ba6c ("Firmware", up to 11 ASCII chars),
    length loaded by `movs r2, #8` at 0x2811bf8a.
  - Boot version line (white 0xFFFFFF): seg2 @ 0x2811bd50 ("Version  .  .          ",
    up to 23 ASCII chars), with four version-digit stores at 0x2811be3a / 0x2811be42 /
    0x2811be48 / 0x2811be52 NOP'd when --text is provided so the string prints verbatim.
"""
import argparse
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import hxf  # noqa: E402
import image_store  # noqa: E402
import l6ia  # noqa: E402
import patch_splash as ps  # noqa: E402

W, H = 800, 350
SPLASH_NAME = b"HelixLT_Splash"
SEG2_BASE = 0x28000000

TITLE_SITE = 0x2811BA6C          # b"Firmware\0\0\0\0" (12 B slot -> max 11 chars + NUL)
TITLE_MAX = 11
TITLE_LEN_INSN = 0x2811BF8A      # 0x2208: movs r2, #8

TEXT_SITE = 0x2811BD50           # b"Version  .  .          \0" (24 B slot -> max 23 chars + NUL)
TEXT_MAX = 23
# Four 4-byte Thumb-2 stores in main() that overwrite buf[8..15] with "3", "80", "0", " \0":
VERSION_STORE_SITES = (
    (0x2811BE3A, bytes.fromhex("8df83830")),   # strb.w r3, [sp, #0x38]
    (0x2811BE42, bytes.fromhex("adf83a30")),   # strh.w r3, [sp, #0x3a]
    (0x2811BE48, bytes.fromhex("8df83d30")),   # strb.w r3, [sp, #0x3d]
    (0x2811BE52, bytes.fromhex("adf83e30")),   # strh.w r3, [sp, #0x3e]
)
NOP4 = bytes.fromhex("00bf00bf")               # nop; nop


def rgb_to_rgb555(r, g, b):
    return ((r * 31 + 127) // 255) << 10 | ((g * 31 + 127) // 255) << 5 | ((b * 31 + 127) // 255)


def rgb555_to_rgb(v):
    return (((v >> 10) & 31) * 255 // 31, ((v >> 5) & 31) * 255 // 31, (v & 31) * 255 // 31)


def encode_rgb555(rows):
    if len(rows) != H or len(rows[0]) != W:
        raise SystemExit(f"lt_splash: expected {W}x{H} image, got {len(rows[0])}x{len(rows)}")
    out = bytearray(W * H * 2)
    off = 0
    for row in rows:
        for r, g, b in row:
            struct.pack_into("<H", out, off, rgb_to_rgb555(r, g, b))
            off += 2
    return bytes(out)


def decode_rgb555(px):
    if len(px) != W * H * 2:
        raise SystemExit(f"lt_splash: expected {W * H * 2} bytes, got {len(px)}")
    rows = []
    for y in range(H):
        vals = struct.unpack_from(f"<{W}H", px, y * W * 2)
        rows.append([rgb555_to_rgb(v) for v in vals])
    return rows


def load_picture(path, fit="fill"):
    """Load an 800x350 PNG directly, or convert/resize any image via macOS sips."""
    if ps.png_size(path) == (W, H):
        _, _, rows = ps.read_png(path)
        return rows
    if not shutil.which("sips"):
        raise SystemExit(f"{path}: not an {W}x{H} PNG, and auto-resizing requires macOS (sips)")

    def sips(*args):
        r = subprocess.run(["sips", *args], capture_output=True, text=True)
        if r.returncode:
            raise SystemExit(f"{path}: sips failed: {r.stderr.strip() or r.stdout.strip()}")
        return r.stdout

    info = sips("-g", "pixelWidth", "-g", "pixelHeight", path)
    sw, sh = (int(line.split()[-1]) for line in info.splitlines()[1:3])
    pick = max if fit == "fill" else min
    scale = pick(W / sw, H / sh)
    rw, rh = pick(W, round(sw * scale)), pick(H, round(sh * scale))
    with tempfile.TemporaryDirectory() as tmp:
        scaled = os.path.join(tmp, "scaled.bmp")
        final = os.path.join(tmp, "final.bmp")
        sips("-s", "format", "bmp", "--matchTo", ps.SRGB,
             "--resampleHeightWidth", str(rh), str(rw), path, "--out", scaled)
        if fit == "fill":
            sips("--cropToHeightWidth", str(H), str(W), scaled, "--out", final)
        else:
            sips("--padToHeightWidth", str(H), str(W), "--padColor", "000000", scaled, "--out", final)
        rows = ps.read_bmp(final)
    if (len(rows[0]), len(rows)) != (W, H):
        raise SystemExit(f"{path}: sips produced {len(rows[0])}x{len(rows)}, expected {W}x{H}")
    return rows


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


def _patch_e0_text(e0_le, title=None, text=None):
    """Patch boot title and/or version text inside Entry 0 seg2 and recompute Entry 0 CRC32."""
    h = struct.unpack_from("<13I", e0_le, 0)
    magic, size, crc, kind, nseg, _entry = h[:6]
    assert magic == 0x230B0C5E and kind == 2 and nseg == 4 and size == len(e0_le)
    assert zlib.crc32(e0_le[0x34:size]) == crc

    out = bytearray(e0_le)
    off = 0x34
    seg2_file_off = None
    seg2_len = None
    for _ in range(nseg):
        sl, dst, nxt = struct.unpack_from("<3I", out, off)
        if dst == SEG2_BASE:
            seg2_file_off, seg2_len = off + 12, sl
            break
        off = nxt
    assert seg2_file_off is not None

    def s2(addr):
        rel = addr - SEG2_BASE
        assert 0 <= rel < seg2_len
        return seg2_file_off + rel

    if title is not None:
        tb = title.encode("ascii")
        if not (0 < len(tb) <= TITLE_MAX) or any(c < 32 or c > 126 for c in tb):
            raise SystemExit(f"lt_splash: --title must be 1..{TITLE_MAX} printable ASCII chars")
        ins = struct.unpack_from("<H", out, s2(TITLE_LEN_INSN))[0]
        assert (ins & 0xFF00) == 0x2200, f"unexpected title len insn at {TITLE_LEN_INSN:#x}: {ins:#06x}"
        out[s2(TITLE_SITE): s2(TITLE_SITE) + TITLE_MAX + 1] = tb.ljust(TITLE_MAX + 1, b"\x00")
        struct.pack_into("<H", out, s2(TITLE_LEN_INSN), 0x2200 | len(tb))

    if text is not None:
        xb = text.encode("ascii")
        if not (0 < len(xb) <= TEXT_MAX) or any(c < 32 or c > 126 for c in xb):
            raise SystemExit(f"lt_splash: --text must be 1..{TEXT_MAX} printable ASCII chars")
        for addr, expect in VERSION_STORE_SITES:
            cur = bytes(out[s2(addr): s2(addr) + 4])
            if cur not in (expect, NOP4):
                raise SystemExit(f"lt_splash: unexpected bytes at {addr:#x}: {cur.hex()}")
            out[s2(addr): s2(addr) + 4] = NOP4
        out[s2(TEXT_SITE): s2(TEXT_SITE) + TEXT_MAX + 1] = xb.ljust(TEXT_MAX + 1, b"\x00")

    struct.pack_into("<I", out, 8, zlib.crc32(out[0x34:size]) & 0xFFFFFFFF)
    return bytes(out)


def cmd_export(args):
    data, _ = _read_l6ia(args.input)
    ents = l6ia.parse(data)
    e8 = l6ia.swap32(data[ents[8]["payload_off"]: ents[8]["payload_off"] + ents[8]["payload_len"]])
    e9 = l6ia.swap32(data[ents[9]["payload_off"]: ents[9]["payload_off"] + ents[9]["payload_len"]])
    im = image_store.image(e8, e9, SPLASH_NAME)
    rows = decode_rgb555(e9[im.offset: im.offset + im.length])
    ps.write_png(args.output, rows)
    print(f"[+] exported {W}x{H} {SPLASH_NAME.decode()} to {args.output}")


def cmd_patch(args):
    if not args.image and args.title is None and args.text is None:
        raise SystemExit("lt_splash: provide at least one of --image, --title, or --text")

    data, donor_raw = _read_l6ia(args.input)
    ents = l6ia.parse(data)
    assert len(ents) == 16, f"expected 16 L6IA entries (Helix LT), got {len(ents)}"
    replaced = {}

    if args.image:
        e8 = l6ia.swap32(data[ents[8]["payload_off"]: ents[8]["payload_off"] + ents[8]["payload_len"]])
        e9 = bytearray(l6ia.swap32(data[ents[9]["payload_off"]: ents[9]["payload_off"] + ents[9]["payload_len"]]))
        im = image_store.image(e8, e9, SPLASH_NAME)
        assert im.length == W * H * 2 and im.bpp == 16
        rows = load_picture(args.image, fit=args.fit)
        px = encode_rgb555(rows)
        e9[im.offset: im.offset + im.length] = px
        replaced[9] = bytes(e9)
        print(f"[+] patched Entry 9 '{SPLASH_NAME.decode()}' ({W}x{H} RGB555, {len(px)} B @ {im.offset:#x})")

    if args.title is not None or args.text is not None:
        e0 = l6ia.swap32(data[ents[0]["payload_off"]: ents[0]["payload_off"] + ents[0]["payload_len"]])
        replaced[0] = _patch_e0_text(e0, title=args.title, text=args.text)
        if args.title is not None:
            print(f"[+] patched boot title -> {args.title!r}")
        if args.text is not None:
            print(f"[+] patched boot text  -> {args.text!r}")

    data, _, _ = l6ia.rebuild_archive(data, replaced)

    # Verify all 16 L6IA entries (Fletcher + CRC32 + Entry 0 internal CRC32)
    ents = l6ia.parse(data)
    for i, e in enumerate(ents):
        body = data[e["off"] + l6ia.EH: e["payload_off"] + e["payload_len"]]
        assert l6ia.fletcher_words(body) == (e["h1"], e["h2"]), f"entry {i} fletcher mismatch"
        pl_le = l6ia.swap32(data[e["payload_off"]: e["payload_off"] + e["payload_len"]])
        assert (zlib.crc32(pl_le) & 0xFFFFFFFF) == e["crc32"], f"entry {i} CRC mismatch"
        if i == 0:
            sz = struct.unpack_from("<I", pl_le, 4)[0]
            assert zlib.crc32(pl_le[0x34:sz]) == struct.unpack_from("<I", pl_le, 8)[0], "entry 0 internal CRC mismatch"

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    if args.output.lower().endswith(".l6ia"):
        open(args.output, "wb").write(data)
        print(f"[+] wrote {args.output} ({len(data)} B, L6IA ready for tools/lt_ramrun.sh)")
    else:
        donor_path = args.donor or (args.input if donor_raw is not None else None)
        if not donor_path:
            raise SystemExit("lt_splash: writing .hxf from .l6ia input requires --donor <stock.hxf>")
        hxf.pack_hxf(data, donor_path, args.output)
        print(f"[+] wrote {args.output} (HXF verified)")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_exp = sub.add_parser("export", help="export the current 800x350 splash PNG")
    p_exp.add_argument("input", help="input Helix LT .hxf or .l6ia")
    p_exp.add_argument("output", help="output .png path")

    p_pat = sub.add_parser("patch", help="patch splash image and/or boot text")
    p_pat.add_argument("input", help="input Helix LT .hxf or .l6ia (stock, CANARY, NAM2, NAM4)")
    p_pat.add_argument("-o", "--output", required=True, help="output .l6ia (fast for RAM) or .hxf")
    p_pat.add_argument("--image", help="replacement picture (800x350 PNG, or any PNG/JPEG/HEIC via macOS sips)")
    p_pat.add_argument("--fit", choices=("fill", "fit"), default="fill",
                       help="resize mode when image is not 800x350 (default: fill)")
    p_pat.add_argument("--title", help=f"replace 'Firmware' line (1..{TITLE_MAX} ASCII chars)")
    p_pat.add_argument("--text", help=f"replace 'Version 3.80.0' line (1..{TEXT_MAX} ASCII chars)")
    p_pat.add_argument("--donor", help="stock .hxf donor header (only needed if input is .l6ia and output is .hxf)")

    args = ap.parse_args()
    {"export": cmd_export, "patch": cmd_patch}[args.cmd](args)


if __name__ == "__main__":
    main()
