# Helix LT (v3.80.0) RAM-Boot Research Notes

Input: stock `Helix_LT_v3.80.0_0x7d01f5efb.hxf` (MD5 `7505704bd858864e38147e776b3cb7b2`, L6IA payload MD5 `f449ef308e61ee82ef48cf63d4052d7b`).
All claims below are **[verified offline]** via disassembly (`llvm-objdump --triple=thumbv7em-none-eabi`) and re-checked by [lt_analyze_ramboot.py](../../helix-lt/lt_analyze_ramboot.py) unless marked otherwise.

## 1. Container & Main Application (`Entry 0`)

- **`.hxf` HEAD product word (`@0x0A`)**: `0x0004` (HX Stomp is `0x0006`, HX Stomp XL is `0x000B`).
- **L6IA entries**: `16` (Entry 0 = main app, Entry 1 = identical stock fallback copy of Entry 0, Entry 2 = SHARC DSP LDR, Entry 3 = UI MCU `"4321"` image, Entry 4 = model descriptors, Entry 5 = graph library, Entries 6..15 = secondary data/graphics/audio assets).
- **Entry 0 header** (`0x230B0C5E`, kind 2):
  - Internal CRC32: `0x1F2F56E5`
  - Entry point: `0x100000E5`
  - Boot parameter block (`e0[0x18]`): `0x1008025C`
  - 4 segments:
    - `seg0`: `0x10000000 .. 0x100112A8` (`0x112A8` B, SRAM0 — drivers including `sdmmc.c`/`sdmmcDev.c`/`ipc.c`; cave `0x100112A8..0x10020000`)
    - `seg1`: `0x10088A10 .. 0x1008BA18` (`0x3008` B, SRAM1 — RTOS core)
    - `seg2`: `0x28000000 .. 0x2815D630` (`0x15D630` B, SDRAM — main app, UI, `updater.c`)
    - `seg3`: `0x20000000 .. 0x200066C4` (`0x66C4` B, AHB SRAM — **Cortex-M0** USB audio/bulk/MIDI/ecom firmware)

### Boot Parameter Block & Multi-Core Startup

- `seg1` (`0x10088A3C..0x10088A66`) passes `r1 = 0x1008025C` to `main()` (`0x2811BD69`).
- `main()` (`0x2811BD6C..0x2811BD9E`) reads `r5 = *(uint8_t *)(*(uint32_t *)(param + 4))`. Value `2` jumps to `Boot Failure, Entered Update Mode!`; value `0` boots normally. This matches `src/ramboot/ramboot.c`'s `ramboot_stub` parameter-block initialization word for word (`param[1] = param + 16; *(param + 16) = 0`).
- **Critical multi-core difference from HX Stomp**: `USB0` (`0x40006000`) is driven by the **Cortex-M0 core** (`seg3` at `0x20000000`), released from reset by the M4 in `ipc.c` (`0x100026E2..0x100026F0`, clearing bit 24 `M0APP_RST` of `RGU_RESET_CTRL1` at `0x40053104`). Any M4-side RAM-boot receiver taking over `USB0` must first hold M0 in reset (`RGU_RESET_CTRL1 |= 1u << 24`), and leave M0 in reset until the booted Entry 0 starts it cleanly.

## 2. eMMC Block I/O & Partition Table

- **Hardware wiring (`0x100052DE..0x1000537C`)**: identical to HX Stomp (`src/ramboot/emmc.h`): `SDMMC` at `0x40004000`, `SCU_SFS(0xC, 0) = 0x77`, `DAT0..7/CMD` (`PC_4..7, 10..14`) = `0xF7`, `SD_RST`/`SD_POW` (`PC_2, PC_9`) = `0x17`, `SD_FIFOTH = 0x100F0010`.
- **Warm-boot eMMC cold-init requirement `[verified on unit]`**: `sdmmcDev_init` (`0x10005380`) checks `*(uint32_t *)0x10080258 == 0x030a32c0` (`card->magic`, outside `seg0`'s `.bss` zero loop `0x10080280..0x10086a08`). Therefore `ramboot_lt_sram.c` does not re-poke eMMC itself and explicitly zeroes `0x10080000..0x1008025c` right before jumping to `ramboot_stub`, forcing the booted app to perform a clean full `SDMMC` + `RST_N` cold initialization (`0x100052dc` + `0x10004ac8`).
- **Block I/O hooks (`sdmmcDev.c`, in `seg0`)**:
  - `read_blocks(buf, sector, count)` = **`0x1000504C`** (4-byte aligned; uses `W_CMD17`/`CMD18`, literal at `0x10005188` → `card = 0x10080000`)
  - `write_blocks(buf, sector, count)` = **`0x10005194`** (4-byte aligned; uses `W_CMD24`/`CMD25`, literal at `0x100052D0` → `card = 0x10080000`)
  - Every `sdmmc.c` block read/write calls only these two functions (the only other caller of `0x1000453C` SDMMC DMA setup is card init at `0x10004F3A`).
  - **Prologue (first 8 bytes at both `0x1000504C` and `0x10005194`)**:
    ```asm
    e92d 4ff0   push.w {r4, r5, r6, r7, r8, r9, r10, r11, lr}   ; 4 B
    4c4d        ldr    r4, [pc, #0x134]  ; = 0x10080000 (card)  ; 2 B
    b087        sub    sp, #0x1c                                ; 2 B
    ```
    Total = **8 bytes** — an exact fit for `ldr.w pc, [pc, #0]; .word target`, resuming at `fn + 8 | 1` (`0x10005055` / `0x1000519D`). Note this differs slightly from HX Stomp (which loads `r5` and executes `ldr.w r3, [r5, #0x248]` in 10 bytes), so `ramboot_hook.c` needs a `TARGET_HELIX_LT` trampoline replaying `{push.w {r4-r11,lr}; ldr r4, =card; sub sp, #0x1c; bx cont}`.

- **16-entry eMMC partition table (`0x2811CCE4`)** — non-monotonic! Each entry stores `(part_start, payload_sector = part_start + 1, sector_count)`:

| Entry | Role | `part_start` | `payload` | `sectors` | Max Size |
|---:|---|---:|---:|---:|---:|
| 0 | Main app | `0x000000` | `0x000001` | `0x004001` | 8.0 MiB |
| 1 | Fallback main app copy | `0x004003` | `0x004004` | `0x004001` | 8.0 MiB |
| 2 | SHARC DSP LDR | `0x008006` | `0x008007` | `0x000400` | 512 KiB |
| 3 | UI MCU `"4321"` image | `0x008809` | `0x00880A` | `0x000080` | 64 KiB |
| 4 | Model descriptors | `0x00890C` | `0x00890D` | `0x000800` | 1.0 MiB |
| 5 | Graph library | `0x00910F` | `0x009110` | `0x007BF8` | 15.5 MiB |
| 6 | Secondary descriptors | `0x01CFBC` | `0x01CFBD` | `0x000020` | 16 KiB |
| 7 | Secondary blobs | `0x01CFFD` | `0x01CFFE` | `0x000040` | 32 KiB |
| 8 | Image index | `0x0130E8` | `0x0130E9` | `0x000080` | 64 KiB |
| 9 | Image pixels | `0x01327B` | `0x01327C` | `0x006000` | 12.0 MiB |
| 10 | Tail data 10 | `0x11F5C8` | `0x11F5C9` | `0x001202` | 2.25 MiB |
| 11 | Tail data 11 | `0x12090C` | `0x12090D` | `0x080400` | 256.5 MiB |
| 12 | Tail data 12 | `0x12086C` | `0x12086D` | `0x0000A0` | 80 KiB |
| 13 | Tail data 13 | `0x1207CB` | `0x1207CC` | `0x0000A0` | 80 KiB |
| 14 | Tail data 14 | `0x1A134D` | `0x1A134E` | `0x080400` | 256.5 MiB |
| 15 | Tail data 15 | `0x2A3C06` | `0x2A3C07` | `0x113A00` | 551.25 MiB |

- **Boot sub-header verification (`0x2811B8C8` → `0x2811A0F8` → `0x28119CD8`)**: reads 16 bytes directly (little-endian, no swap) from `part_start` for every entry `0..15`, checking magic `0x56112603`, version == Entry 0's version (`0x03800000`), and `0 < payload_len <= sectors * 512`. Therefore, when an entry's payload changes in a RAM run, `hxf_ram.py` should also include the updated little-endian 512-byte sub-header (`l6ia.swap32(entry["sub"])`) at `part_start` in the overlay so both length and CRC metadata stay consistent.

## 3. SDRAM Memory Map (32 MiB: `0x28000000..0x2A000000`)

Audited via every PC-relative `ldr` literal across all four segments:

- `0x28000000 .. 0x2815D630` — `seg2` (code, rodata, initialized data)
- `0x2815D630 .. 0x285ABF98` — `.bss` zeroed at startup (`0x10000114..0x10000118`)
- `0x285ACCD8 .. 0x28723CD8` — two `800×480×2` (`0xBB800`) RGB565 LCD framebuffers
- `0x28723CD8 .. 0x287246D8` — graphics stream buffers
- `0x287246D8 .. 0x297246D8` — 16 MiB (`0x1000000`) graphics resource cache
- `0x297246D8 .. 0x2982C000` — font glyph tables, UI views, boot/updater widgets (highest referenced literal: `0x2982B8B0`)
- **`0x29900000 .. 0x29E80000`** — **5.5 MiB completely unreferenced by the app** (safe headroom above `0x2982C000` and 1.5 MiB below `0x2A000000` for any bootloader framebuffer):
  - Proposed LT `RB_HOOK_BASE`  = `0x29900000` (hook + overlay + write pool: `4.5 MiB` up to `0x29D80000`)
  - Proposed LT `RB_STAGE_BASE` = `0x29D80000` (staged `seg0` + `seg1` + `seg3` = `~108 KiB`, fits easily in `508 KiB` up to `0x29DFF000`)
  - Proposed LT `RB_DESC`       = `0x29DFF000` (4 KiB boot descriptor)
  - Proposed LT `RB_FREE_END`   = `0x29E00000`
  - Proposed LT `RB_STUB_ADDR`  = `0x10090000` (above `seg1` end `0x1008BA18` in SRAM1 `0x10080000..0x10092000`)

## 4. Entry Path Assessment (Paths A, B, C1)

- **Path B (`updater.c` RAM/exec command) — RULED OUT [verified offline]**:
  - `updater.c` (`0x2811A1D8`) handles commands `1..4` in normal mode (`QueryUpdateProtocolInfo`, `EnterUpdateMode`, `QueryDeviceInfo`, `QueryImageInfo`) and `1..13` in update mode (standard eMMC partition streaming + Fletcher verification + reboot). Commands `11` and `12` both jump to `0x2811A308` (`ERROR_NOT_SUPPORTED`). No RAM-write, execute, or ROM-DFU command exists in `updater.c`, `debugHD2.c`, or `messagePortMultiplexer.c`.
- **Path A (Hardware USB ROM DFU `1fc9:000c`) — RULED OUT ON FRONT PANEL `[verified on unit]`**:
  - Probed read-only via `helix-lt/lt_usb_probe.py` across power-on button combinations (`6 + 12`, `Action`, etc.): Helix LT enumerates as `0e41:424a` (`LINE 6 HELIX`), never `1fc9:000c` (front-panel buttons/footswitches are scanned by the Entry 3 UI MCU, not LPC4350 boot-strap pins).
- **Path C1 (One-Time Minimal Stub via `updater.c` cmd 11) — IMPLEMENTED & VERIFIED ON UNIT `[verified on unit]`**:
  - Because `messagePortMultiplexer.c` (`0x280E991C..0x280E993C`) already speaks the exact port-`0xEF` service-`3` stream protocol implemented in `tools/lt_ram_trigger.py`, and `updater.c` command `11` (`0x2811A308`) is an unused switch arm, `helix-lt/ramstub.py` embeds `tools/ramboot/ramboot-lt-sram.bin` (`2,600` B) at `0x100112B0` and hooks cmd `11` (`0x2811A308`) to:
    1. Disable IRQs, switch `CONTROL=0` / `MSP=0x10020000`, disable GPDMA, hold Cortex-M0 in reset (`RGU_RESET_CTRL1 |= 1 << 24`), and re-enumerate `USB0` (`0x40006000`) as `1209:0001` (`RAMB` v1) **without touching clocks or SDRAM** (reusing the stock bootloader's live 204/102 MHz setup).
    2. Receive segments + `ramboot-hook-lt.bin` + overlay into SDRAM (`0x29900000..0x29E00000`), verify CRC32, reset `USB0`, zero `0x10080000..0x1008025c`, copy `ramboot_stub` to `0x10090000`, stage SRAM segments (`seg0`/`seg1`/`seg3`), and jump to `0x100000E5`.
    3. Leave Entry 1 (stock fallback app copy) and `6 + 12` recovery completely untouched.
  - Hardware-verified on physical Helix LT 3.80.0: `tools/lt_ram_trigger.py` switched to `1209:0001` in ~3 s (`core 205 MHz, EMC 102 MHz, SDRAM ok`), `tools/lt_ramrun.sh` booted `Helix_LT_v3.80.0_CANARY.hxf` (`Distortion → Xeno LT TEST`) and full multi-entry `Helix_LT_v3.80.0_NAM2_PERSONAL.hxf` (Entries 0, 2, 4, 5 + sub-headers overlaid in SDRAM, `Amp → NAM → NAM A2 Lite` running live).
