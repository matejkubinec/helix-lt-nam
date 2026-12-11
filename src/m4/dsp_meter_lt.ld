/* dsp_meter_lt.ld - 100% position-independent flat binary for Helix LT DSP meter. */
SECTIONS {
  . = 0x0;
  .text : { *(.text.entry) *(.text*) *(.rodata*) }
  /DISCARD/ : { *(.ARM.*) *(.comment) *(.note*) }
}
