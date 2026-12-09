/* The Helix LT overlay hook (ramboot_hook.c with -DTARGET_HELIX_LT), linked
 * at the LT's proven-free SDRAM window (docs/research/HELIX_LT_RAMBOOT.md):
 * 0x29900000..0x29D80000 (above UI widgets ending at ~0x2982c000). */
ENTRY(read_hook)
SECTIONS {
  . = 0x29900000;
  .hdr  : { KEEP(*(.hdr)) }
  .text : { *(.text*) *(.rodata*) }
  .data : { *(.data*) }
  .bss  : { *(.bss*) *(COMMON) }
  /DISCARD/ : { *(.ARM.exidx*) *(.ARM.attributes) *(.comment) }
  . = ALIGN(16);
  _end = .;
}
