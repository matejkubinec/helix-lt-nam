// metronome_lt.asm - Native SHARC DSP Metronome primitive for Helix LT 3.80.0
//
// Primitive 0x12e (registry record 0x200090) using stock H822 handlers
// [0x61343A, 0x0, 0x61349E, 0x613387]. Lives in 100% dead internal 48-bit PM
// at 0x08EA00..0x08EA5D (94 instructions, previously unused primitives
// 0x20f / 0x105 / 0x104), so it coexists cleanly with stock, NAM2_PERSONAL,
// NAM4_LAYERS, and CustomOS with zero global DM and zero SDRAM.
//
// Calling convention (H822 proc, 16-sample block @ 48 kHz = 3000 blocks/s):
//   I0 = instance DM block (dm_words = 64, zeroed on creation)
//   I1 = 16-sample float32 input buffer
//   I2 = 16-sample float32 output buffer
//
// Parameters (written by H822 param handler 0x613387 to DM(pid, I0)):
//   DM(5, I0) = Speed (float32 Hz, 0.25..15.0; driven by pmap op=42/85 TempoSync)
//   DM(6, I0) = Beats (int32, 0..8; 0/1 = uniform clicks, 2..8 = accent beat 1)
//   DM(7, I0) = Tone  (float32, 0.0..1.0; ~611..1833 Hz normal, x1.5 accent)
//   DM(8, I0) = Level (float32, 0.0..1.0; click gain)
//   DM(9, I0) = Dry Thru (int32 bool, 0 = click only, 1 = mix over guitar)
//
// Per-instance state (DM(16..22, I0)):
//   DM(16, I0) = phase    (float32, 0.0..1.0)
//   DM(17, I0) = beat_idx (int32, 0..beats-1)
//   DM(18, I0) = env      (float32, decaying click amplitude)
//   DM(19, I0) = osc_s    (float32, coupled-form sine state)
//   DM(20, I0) = osc_c    (float32, coupled-form cosine state)
//   DM(21, I0) = osc_k    (float32, oscillator angular step)
//   DM(22, I0) = started  (int32, 0 on first call -> fire beat 1 immediately)
//
// Register save area (DM(32..47, I0)): MODE1, R0..R8, I1, I2, L1, L2

.equ PEYEN,      0x200000
.equ BDCST9,     0x400000
.equ CBUFEN,     0x1000000

.equ P_SPEED,    5
.equ P_BEATS,    6
.equ P_TONE,     7
.equ P_LEVEL,    8
.equ P_DRY,      9

.equ S_PHASE,    24
.equ S_BEAT,     25
.equ S_ENV,      26
.equ S_OSCS,     27
.equ S_OSCC,     28
.equ S_OSCK,     29

.equ SV_BASE,    48

// IEEE-754 float32 constants
.equ F_ZERO,     0x00000000     // 0.0f
.equ F_ONE,      0x3f800000     // 1.0f
.equ F_INV3000,  0x39aec33e     // 1.0f / 3000.0f (16 samples / 48000 Hz)
.equ F_KBASE,    0x3da3d70a     // 0.08f (~611 Hz)
.equ F_KSCALE,   0x3e23d70a     // 0.16f (span to ~1833 Hz)
.equ F_ACC_K,    0x3fc00000     // 1.5f  (perfect 5th higher on beat 1)
.equ F_OFF_ENV,  0x3f3851ec     // 0.72f (off-beat relative amplitude)
.equ F_MAXGAIN,  0x3f19999a     // 0.60f (headroom-safe full click gain)
.equ F_DECAY,    0x3f7e978d     // 0.9945f (~26 ms -60 dB percussive click)

.section pm 0x08ea00

METRONOME_ENTRY:
    // ---- save MODE1 & touched registers in instance DM ----
    DM(SV_BASE + 0, I0) = R0;
    R0 = MODE1;
    DM(SV_BASE + 1, I0) = R0;
    BIT CLR MODE1 PEYEN | BDCST9 | CBUFEN;
    DM(SV_BASE + 2, I0) = R1;
    DM(SV_BASE + 3, I0) = R2;
    DM(SV_BASE + 4, I0) = R3;
    DM(SV_BASE + 5, I0) = R4;
    DM(SV_BASE + 6, I0) = R5;
    DM(SV_BASE + 7, I0) = R6;
    DM(SV_BASE + 8, I0) = R7;
    DM(SV_BASE + 9, I0) = R8;

    // ---- load resonator state ----
    F2 = DM(S_ENV, I0);
    F3 = DM(S_OSCS, I0);
    F4 = DM(S_OSCC, I0);
    F5 = DM(S_OSCK, I0);

    // ---- phase accumulation (1 block = 16/48000 s) ----
    R0 = F_ZERO;
    R5 = PASS R5;                   // osc_k == 0 on first call -> fire beat 1 now
    IF EQ JUMP m_trig;

    F0 = DM(S_PHASE, I0);
    F1 = DM(P_SPEED, I0);
    R6 = F_INV3000;
    F1 = F1 * F6;                   // dphase = speed_hz / 3000.0
    F0 = F0 + F1;
    R6 = F_ONE;
    COMP(F0, F6);
    IF LT JUMP m_notrig;
    F0 = F0 - F6;                   // wrap phase preserving fractional remainder

m_trig:
    // Compute normal oscillator step: osc_k = 0.08 + 0.16 * tone
    F5 = DM(P_TONE, I0);
    R6 = F_KSCALE;
    F5 = F5 * F6;
    R6 = F_KBASE;
    F5 = F5 + F6;

    // Reset coupled-form resonator at zero crossing (zero pop)
    R3 = F_ZERO;                    // osc_s = 0.0
    R4 = F_ONE;                     // osc_c = 1.0
    R2 = F_OFF_ENV;                 // default off-beat env = 0.72

    // Accent on beat 1 if Beats >= 2
    R8 = DM(P_BEATS, I0);
    R6 = 2;
    COMP(R8, R6);
    IF LT JUMP m_save_k;
    R7 = DM(S_BEAT, I0);
    COMP(R7, R8);
    IF GE R7 = R7 - R7;             // clamp if user lowered Beats
    R7 = PASS R7;
    IF NE JUMP m_next_b;
    R6 = F_ACC_K;
    F5 = F5 * F6;                   // beat 1: pitch x 1.5 (perfect 5th)
    R2 = F_ONE;                     // beat 1: full envelope = 1.0
m_next_b:
    R7 = R7 + 1;
    COMP(R7, R8);
    IF GE R7 = R7 - R7;
    DM(S_BEAT, I0) = R7;

m_save_k:
    DM(S_OSCK, I0) = F5;

m_notrig:
    DM(S_PHASE, I0) = F0;

    // ---- per-block gains: F6 = click_gain, F1 = dry_gain, F7 = decay ----
    F6 = DM(P_LEVEL, I0);
    R7 = F_MAXGAIN;
    F6 = F6 * F7;
    R1 = F_ZERO;
    R7 = F_ONE;
    R8 = DM(P_DRY, I0);
    R8 = PASS R8;
    IF NE R1 = PASS R7;
    R7 = F_DECAY;

    // ---- 16-sample coupled-form sine click + dry mix ----
    LCNTR = 16, DO m_loop UNTIL LCE;
      F0 = F5 * F4;                 // k * c
      F3 = F3 + F0;                 // s' = s + k*c
      F0 = F5 * F3;                 // k * s'
      F4 = F4 - F0;                 // c' = c - k*s'
      F0 = F3 * F2;                 // s' * env
      F0 = F0 * F6;                 // click
      F8 = DM(I1, 1);               // dry in
      F8 = F8 * F1;                 // dry * dry_gain
      F0 = F0 + F8;                 // click + dry
      DM(I2, 1) = F0;               // out
m_loop: F2 = F2 * F7;               // env *= decay

    // ---- save resonator state ----
    DM(S_ENV, I0) = F2;
    DM(S_OSCS, I0) = F3;
    DM(S_OSCC, I0) = F4;

    // ---- restore I1/I2, registers & MODE1 ----
    MODIFY(I1, -16);
    MODIFY(I2, -16);
    R8 = DM(SV_BASE + 9, I0);
    R7 = DM(SV_BASE + 8, I0);
    R6 = DM(SV_BASE + 7, I0);
    R5 = DM(SV_BASE + 6, I0);
    R4 = DM(SV_BASE + 5, I0);
    R3 = DM(SV_BASE + 4, I0);
    R2 = DM(SV_BASE + 3, I0);
    R1 = DM(SV_BASE + 2, I0);
    R0 = DM(SV_BASE + 1, I0);
    MODE1 = R0;
    R0 = DM(SV_BASE + 0, I0);
    RTS;
