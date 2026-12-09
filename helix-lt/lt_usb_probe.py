#!/usr/bin/env python3
"""lt_usb_probe.py - read-only macOS USB watcher for Helix LT RAM-boot bring-up.

Reads macOS IOKit USB registry (`ioreg -p IOUSB -l -w 0`) without opening or
claiming any USB device and without writing anything to the pedal.

Highlights:
  - 0e41:*      Line 6 devices (normal mode or 6+12 software update mode)
  - 1fc9:000c   NXP LPC43xx silicon ROM DFU bootloader (Path A zero-flash entry!)
  - 1209:0001   Our RAM-boot loader (`ramboot`)

Usage:
    python3 helix-lt/lt_usb_probe.py --once
    python3 helix-lt/lt_usb_probe.py --watch
"""
import argparse
import re
import subprocess
import sys
import time

KNOWN = {
    (0x1FC9, 0x000C): "*** NXP ROM DFU (1fc9:000c) — ZERO-FLASH PATH A AVAILABLE! ***",
    (0x1209, 0x0001): "RAM-boot loader (1209:0001)",
    (0x0E41, 0x424A): "Line 6 Helix LT",
    (0x0E41, 0x4244): "Line 6 Helix (alt)",
    (0x0E41, 0x4240): "Line 6 Helix Floor",
    (0x0E41, 0x4241): "Line 6 Helix Rack",
    (0x0E41, 0x4246): "Line 6 HX Stomp",
    (0x0E41, 0x4253): "Line 6 HX Stomp XL",
}

INTERESTING_VIDS = {0x0E41, 0x1FC9, 0x1209}


def scan_macos_usb():
    """Return list of dicts for attached USB devices from ioreg (read-only)."""
    out = subprocess.check_output(["ioreg", "-r", "-c", "IOUSBHostDevice", "-l", "-w", "0"], text=True, errors="replace")
    devices = []
    cur = None
    for line in out.splitlines():
        if "+-o " in line and "<class " in line:
            if "<class IOUSBHostDevice," in line:
                if cur and "vid" in cur and "pid" in cur:
                    devices.append(cur)
                m = re.search(r"\+-o\s+([^<@]+)", line)
                cur = {"node": m.group(1).strip() if m else ""}
            else:
                if cur and "vid" in cur and "pid" in cur:
                    devices.append(cur)
                cur = None
            continue
        if cur is None:
            continue
        for key, field in (
            ('"idVendor" = ', "vid"),
            ('"idProduct" = ', "pid"),
            ('"bcdDevice" = ', "bcd"),
            ('"USB Product Name" = ', "product"),
            ('"USB Vendor Name" = ', "vendor"),
            ('"locationID" = ', "loc"),
        ):
            if key in line:
                val = line.split(key, 1)[1].strip().strip('"')
                if field in ("vid", "pid", "bcd", "loc"):
                    try:
                        cur[field] = int(val, 0)
                    except ValueError:
                        pass
                else:
                    cur[field] = val
    if cur and "vid" in cur and "pid" in cur:
        devices.append(cur)
    return devices


def fmt(d):
    vp = (d["vid"], d["pid"])
    tag = KNOWN.get(vp)
    if not tag and d["vid"] == 0x0E41:
        tag = "Line 6 USB device"
    elif not tag and d["vid"] == 0x1FC9:
        tag = "NXP USB device"
    name = d.get("product") or d.get("node") or "?"
    vendor = d.get("vendor") or ""
    extra = f" [{tag}]" if tag else ""
    bcd = f" bcd={d['bcd']:#06x}" if "bcd" in d else ""
    return f"{d['vid']:04x}:{d['pid']:04x}{bcd}  {vendor} {name}{extra}".strip()


def filter_devs(devs, show_all):
    if show_all:
        return devs
    return [d for d in devs if d["vid"] in INTERESTING_VIDS]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--watch", action="store_true", help="continuously watch USB attach/detach events")
    ap.add_argument("--once", action="store_true", help="print matching USB devices once and exit (default)")
    ap.add_argument("--all", action="store_true", help="show all USB devices, not only Line 6 / NXP / RAM loader")
    args = ap.parse_args()

    if sys.platform != "darwin":
        sys.exit("lt_usb_probe.py currently uses macOS ioreg; on Linux use `lsusb`")

    if not args.watch:
        devs = filter_devs(scan_macos_usb(), args.all)
        if not devs:
            print("No Line 6 (0e41:*), NXP (1fc9:*), or RAM loader (1209:0001) USB devices detected.")
            print("Tip: plug in your Helix LT directly to USB, or re-run with --all to list every USB device.")
            return
        for d in devs:
            print(" ", fmt(d))
        return

    print("Watching USB for Line 6 (0e41:*), NXP ROM DFU (1fc9:000c), and RAM loader (1209:0001)...")
    print("Press Ctrl+C to stop. (100% read-only — nothing is sent to the pedal.)\n")
    prev = {}
    try:
        while True:
            cur = {(d["vid"], d["pid"], d.get("loc", 0)): d for d in filter_devs(scan_macos_usb(), args.all)}
            ts = time.strftime("%H:%M:%S")
            for k, d in cur.items():
                if k not in prev:
                    print(f"[{ts}] + ATTACH  {fmt(d)}", flush=True)
            for k, d in prev.items():
                if k not in cur:
                    print(f"[{ts}] - DETACH  {fmt(d)}", flush=True)
            prev = cur
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
