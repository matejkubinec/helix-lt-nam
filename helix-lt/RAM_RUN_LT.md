# Running Helix LT Custom Firmware from RAM

You can run any Helix LT v3.80.0 custom `.hxf` build (such as `canary.py`, `NAM2_PERSONAL`, `NAM4_LAYERS`, or future CustomOS tweaks) directly from the LT's SDRAM for one session without flashing eMMC for each build. Turning the Helix LT off and on immediately restores the installed firmware.

> **Status (hardware-verified on Helix LT 3.80.0):** Verified end-to-end on a physical Helix LT (`0e41:424a`) with both `Helix_LT_v3.80.0_CANARY.hxf` (`Distortion → Xeno LT TEST`) and full multi-entry `Helix_LT_v3.80.0_NAM2_PERSONAL.hxf` (Entry 0 + Entry 2 SHARC DSP + Entry 4 model DB + Entry 5 graph library + updated 512-byte sub-headers overlaid in SDRAM, `Amp → NAM → NAM A2 Lite`).

## Why Helix LT Needs a One-Time Minimal Stub

Unlike the HX Stomp (whose Page Right switch is wired directly to the NXP LPC4350 silicon USB DFU boot pin `1fc9:000c`), the Helix LT's front-panel buttons and footswitches are scanned by a separate UI microcontroller (`Entry 3`), and Line 6 Updater uses an in-app software updater (`updater.c`) rather than ROM DFU. Full static analysis is recorded in [HELIX_LT_RAMBOOT.md](../docs/research/HELIX_LT_RAMBOOT.md).

To enable unlimited zero-flash RAM runs without opening the metal enclosure, **Branch C1** installs a tiny, minimal one-time patch onto stock 3.80.0 (`Helix_LT_v3.80.0_RAMSTUB.hxf`):

- **What it changes (Entry 0 only):**
  1. Appends `tools/ramboot/ramboot-lt-sram.bin` (`2,600` bytes, zero eMMC/flash-write code) to `seg0`'s proven-free cave at `0x100112B0`.
  2. Patches 8 bytes at `0x2811A308` (unused `updater.c` state-1 command `11` error arm) to jump into `ramboot_lt_entry`.
- **What stays 100% untouched:**
  - Normal booting, audio, presets, HX Edit, and Line 6 Updater (`cmds 1..10, 13`).
  - **Entry 1** (the LT's stock fallback application copy) and **Entries 2..15** are byte-for-byte identical to stock.
  - **Footswitches 6 + 12** (`MODE` + `TAP`) recovery in Line 6 Updater Offline Mode.

Because the stock bootloader has already initialized CPU clocks (204 MHz) and external SDRAM before the stub triggers, the SRAM receiver does not touch clock or SDRAM timing registers at all.

## One-Time Setup

### 1. Back up and rehearse `6 + 12` recovery
1. Back up presets, setlists, IRs, and Global Settings in **HX Edit**, then quit HX Edit (`Cmd + Q`).
2. Hold **Footswitches 6 + 12** (`MODE` + `TAP`) while powering on, and verify you can reinstall stock `Helix_LT_v3.80.0_0x7d01f5efb.hxf` using **Line 6 Updater (Offline Mode)**.

### 2. Optional read-only USB protocol check (before flashing anything)
With your Helix LT booted normally on stock 3.80.0 (and HX Edit + Line 6 Updater quit):

```sh
.venv/bin/python tools/lt_ram_trigger.py --probe-only
```

This connects over USB (`0e41:424a`, interface 0, port `0xEF`, service 3), reads `ProtocolInfo` and `DevInfo`, and exits without changing any device state.

### 3. Build and install the one-time RAMSTUB image
```sh
.venv/bin/python helix-lt/ramstub.py Helix_LT_v3.80.0_0x7d01f5efb.hxf
```

This writes `helix-lt/build/Helix_LT_v3.80.0_RAMSTUB.hxf` (personal build—never share it). Flash it once with **Line 6 Updater (Offline Mode)**. After reboot, the LT behaves identically to stock 3.80.0.

## Running Any Custom Build from RAM

Quit HX Edit and Line 6 Updater, then run:

```sh
tools/lt_ramrun.sh helix-lt/build/Helix_LT_v3.80.0_CANARY.hxf Helix_LT_v3.80.0_0x7d01f5efb.hxf
```

`tools/lt_ramrun.sh` automatically passes `--keep-stub` (keeping the `cmd 11` trigger alive in SDRAM at `0x29DFE000`), caches the unpacked stock `.l6ia` in `/tmp` for fast reruns (~0.3 s planning), and auto-sizes the SDRAM write pool for large overlays — so you can run consecutive builds back-to-back without power-cycling.

### Custom Boot Splash Screen & Text (`lt_splash.py`)

Hardware-verified on Helix LT 3.80.0 (`800×350` row-major 16-bit RGB555 `HelixLT_Splash` in Entry 8/9 + customizable boot title/version text in Entry 0):

```sh
# Export the stock 800x350 splash PNG as a template:
.venv/bin/python helix-lt/lt_splash.py export Helix_LT_v3.80.0_0x7d01f5efb.hxf splash_stock.png

# Patch any PNG/JPEG/HEIC and/or boot text onto stock, CANARY, NAM2_PERSONAL, or NAM4_LAYERS:
.venv/bin/python helix-lt/lt_splash.py patch helix-lt/build/Helix_LT_v3.80.0_NAM2_PERSONAL.hxf \
  -o helix-lt/build/Helix_LT_NAM2_SPLASH.l6ia \
  --image path/to/your_image.png --fit fill \
  --title "NAM A2 Lite" --text "CustomOS  v3.80.0 RAM"

# Boot immediately from RAM (no flashing!):
tools/lt_ramrun.sh helix-lt/build/Helix_LT_NAM2_SPLASH.l6ia Helix_LT_v3.80.0_0x7d01f5efb.hxf
```

Outputting `.l6ia` skips zlib recompression (~0.5 s vs ~20 s) and is accepted directly by `tools/lt_ramrun.sh`. Use `.hxf` if you want a file for Line 6 Updater.

Or run the steps individually:

```sh
.venv/bin/python tools/lt_ram_trigger.py
.venv/bin/python tools/hxf_ram.py info
.venv/bin/python tools/hxf_ram.py run <custom.hxf> --stock Helix_LT_v3.80.0_0x7d01f5efb.hxf
```

### Recommended staging order for your first tests
1. **100% stock `.hxf` from RAM** (`tools/lt_ramrun.sh Helix_LT_v3.80.0_0x7d01f5efb.hxf`) — 0 overlay sectors; proves clean SDRAM boot handoff.
2. **`canary.py` build from RAM** — proves Entry 0 patching (`Distortion → Xeno LT TEST`).
3. **NAM build from RAM** (`NAM2_PERSONAL` or `NAM4_LAYERS`) — proves Entry 2 SHARC DSP + Entries 4/5 overlay + sub-header reads from SDRAM.
4. **Power-cycle** — turn off and on to verify the LT returns cleanly to the installed firmware with nothing written to flash.

## Notes & Safety

- **Zero flash writes by default (`--writes ram`):** Every eMMC write made during a RAM run (preset edits, global settings, imported IRs) is captured in a 2 MiB SDRAM write pool and discarded at power-off. Import User IR captures in **HX Edit** while booted normally first, then quit HX Edit before running `tools/lt_ramrun.sh`.
- **HX Edit:** Works normally when booted on `RAMSTUB`, and can be reopened after `tools/lt_ramrun.sh` boots the RAM image (keep in mind RAM-session changes do not persist across power-off, and official HX Edit does not know NAM preset ID `380`).
- **Expected eMMC check note:** `ramboot-lt-sram.bin` intentionally defers eMMC initialization to the booted firmware (clearing `0x10080000..0x1008025c` before jump so `sdmmcDev_init` performs a clean cold-init), so `hxf_ram.py run` logs `[!] the loader could not start the eMMC (status 0xffffffff): not checked` and proceeds.
- **Recovery:** If a test image hangs or crashes during a RAM run, simply power-cycle the Helix LT. To return to 100% stock flash at any time, hold **Footswitches 6 + 12** at power-on and install stock `Helix_LT_v3.80.0_0x7d01f5efb.hxf` via Line 6 Updater Offline Mode.

## Rebuilding the ARM Binaries

Prebuilt `tools/ramboot/ramboot-hook-lt.bin` (`692` B) and `tools/ramboot/ramboot-lt-sram.bin` (`2,600` B) are checked into the repo so no ARM toolchain is needed for normal use. To rebuild from source, install `arm-none-eabi-gcc` and run:

```sh
make -C src/ramboot
```

Run the offline + Unicorn Cortex-M4 emulation test suite with:

```sh
.venv/bin/python -m pytest -v tests/test_lt_ramrun.py tests/test_ramrun.py
```
