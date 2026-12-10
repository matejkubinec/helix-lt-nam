#!/usr/bin/env python3
"""lt_ram_trigger.py - ask a Helix LT running the one-time RAMSTUB firmware to
enter its SRAM RAM-boot loader (re-enumerates as 1209:0001).

Speaks the exact Line 6 MsgPort stream protocol on interface 0 (port 0xEF,
service 3) reused from tools/hx_dfu_reboot.py:
  1. Connect stream to 0x03EF, select service 3, version handshake
  2. QueryUpdateProtocolInfo (cmd 1) & QueryDeviceInfo (cmd 3)
  3. EnterUpdateMode (cmd 2) -> stock updater enters state 1 cleanly
  4. Send unused cmd 11 (AA 00 00 0B) -> RAMSTUB jumps to ramboot_lt_entry,
     pauses Cortex-M0/USB0, and re-enumerates as 1209:0001 (RAMB).

Safe read-only modes:
  --dry-run     Simulate the full handshake without touching USB
  --probe-only  Connect to real Helix LT (0e41:424a), run cmd 1 & cmd 3 only,
                and exit WITHOUT entering update mode or sending cmd 11.
"""
import argparse
import os
import struct
import sys
import time

TOOLS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS)
import hx_dfu_reboot as proto  # noqa: E402

VID_LINE6 = 0x0E41
PID_HELIX_LT = 0x424A
VID_LOADER, PID_LOADER = 0x1209, 0x0001


class LtDryLink(proto.DryLink):
    """DryLink extended to accept cmd 11 cleanly after cmd 2."""

    def write(self, data, what):
        m = proto.parse_in_transfer(data)[0]
        if (m["flags"] or 0) & proto.F_DATA and self.stage == 2 and m["data"] == b"\xAA\x00\x00\x0B":
            print("OUT ep 0x01 %3d bytes  %-26s %s" % (len(data), what, proto.hexs(data)))
            print("    [dry-run] device jumps to ramboot_lt_entry -> re-enumerates as 1209:0001")
            return
        super().write(data, what)


def run_trigger(link, args):
    st = proto.Stream(link, args.local_addr, proto.REMOTE_ADDR, heartbeat=not args.no_heartbeat)
    link.purge(0.2 if args.dry_run else 1.0)

    print("-- connect stream to port 0x%04x" % proto.REMOTE_ADDR)
    st.connect(args.timeout)

    print("-- select service 3 on port 0xEF")
    st.write(struct.pack("<HHIB", 0, 3, 1, 3), "select service 3", args.timeout)
    st.sleep(0.0 if args.dry_run else 0.425)

    print("-- version handshake")
    st.write(struct.pack("<HHI", 1, 0, 2) + b"\0\0", "version msg", args.timeout)
    hdr = st.read(8, args.timeout, "hello header")
    _a, svc, ln = struct.unpack("<HHI", hdr)
    if ln != 2:
        raise proto.ProtocolError("unexpected hello length %d (header %s)" % (ln, proto.hexs(hdr)))
    st.read(ln, args.timeout, "hello payload")
    print("    hello ok: service %d" % svc)
    st.window_update()

    print("-- QueryUpdateProtocolInfo (cmd 1)")
    st.write(b"\xAA\x00\x00\x01", "cmd 1", args.timeout)
    pi = st.read(4, args.timeout, "ProtocolInfo")
    print("    ProtocolInfo: %s" % proto.hexs(pi))
    st.window_update()

    print("-- QueryDeviceInfo (cmd 3)")
    st.write(b"\xAA\x00\x00\x03", "cmd 3", args.timeout)
    di = st.read(36, args.timeout, "DevInfo")
    print("    DevInfo: %s" % proto.hexs(di))
    st.window_update()

    if args.probe_only:
        print("[+] --probe-only succeeded (read-only; pedal untouched)")
        return

    print("-- EnterUpdateMode (cmd 2)")
    st.write(b"\xAA\x00\x00\x02", "cmd 2", args.timeout)
    res = st.read(4, args.timeout, "DeviceResult")
    code = struct.unpack("<i", res)[0]
    print("    DeviceResult: %d" % code)
    if code < 0:
        raise proto.ProtocolError("device refused EnterUpdateMode (result %d)" % code)
    st.window_update()

    print("-- EnterRamBoot (cmd 11) -> RAMSTUB switches USB to 1209:0001")
    st.write(b"\xAA\x00\x00\x0B", "cmd 11", args.timeout)


def wait_for_loader(seconds):
    import usb.core
    print("waiting up to %d s for %04x:%04x ..." % (seconds, VID_LOADER, PID_LOADER))
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if usb.core.find(idVendor=VID_LOADER, idProduct=PID_LOADER) is not None:
            print("RAM loader present: %04x:%04x" % (VID_LOADER, PID_LOADER))
            return True
        time.sleep(0.25)
    print("warning: %04x:%04x did not appear within %d s" % (VID_LOADER, PID_LOADER, seconds))
    return False


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--pid", type=lambda s: int(s, 0), default=PID_HELIX_LT,
                    help="USB product id of Helix LT (default 0x424a)")
    ap.add_argument("--dry-run", action="store_true", help="simulate full handshake, touch no USB")
    ap.add_argument("--probe-only", action="store_true",
                    help="read-only check: run cmd 1 & cmd 3 only, do not enter update/RAM mode")
    ap.add_argument("--mtu", type=int, default=512)
    ap.add_argument("--timeout", type=float, default=3.0)
    ap.add_argument("--wait", type=int, default=15, help="seconds to wait for 1209:0001 (0 = skip)")
    ap.add_argument("--no-heartbeat", action="store_true")
    ap.add_argument("--local-addr", type=lambda s: int(s, 0), default=proto.LOCAL_ADDR)
    args = ap.parse_args()

    if not args.dry_run and not args.probe_only:
        import usb.core
        if usb.core.find(idVendor=VID_LOADER, idProduct=PID_LOADER) is not None:
            print("RAM loader 1209:0001 is already present on USB")
            return

    try:
        link = LtDryLink(args.mtu) if args.dry_run else proto.UsbLink(args.pid, int(args.timeout * 1000), False)
    except Exception as e:
        sys.exit(
            f"error opening Helix LT (0e41:{args.pid:04x}): {e}\n"
            "Hint: quit HX Edit and Line 6 Updater (Cmd+Q) and make sure the Helix LT is powered on and connected."
        )
    try:
        run_trigger(link, args)
    except proto.ProtocolError as e:
        link.close()
        sys.exit("error: %s" % e)
    except KeyboardInterrupt:
        link.close()
        sys.exit("interrupted")
    link.close()

    if args.dry_run or args.probe_only:
        return
    if args.wait > 0 and not wait_for_loader(args.wait):
        sys.exit(1)


if __name__ == "__main__":
    main()
