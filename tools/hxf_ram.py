#!/usr/bin/env python3
"""hxf_ram.py - run a built HX Stomp (or HX Stomp XL) .hxf from RAM, writing nothing to the
eMMC: try the firmware before installing it. A power-cycle brings back what is
installed. How it works: RAM_RUN.md. The setup page (web/index.html) does the
same in the browser, over WebUSB.

    # Page Right at power-up (update mode), then:
    dfu-util -d 1fc9:000c -a 0 -D tools/ramboot/firmware-ramboot.dfu
    python3 tools/hxf_ram.py run build/HX_Stomp_v3.80.0_NAM_A2_Lite.hxf \\
        --stock HX_Stomp_v3.80.0_0x103966115.hxf

    python3 tools/hxf_ram.py plan FIRMWARE --stock STOCK.hxf [--out DIR]
                                         the same checks and layout, no unit
    python3 tools/hxf_ram.py info        what the loader reports

The changed firmware's application (entry 0) is loaded whole, checked the way
the stock bootloader checks it. Every other entry is compared with the stock
.hxf sector by sector; the sectors that differ become an overlay in SDRAM, and
two 8-byte jumps put into the application send its eMMC reads and writes
through src/ramboot/ramboot_hook.c, which serves those sectors from SDRAM. This
needs the unit's eMMC to hold the stock firmware given with --stock (or this
same build): `run` checks that first (CRC of every sector the overlay leaves to
the card, per changed entry) when the loader could start the eMMC, unless
--no-emmc-check.

Writes the application makes (presets, settings, imported IRs) go to SDRAM by
default and are gone at power-off (--writes ram); --writes pass lets those
outside the overlay reach the card.
"""
import argparse
import json
import os
import struct
import sys
import tempfile
import time
import zlib

TOOLS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS)

SECTOR = 512
VID, PID = 0x1209, 0x0001
PRODUCTS = {0x0006: "HX Stomp", 0x000B: "HX Stomp XL", 0x0004: "Helix LT"}   # .hxf HEAD word at 0x0A

# src/ramboot/ramboot.h (web/ramrun.js keeps a copy too: keep the three the same)
RB_VERSION = 1
RB_HOOK_BASE, RB_STAGE_BASE, RB_DESC, RB_FREE_END = 0x29000000, 0x29E00000, 0x29EFF000, 0x29F00000
LT_HOOK_BASE, LT_STAGE_BASE, LT_DESC, LT_FREE_END = 0x29900000, 0x29D80000, 0x29DFF000, 0x29E00000
# Helix LT chainload slot (--keep-stub): 4 KiB at top of staging area right below LT_DESC.
# Holds a 32-byte Thumb-2 copy-and-jump trampoline + header + ramboot-lt-sram.bin so the
# RAM-booted firmware keeps cmd 11 alive and accepts another RAM run without power-cycling.
LT_CHAIN_BASE = 0x29DFE000
LT_STUB_SRAM_ADDR = 0x100112B0
LT_CMD11_SITE = 0x2811A308
LT_CMD11_STOCK = bytes.fromhex("40f24b6241466ff02c00")
LT_CHAIN_TRAMP = bytes.fromhex(
    "72b607a427cc002a05d051f8043b40f8043b043af7e7bff34f8fbff36f8f2847"
)
REQ_INFO, REQ_ADDR, REQ_DATA, REQ_LEN, REQ_CRC, REQ_EMMC_CRC, REQ_GO, REQ_CMD = 0x20, 0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 2
GO_KEY, CHUNK = 0x60B0, 4096
DESC_MAGIC, MAX_COPIES = 0x47425852, 16

# src/ramboot/ramboot_hook.c's header (format version 1)
HOOK_MAGIC = 0x48425852
H_READ, H_WRITE, H_CARD, H_RCONT, H_WCONT, H_TABLE, H_MODE, H_PSLOTS, H_PDATA, H_PSECT = (
    0x08, 0x0C, 0x10, 0x14, 0x18, 0x1C, 0x20, 0x24, 0x28, 0x2C)

# The stock 3.80 applications, by the CRC of entry 0: their two eMMC functions and
# the card struct their literal names (RAM_RUN.md, docs/research/HELIX_LT_RAMBOOT.md).
# HX Stomp / XL begin: push.w {r4-r11, lr}; ldr r5, [pc, #512]; ldr.w r3, [r5, #0x248] (10 B).
# Helix LT begins:     push.w {r4-r11, lr}; ldr r4, [pc, #0x134]; sub sp, #0x1c (8 B).
APPS = {
    0x2B81E740: ("HX Stomp", {"read": (0x28da5354, 0x28da555c), "write": (0x28da5708, 0x28da5910)}, 0x281d0eac),
    0xF8CD14D3: ("HX Stomp XL", {"read": (0x28da82d4, 0x28da84dc), "write": (0x28da8688, 0x28da8890)}, 0x281d211c),
    0x1F2F56E5: ("Helix LT", {"read": (0x1000504C, 0x10005188), "write": (0x10005194, 0x100052D0)}, 0x10080000),
}
PROLOGUE = bytes.fromhex("2de9f04f804dd5f84832")
LT_PROLOGUE = bytes.fromhex("2de9f04f4d4c87b0")

# The stock bootloader's check of entry 0 (0x14005d60, 0x140021d0)
APP_MAGIC, APP_MAX = 0x230B0C5E, 0x400000
ALLOWED = ((0x10000000, 0x10020000), (0x10080000, 0x10092000), (0x20000000, 0x20010000), (0x28000000, 0x29F00000))

# Where each entry's sub-header (PART_START) and payload (PAYLOAD) live on the eMMC.
PART_START = (0x0, 0x8001, 0x8802, 0x8c03, 0x940c, 0x11005, 0x11406, 0x19407, 0x19c08,
              0x11f753, 0x120956, 0x1209f7, 0x120a98, 0x1a14da, 0x222856)
PAYLOAD = tuple(s + 1 for s in PART_START)
PART_END = PART_START[1:] + (None,)

# Helix LT 16-entry partition table from Entry 0 @ 0x2811cce4: (part_start, payload_sec, sec_count).
LT_PARTITIONS = (
    (0x000000, 0x000001, 0x004001),
    (0x004003, 0x004004, 0x004001),
    (0x008006, 0x008007, 0x000400),
    (0x008809, 0x00880A, 0x000080),
    (0x00890C, 0x00890D, 0x000800),
    (0x00910F, 0x009110, 0x007BF8),
    (0x01CFBC, 0x01CFBD, 0x000020),
    (0x01CFFD, 0x01CFFE, 0x000040),
    (0x0130E8, 0x0130E9, 0x000080),
    (0x01327B, 0x01327C, 0x006000),
    (0x11F5C8, 0x11F5C9, 0x001202),
    (0x12090C, 0x12090D, 0x080400),
    (0x12086C, 0x12086D, 0x0000A0),
    (0x1207CB, 0x1207CC, 0x0000A0),
    (0x1A134D, 0x1A134E, 0x080400),
    (0x2A3C06, 0x2A3C07, 0x113A00),
)

STOMP_PARTITIONS = tuple(
    (PART_START[i], PAYLOAD[i], (PART_END[i] - PAYLOAD[i]) if PART_END[i] else None)
    for i in range(len(PART_START))
)

PROFILES = {
    "HX Stomp": {
        "nentries": 15, "partitions": STOMP_PARTITIONS,
        "layout": (RB_HOOK_BASE, RB_STAGE_BASE, RB_DESC, RB_FREE_END),
        "hook_bin": "ramboot-hook.bin", "prologue": PROLOGUE, "cont_offset": 10,
        "overlay_subheaders": False, "entry1_label": "the bootloader",
    },
    "HX Stomp XL": {
        "nentries": 15, "partitions": STOMP_PARTITIONS,
        "layout": (RB_HOOK_BASE, RB_STAGE_BASE, RB_DESC, RB_FREE_END),
        "hook_bin": "ramboot-hook.bin", "prologue": PROLOGUE, "cont_offset": 10,
        "overlay_subheaders": False, "entry1_label": "the bootloader",
    },
    "Helix LT": {
        "nentries": 16, "partitions": LT_PARTITIONS,
        "layout": (LT_HOOK_BASE, LT_STAGE_BASE, LT_DESC, LT_FREE_END),
        "hook_bin": "ramboot-hook-lt.bin", "prologue": LT_PROLOGUE, "cont_offset": 8,
        "overlay_subheaders": True, "entry1_label": "the fallback application copy",
    },
}
KNOWN_LAYOUTS = {p["layout"] for p in PROFILES.values()}


def fail(msg):
    sys.exit(f"hxf_ram: {msg}")


# ------------------------------------------------------------------ firmware

def _cached_hxf_decompress(path, ch_data):
    """Cache zlib-decompressed .hxf payload in temp dir keyed by file size & mtime."""
    try:
        st = os.stat(path)
        name = os.path.basename(path).replace(os.sep, "_")
        cache_path = os.path.join(
            tempfile.gettempdir(), f"hxf_ram_cache_{name}_{st.st_size}_{st.st_mtime_ns}.l6ia"
        )
        if os.path.exists(cache_path):
            cached = open(cache_path, "rb").read()
            if cached[:4] == b"L6IA":
                return cached
        data = zlib.decompress(ch_data)
        tmp = f"{cache_path}.{os.getpid()}.tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, cache_path)
        return data
    except OSError:
        return zlib.decompress(ch_data)


def load_archive(path, stock=False):
    """The entries and little-endian sub-headers of an .hxf or L6IA file."""
    import hxf
    import l6ia
    raw = open(path, "rb").read()
    expected_entries = None
    if raw[:4] == b"FORM":
        ch = {c: b for c, p, s, b in hxf._chunks(raw)}
        product = struct.unpack_from(">H", ch[b"HEAD"], 0x0A)[0]
        if product not in PRODUCTS:
            fail(f"{path}: product {product:#06x} is not a supported unit ({', '.join(PRODUCTS.values())})")
        expected_entries = PROFILES[PRODUCTS[product]]["nentries"]
        data = _cached_hxf_decompress(path, ch[b"data"]) if stock else zlib.decompress(ch[b"data"])
    elif raw[:4] == b"L6IA":
        if stock:
            fail(f"{path}: --stock must be the unit's stock .hxf (its HEAD names the product)")
        data = raw
    else:
        fail(f"{path}: neither an .hxf nor an L6IA archive")
    ents = l6ia.parse(data)
    valid_counts = {expected_entries} if expected_entries is not None else {p["nentries"] for p in PROFILES.values()}
    if len(ents) not in valid_counts:
        fail(f"{path}: {len(ents)} entries, expected {' or '.join(str(n) for n in sorted(valid_counts))}")
    payloads = [l6ia.swap32(data[e["payload_off"]: e["payload_off"] + e["payload_len"]]) for e in ents]
    subs = [l6ia.swap32(e["sub"]) for e in ents]
    return payloads, subs


def load(path, stock=False):
    """The entries of an .hxf or L6IA file, in the eMMC's (little-endian) form."""
    return load_archive(path, stock=stock)[0]


def app_of(e0):
    """The APPS entry (unit, eMMC functions, card) of a stock entry 0, or None."""
    return APPS.get(zlib.crc32(e0[0x34:struct.unpack_from("<I", e0, 4)[0]]))


def app_segments(e0):
    """Entry 0's segments [(addr, bytes)] and entry point, with every check the bootloader makes."""
    if len(e0) < 0x34:
        fail("entry 0 is too short")
    h = struct.unpack_from("<13I", e0, 0)
    magic, size, crc, kind, nseg, entry = h[:6]
    if magic != APP_MAGIC or kind != 2:
        fail(f"entry 0: magic {magic:#x} / field {kind}: not an application image")
    if size > APP_MAX or size > len(e0):
        fail(f"entry 0: size {size:#x} (at most {APP_MAX:#x})")
    if crc == 0 or zlib.crc32(e0[0x34:size]) != crc:
        fail("entry 0: CRC does not match its header (the bootloader would stop here)")
    if h[8] & 1:
        fail("entry 0: flags bit 0 set (the bootloader refuses it)")
    segs, off = [], 0x34
    for _ in range(nseg):
        n, addr, _end = struct.unpack_from("<3I", e0, off)
        body = e0[off + 12: off + 12 + n]
        if len(body) != n or not any(lo <= addr and addr + n <= hi for lo, hi in ALLOWED):
            fail(f"entry 0: segment {addr:#x}+{n:#x} outside the bootloader's ranges")
        segs.append((addr, body))
        off += 12 + n
    if not any(a <= (entry & ~1) < a + len(b) for a, b in segs):
        fail(f"entry 0: entry point {entry:#x} is in no segment")
    return segs, entry


def seg_read(segs, addr, n):
    for a, b in segs:
        if a <= addr and addr + n <= a + len(b):
            return b[addr - a: addr - a + n]
    fail(f"{addr:#x}: not in the application")


def seg_patch(segs, addr, data):
    for i, (a, b) in enumerate(segs):
        if a <= addr and addr + len(data) <= a + len(b):
            segs[i] = (a, b[:addr - a] + data + b[addr - a + len(data):])
            return
    fail(f"{addr:#x}: not in the application")


def overlay(stock, new, partitions=STOMP_PARTITIONS, stock_subs=None, new_subs=None,
            overlay_subheaders=False, entry1_label="the bootloader"):
    """[(sector, data)] for every sector of entries 1.. that differs from stock,
    and a line per changed entry."""
    out, notes = [], []
    for i in range(1, len(new)):
        a, b = stock[i], new[i]
        if a == b:
            continue
        if i == 1:
            fail(f"entry 1 ({entry1_label}) differs from stock: not something to run from RAM")
        part_start, payload_sec, sec_count = partitions[i]
        room = sec_count * SECTOR if sec_count is not None else None
        if room is not None and len(b) > room:
            fail(f"entry {i}: {len(b):#x} bytes, its partition holds {room:#x}")
        n = 0
        if overlay_subheaders and stock_subs is not None and new_subs is not None and stock_subs[i] != new_subs[i]:
            out.append((part_start, new_subs[i]))
            n += 1
        for k in range(0, len(b), SECTOR):
            sb = b[k:k + SECTOR].ljust(SECTOR, b"\0")
            sa = a[k:k + SECTOR]
            if len(sa) < SECTOR or sa != sb:      # past stock's end the card holds nothing we know
                out.append((payload_sec + k // SECTOR, sb))
                n += 1
        notes.append((i, len(a), len(b), n))
    return out, notes


def runs_of(sectors):
    runs = []
    for s, d in sorted(sectors):
        if runs and runs[-1][0] + len(runs[-1][1]) // SECTOR == s:
            runs[-1][1].extend(d)
        else:
            runs.append([s, bytearray(d)])
    return runs


def plan(firmware, stock_path, writes="ram", pool_sectors=4096, hook_bin=None,
         keep_stub=False, stub_bin=None):
    """Everything to load: regions [(addr, bytes, label)], the stock entries,
    the checks of the eMMC [(first sector, count, crc)] and a summary."""
    stock, stock_subs = load_archive(stock_path, stock=True)
    new, new_subs = load_archive(firmware)
    if len(new) != len(stock):
        fail(f"{firmware}: {len(new)} entries, stock has {len(stock)}")
    app = app_of(stock[0])
    if app is None:
        fail(f"{stock_path}: not a 3.80 application this tool knows (its hook addresses are 3.80's)")
    unit, emmc_funcs, card = app
    prof = PROFILES[unit]
    hook_base, stage_base, desc_addr, free_end = prof["layout"]
    prologue, cont_offset = prof["prologue"], prof["cont_offset"]
    partitions = prof["partitions"]

    segs, entry = app_segments(new[0])
    if [a for a, _ in app_segments(stock[0])[0]] != [a for a, _ in segs]:
        fail(f"{firmware} is not built from the {unit}'s firmware given with --stock")

    hook_bin = hook_bin or os.path.join(TOOLS, "ramboot", prof["hook_bin"])
    if not os.path.exists(hook_bin):
        fail(f"{hook_bin} missing (make -C src/ramboot)")
    hook = bytearray(open(hook_bin, "rb").read())
    if struct.unpack_from("<2I", hook, 0) != (HOOK_MAGIC, 1):
        fail(f"{hook_bin}: not a version 1 hook")

    # the two jumps: ldr.w pc, [pc, #0] and the hook's address
    for name, (fn, lit) in emmc_funcs.items():
        if seg_read(segs, fn, len(prologue)) != prologue or struct.unpack("<I", seg_read(segs, lit, 4))[0] != card:
            fail(f"the application's {name}_blocks at {fn:#x} is not the one this tool knows")
        target = struct.unpack_from("<I", hook, H_READ if name == "read" else H_WRITE)[0]
        if not (hook_base <= target < stage_base):
            fail(f"{hook_bin}: {name}_hook {target:#x} is outside {unit}'s hook range {hook_base:#x}..{stage_base:#x}")
        seg_patch(segs, fn, bytes.fromhex("dff800f0") + struct.pack("<I", target))

    sectors, notes = overlay(
        stock, new, partitions=partitions, stock_subs=stock_subs, new_subs=new_subs,
        overlay_subheaders=prof["overlay_subheaders"], entry1_label=prof["entry1_label"],
    )
    runs = runs_of(sectors)
    table = hook_base + ((len(hook) + 15) & ~15)
    data = (table + 4 + 12 * len(runs) + 15) & ~15
    blob = bytearray(struct.pack("<I", len(runs)))
    at = data
    for s, d in runs:
        blob += struct.pack("<3I", s, len(d) // SECTOR, at)
        at += len(d)
    blob = blob.ljust(data - table, b"\0") + b"".join(bytes(d) for _, d in runs)
    pslots = (at + 15) & ~15
    auto_pool = pool_sectors is None
    if auto_pool:
        avail = max(0, stage_base - pslots - SECTOR)
        pool_sectors = min(4096, avail // (SECTOR + 4))
    pdata = (pslots + 4 * pool_sectors + SECTOR - 1) & ~(SECTOR - 1)
    end = pdata + SECTOR * pool_sectors
    if end > stage_base or (auto_pool and pool_sectors < 256):
        fail(f"overlay and pool end at {end:#x}, past {stage_base:#x}: too much changed (or a smaller --pool)")
    struct.pack_into("<I", hook, H_CARD, card)
    struct.pack_into("<2I", hook, H_RCONT,
                     emmc_funcs["read"][0] + cont_offset + 1,
                     emmc_funcs["write"][0] + cont_offset + 1)
    struct.pack_into("<I", hook, H_TABLE, table)
    struct.pack_into("<I", hook, H_MODE, 0 if writes == "ram" else 1)
    struct.pack_into("<3I", hook, H_PSLOTS, pslots, pdata, pool_sectors)
    hook_region = bytes(hook).ljust(table - hook_base, b"\0") + bytes(blob)
    hook_region = hook_region.ljust(pdata - hook_base, b"\0")       # pool keys zero (pool data need not be sent)

    # Optional Helix LT --keep-stub: hook cmd 11 in seg2 -> SDRAM chainload trampoline at
    # LT_CHAIN_BASE (0x29DFE000) holding ramboot-lt-sram.bin so back-to-back RAM runs work
    # without power-cycling or touching seg0's cave (works even with large seg0 NAM builds).
    chain_region = None
    stage_limit = desc_addr
    if keep_stub:
        if unit != "Helix LT":
            fail(f"--keep-stub is only supported for Helix LT (not {unit})")
        stub_path = stub_bin or os.path.join(TOOLS, "ramboot", "ramboot-lt-sram.bin")
        if not os.path.exists(stub_path):
            fail(f"{stub_path} missing (make -C src/ramboot)")
        stub = open(stub_path, "rb").read()
        if not stub or len(stub) % 4 != 0 or 0x40 + len(stub) > desc_addr - LT_CHAIN_BASE:
            fail(f"{stub_path}: invalid size {len(stub)} B for chainload slot")
        site_bytes = seg_read(segs, LT_CMD11_SITE, len(LT_CMD11_STOCK))
        if site_bytes != LT_CMD11_STOCK and site_bytes[:4] != bytes.fromhex("dff800f0"):
            fail(f"unexpected bytes at Helix LT cmd 11 site {LT_CMD11_SITE:#x}: {site_bytes.hex()}")
        seg_patch(segs, LT_CMD11_SITE, bytes.fromhex("dff800f0") + struct.pack("<I", LT_CHAIN_BASE | 1))
        hdr = struct.pack("<4I", LT_STUB_SRAM_ADDR, LT_CHAIN_BASE + 0x40, len(stub), LT_STUB_SRAM_ADDR | 1)
        chain_blob = (LT_CHAIN_TRAMP + hdr).ljust(0x40, b"\x00") + stub
        chain_region = (LT_CHAIN_BASE, chain_blob, "chainload RAM stub (cmd 11)")
        stage_limit = LT_CHAIN_BASE

    # SDRAM segments go straight to their place; SRAM ones are staged and copied at the jump
    regions, copies, stage = [], [], stage_base
    for a, b in segs:
        b = b + bytes(-len(b) % 4)
        if a >= 0x28000000:
            if a < free_end and a + len(b) > hook_base:
                fail(f"application segment {a:#x}+{len(b):#x} overlaps the free SDRAM this tool uses")
            regions.append((a, b, f"segment {a:#010x}"))
        else:
            regions.append((stage, b, f"segment {a:#010x} (staged)"))
            copies.append((a, stage, len(b)))
            stage = (stage + len(b) + 15) & ~15
    if stage > stage_limit or len(copies) > MAX_COPIES:
        fail("the SRAM segments do not fit the staging area")
    param = struct.unpack_from("<I", new[0], 0x18)[0]
    desc = struct.pack("<4I", DESC_MAGIC, entry, len(copies), param) + b"".join(struct.pack("<3I", *c) for c in copies)
    regions.append((hook_base, hook_region, "hook, overlay table and sectors"))
    if chain_region is not None:
        regions.append(chain_region)
    regions.append((desc_addr, desc, "boot descriptor"))

    checks = []                                 # the sectors the overlay leaves to the card must be stock
    for i, la, lb, n in notes:
        payload_sec = partitions[i][1]
        full = la // SECTOR
        for k in range(0, full, 2048):
            c = min(2048, full - k)
            checks.append((payload_sec + k, c, zlib.crc32(stock[i][k * SECTOR:(k + c) * SECTOR]), i))
    summary = {
        "entry": entry, "segments": [(a, len(b)) for a, b in segs], "changed": notes,
        "overlay_sectors": len(sectors), "runs": len(runs), "table": table, "pool": (pslots, pdata, pool_sectors),
        "end": end, "writes": writes, "unit": unit, "layout": prof["layout"], "keep_stub": keep_stub,
    }
    return regions, checks, summary


def describe(summary, checks):
    print(f"[+] {summary['unit']} application: entry {summary['entry']:#x}, " +
          ", ".join(f"{a:#x}+{n:#x}" for a, n in summary["segments"]))
    for i, la, lb, n in summary["changed"]:
        print(f"[+] entry {i}: {la:#x} -> {lb:#x} bytes, {n} sectors ({n * SECTOR / 1024:.0f} KiB) in the overlay")
    if not summary["changed"]:
        print("[+] no entry but the application differs from stock: no overlay")
    print(f"[+] overlay {summary['overlay_sectors']} sectors in {summary['runs']} runs at {summary['table']:#x}; "
          f"write pool {summary['pool'][2]} sectors; SDRAM used up to {summary['end']:#x}; writes: {summary['writes']}")
    if summary.get("keep_stub"):
        print(f"[+] chainload stub: cmd 11 -> {LT_CHAIN_BASE:#x} -> {LT_STUB_SRAM_ADDR:#x} "
              f"(next RAM run needs no power-cycle)")
    print(f"[+] eMMC check: {sum(c for _, c, _, _ in checks)} stock sectors in {len(checks)} pieces")


# ------------------------------------------------------------------ device

class Loader:
    def __init__(self, wait=10, expected_layout=None):
        import usb.core
        end = time.time() + wait
        while True:
            self.dev = usb.core.find(idVendor=VID, idProduct=PID)
            if self.dev is not None or time.time() >= end:
                break
            time.sleep(0.2)
        if self.dev is None:
            fail("no loader on USB (1209:0001): Page Right at power-up, then "
                 "dfu-util -d 1fc9:000c -a 0 -D tools/ramboot/firmware-ramboot.dfu")
        try:
            self.dev.set_configuration()
        except Exception:
            pass
        info = bytes(self.dev.ctrl_transfer(0xC0, REQ_INFO, 0, 0, 64, timeout=2000))
        if info[:4] != b"RAMB":
            fail("the image on USB is not the RAM loader (another image of ours?)")
        f = struct.unpack_from("<12I", info, 4)
        self.info = dict(version=f[0], flags=f[1], core_mhz=f[2], emc_mhz=f[3], emmc_status=f[4],
                         emmc_sectors=f[5], sdram_bad_at=f[6], layout=f[7:11], chunk=f[11])
        valid_layouts = {tuple(expected_layout)} if expected_layout is not None else KNOWN_LAYOUTS
        if f[0] != RB_VERSION or tuple(f[7:11]) not in valid_layouts or f[11] != CHUNK:
            fail("the loader layout/version does not match this unit: load the matching RAM loader again")

    def out(self, req, arg=0, data=None, timeout=5000):
        self.dev.ctrl_transfer(0x40, req, arg & 0xFFFF, arg >> 16, data, timeout=timeout)

    def into(self, req, arg, n, timeout=5000):
        return bytes(self.dev.ctrl_transfer(0xC0, req, arg & 0xFFFF, arg >> 16, n, timeout=timeout))

    def write(self, addr, data, label):
        self.out(REQ_ADDR, addr)
        t0 = time.time()
        for k in range(0, len(data), CHUNK):
            self.out(REQ_DATA, 0, data[k:k + CHUNK])
            if k % (64 * CHUNK) == 0 or k + CHUNK >= len(data):
                done = min(k + CHUNK, len(data))
                print(f"\r    {label}: {done / 1024:.0f}/{len(data) / 1024:.0f} KiB ({time.time() - t0:.0f} s)",
                      end="", flush=True)
        print()
        self.out(REQ_ADDR, addr)
        self.out(REQ_LEN, len(data))
        got = struct.unpack("<I", self.into(REQ_CRC, 0, 4, timeout=30000))[0]
        if got != zlib.crc32(data):
            fail(f"{label}: CRC in SDRAM {got:#010x}, sent {zlib.crc32(data):#010x}")

    def emmc_crc(self, first, count):
        self.out(REQ_LEN, count)
        crc, status = struct.unpack("<2I", self.into(REQ_EMMC_CRC, first, 8, timeout=120000))
        if status:
            fail(f"eMMC read failed at sectors {first:#x}+{count:#x} (status {status:#x})")
        return crc


def cmd_info(args):
    d = Loader()
    i = d.info
    if i["flags"] & 2:
        emmc_msg = f"{i['emmc_sectors']} sectors"
    elif i["emmc_status"] == 0xFFFFFFFF:
        emmc_msg = "deferred to app"
    else:
        emmc_msg = f"not started (status {i['emmc_status']:#x})"
    print(f"RAM loader v{i['version']}: SDRAM {'ok' if i['flags'] & 1 else 'FAILED at %#x' % i['sdram_bad_at']}, "
          f"core {i['core_mhz']} MHz, EMC {i['emc_mhz']} MHz; eMMC {emmc_msg}")


def cmd_plan(args):
    regions, checks, summary = plan(args.firmware, args.stock, args.writes, args.pool, keep_stub=args.keep_stub)
    describe(summary, checks)
    total = sum(len(b) for _, b, _ in regions)
    print(f"[+] {total / 1024:.0f} KiB to send in {len(regions)} regions")
    if args.out:
        os.makedirs(args.out, exist_ok=True)
        meta = {"regions": [], "checks": checks, "summary": summary}
        for k, (a, b, label) in enumerate(regions):
            name = f"{k:02d}_{a:08x}.bin"
            open(os.path.join(args.out, name), "wb").write(b)
            meta["regions"].append({"addr": a, "file": name, "label": label})
        json.dump(meta, open(os.path.join(args.out, "plan.json"), "w"), indent=1)
        print(f"[+] written to {args.out}")


def cmd_run(args):
    regions, checks, summary = plan(args.firmware, args.stock, args.writes, args.pool, keep_stub=args.keep_stub)
    describe(summary, checks)
    d = Loader(expected_layout=summary["layout"])
    i = d.info
    if not i["flags"] & 1:
        fail(f"the loader's SDRAM test failed at {i['sdram_bad_at']:#x}")
    print(f"[+] loader: core {i['core_mhz']} MHz, EMC {i['emc_mhz']} MHz")
    if checks and not args.no_emmc_check:
        if not i["flags"] & 2:
            if i["emmc_status"] == 0xFFFFFFFF:
                print("[+] eMMC check deferred (LT RAM loader leaves eMMC cold-init to the booted app)")
            else:
                print(f"[!] the loader could not start the eMMC (status {i['emmc_status']:#x}): not checked")
            checks = []
        t0 = time.time()
        for n, (first, count, crc, entry) in enumerate(checks):
            if d.emmc_crc(first, count) != crc:
                fail(f"entry {entry} on the eMMC (sectors {first:#x}+{count:#x}) is not the stock firmware "
                     f"given with --stock: the overlay would be wrong")
            print(f"\r    eMMC: {n + 1}/{len(checks)} pieces match stock ({time.time() - t0:.0f} s)", end="", flush=True)
        print()
    for a, b, label in regions:
        d.write(a, b, label)
    print("[+] all regions checked in SDRAM; starting the application")
    d.out(REQ_GO, GO_KEY)
    import usb.core
    end = time.time() + 5
    while time.time() < end and usb.core.find(idVendor=VID, idProduct=PID) is not None:
        time.sleep(0.2)
    if usb.core.find(idVendor=VID, idProduct=PID) is not None:
        fail("the loader is still on USB: it refused the boot descriptor")
    print("[+] started: the loader has left USB. A power-cycle returns to the stock firmware.")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "run"):
        p = sub.add_parser(name)
        p.add_argument("firmware", help="the .hxf (or L6IA) to run")
        p.add_argument("--stock", required=True, help="the stock 3.80 .hxf the unit holds (HX Stomp, HX Stomp XL, or Helix LT)")
        p.add_argument("--writes", choices=("ram", "pass"), default="ram",
                       help="where the application's eMMC writes go (default: SDRAM only)")
        p.add_argument("--pool", type=int, default=None,
                       help="sectors of SDRAM for written sectors (default: auto up to 4096)")
        p.add_argument("--keep-stub", action="store_true",
                       help="Helix LT: keep the cmd 11 RAM-boot stub alive in SDRAM so the next RAM run needs no power-cycle")
        if name == "plan":
            p.add_argument("--out", help="write the regions and plan.json here")
        else:
            p.add_argument("--no-emmc-check", action="store_true",
                           help="do not check that the eMMC holds the stock firmware first")
    sub.add_parser("info")
    args = ap.parse_args()
    {"plan": cmd_plan, "run": cmd_run, "info": cmd_info}[args.cmd](args)


if __name__ == "__main__":
    main()
