/* Link script for Helix LT Branch C1 SRAM RAM-boot receiver.
 * Embedded directly into Entry 0 seg0's proven-free cave (0x100112B0..0x10020000)
 * by helix-lt/ramstub.py. Only .text/.rodata are stored in the binary (~4 KiB);
 * .bss lives above the code in SRAM0 and is zeroed by ramboot_lt_entry when
 * triggered via updater.c cmd 11. */
ENTRY(ramboot_lt_entry)
MEMORY {
  CAVE (rwx) : ORIGIN = 0x100112B0, LENGTH = 0x0000ED50  /* up to 0x10020000 */
}
_estack = 0x10020000;
SECTIONS {
  .text : {
    KEEP(*(.entry))
    *(.text*)
    *(.rodata*)
  } > CAVE
  . = ALIGN(4);
  .data : {
    *(.data*)
  } > CAVE
  ASSERT(SIZEOF(.data) == 0, "ramboot_lt_sram must have zero .data (init globals in code)")
  . = ALIGN(2048);
  .bss (NOLOAD) : {
    _sbss = .;
    *(.bss*)
    *(COMMON)
    . = ALIGN(4);
    _ebss = .;
  } > CAVE
  ASSERT(_ebss <= 0x1001E000, "ramboot_lt_sram .bss leaves less than 8 KiB stack")
  /DISCARD/ : { *(.ARM.exidx*) *(.ARM.attributes) *(.comment) }
}
