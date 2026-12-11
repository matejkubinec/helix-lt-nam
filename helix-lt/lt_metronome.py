#!/usr/bin/env python3
"""Add a native SHARC DSP Metronome block to any Helix LT v3.80.0 firmware.

Works cleanly on stock Helix LT 3.80.0 as well as NAM2_PERSONAL, NAM2_SPLASH,
and NAM2_CUSTOMOS (NAM + Custom Splash + Live DSP % Meter):

  Entry 2 (SHARC LDR):
    - Assembles src/sharc/metronome_lt.asm (92 48-bit NW instructions) into
      100% dead internal PM at 0x08EA00..0x08EA5B (unused stock primitives
      0x20f / 0x105 / 0x104), so it never competes with NAM's Block 3 / Block 0
      regions and needs zero global DM and zero SDRAM.
    - Points unused registered primitive 0x12e (registry record 0x200090) at
      0x08EA00 using stock H822 handlers [0x61343A, 0x0, 0x61349E, 0x613387]
      (dm=0x91, pm=0x0d).
    - If Blob 0 has not yet been expanded (stock image), raises Blob 0 cap to
      0x92946 and moves Heap 6 to free DDR2 0x30DAC0.

  Entry 5 (SHARC Graph Library):
    - Clones 3-member mono effect composite 0x6000e1 (HD2_VolPanGainMono) at
      the end of Blob 0 (leaving NAM's appended DDR2 tables at their exact
      offsets) and swaps member 1 to primitive 0x12e (dm=0x91, pm=0x0d, sdram=0).
    - Appends a model blob with Line 6's native TempoSync pmap subgraph
      (op=42 + op=85) so Tap Tempo / Preset BPM + note divisions (1/4, 1/8,
      dotted, triplet, ...) automatically feed Hz to DM(5, I0).

  Entry 4 (Model Database):
    - Appends HD2_UtilMetronomeMono ("Metronome") in browser group 0 (Mono FX)
      with 5 visible knobs on one page (Speed [Tap-synced 1/4 default, press
      for Hz], Beats [Off, 2..8 accent on beat 1], Tone, Level, Dry Thru).

  Entry 0 (M4 Main App):
    - Appends Metronome to Table 1 (dsp_cost=100 = 1.0%, actual ~0.17%),
      Table 2 (counts=(5, 7, 7)), and Volume/Pan -> Mono browser list.
    - On NAM builds where Table 1 & Table 2 are already relocated in seg0,
      reuses seg2's dead stock Table 2 hole (0x280e0828, 36,212 B) for Table 1
      and places Table 2 + the new Volume/Pan->Mono list inside Table 1+2's
      existing seg0 span -- zero seg0 growth, leaving arm_guards, ir_title,
      and dsp-meter-lt.bin at their exact addresses.
    - On stock builds, appends Table 1, Table 2, and Volume/Pan->Mono into
      seg0's free cave (< 0x10020000).
    - Entry 1 (fallback app copy) is left untouched.

Usage:
    .venv/bin/python helix-lt/lt_metronome.py <in.hxf|in.l6ia> <out.l6ia|out.hxf>
"""

import argparse
import os
import struct
import sys
import zlib

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, os.path.join(REPO, "tools", "sharc"))

import hxf  # noqa: E402
import l6ia  # noqa: E402
import patch_amp as pa  # noqa: E402
import sasm  # noqa: E402

# ---- Helix LT v3.80.0 constants ----
E_MAIN, E_COPY, E_SHARC, E_DB, E_GL = 0, 1, 2, 4, 5
N_STOCK_MODELS = 863
E2_MAX = 0x400 * 512           # 512 KiB SHARC LDR partition
E4_MAX = 0x100000              # 1 MiB model DB partition (conservative)
E5_MAX = 0x1000000             # 16 MiB graph lib partition

# SHARC primitive hook (0x12e @ 0x200090, unused on Helix LT 3.80.0)
METRO_PRIM_ID = 0x12E
METRO_PRIM_REC = 0x200090
STOCK_PRIM_REC = [0x12E, 0x60C266, 0x0, 0x60C2B1, 0x60C207, 0x8CF36, 0x9, 0x4]
H822 = [0x61343A, 0x0, 0x61349E, 0x613387]
METRO_DM_WORDS = 0x91          # 145 words (matches stock H822 init expectation)
METRO_PM_WORDS = 0x0D          # 13 words
METRO_PM_BASE = 0x08EA00       # dead primitives 0x20f/0x105/0x104 (0x8e9ff..0x8ea5e)
METRO_PM_MAX = 94              # 0x8ea00..0x8ea5d (even addr, even count)

# Blob 0 expansion constants (identical to floor/stage_model.py)
BLOB0_BASE = 0x21CD06
BLOB0_STOCK = 0x7A612
HEAP6_OLD = (0x297318, 0x2AF64B)
HEAP6_NEW = (0x30DAC0, 0x30DAC0 + (HEAP6_OLD[1] - HEAP6_OLD[0]))
HEAP7 = 0x2AF64C
BLOB0_CAP = HEAP7 - BLOB0_BASE

# Host composite in Entry 5 (HD2_VolPanGainMono: 3-member mono effect)
HOST_MODEL = "HD2_VolPanGainMono"
HOST_COMP_ID = 0x6000E1

# Model identity & Entry 0 addresses (Helix LT v3.80.0)
METRO_NAME = "HD2_UtilMetronomeMono"
METRO_DISPLAY = "Metronome"
METRO_SHORT = "Metronome"
METRO_DSP_COST = 100           # 1.0% on meter (actual SHARC sim load ~0.17%)
METRO_BLIST_IDX = 16 * 4 + 0   # Category 16 (Volume/Pan), Subcategory 0 (Mono)

TAB1_BASE_PTRS = (0x2813B708, 0x2813B754, 0x2813B76C, 0x2813B860, 0x2813B918)
TAB1_END_PTR = 0x2813B750
TAB1_CNT_INSN = 0x2813B758
TAB1_CNT_M1_INSNS = (0x2813B740, 0x2813B7CA, 0x2813B872)
TAB2_BASE_PTR = 0x280E0824
TAB2_CNT_INSN = 0x280E0784
STOCK_TAB2_VA = 0x280E0828
STOCK_TAB2_BYTES = 823 * 44    # 36,212 B dead on relocated-table builds
BLIST_PTR_TAB = 0x2813ABB8
BLIST_CNT_TAB = 0x2813ACE8
SEG0_LIMIT = 0x10020000

ASM_PATH = os.path.join(REPO, "src", "sharc", "metronome_lt.asm")


def f2u(x: float) -> int:
    return struct.unpack("<I", struct.pack("<f", float(x)))[0]


def _align(v: int, a: int) -> int:
    return (v + a - 1) & ~(a - 1)


# ---- Entry 2 (SHARC LDR) helpers ----
_LDR_NW = {
    5: lambda c: ((c + 1) & ~1) * 3 // 2,
    4: lambda c: c,
    3: lambda c: (c + 1) // 2,
    6: lambda c: c * 2,
    0: lambda c: 384,
    10: lambda c: c,
    9: lambda c: c,
}


def _find_registry_record(w2, rec_addr):
    i = 384
    rec = None
    while i + 3 <= len(w2):
        tag, cnt, addr = w2[i:i + 3]
        if tag == 0:
            break
        if tag == 4 and addr <= rec_addr < addr + cnt:
            k = i + 3 + rec_addr - addr
            rec = list(w2[k:k + 8])
        i += 3 + _LDR_NW.get(tag, lambda c: 0)(cnt)
    return rec


def _halfwords(raw: bytes):
    w = struct.unpack("<%dI" % (len(raw) // 4), raw)
    H = []
    for x in w:
        H.append(x >> 16)
        H.append(x & 0xFFFF)
    return H


def _from_halfwords(H) -> bytes:
    w = [(H[k] << 16) | H[k + 1] for k in range(0, len(H), 2)]
    return struct.pack("<%dI" % len(w), *w)


def _replace_once(H, old, new, what):
    n = len(old)
    hits = [i for i in range(len(H) - n + 1) if H[i:i + n] == old]
    assert len(hits) == 1, f"{what}: expected 1 match for {[hex(x) for x in old]}, found {len(hits)}"
    i = hits[0]
    H[i:i + n] = new
    return i


def _ensure_blob0_expanded(e2_raw: bytes):
    """Expand SHARC Blob 0 buffer and relocate Heap 6 if still stock."""
    H = _halfwords(e2_raw)
    stock_pat = [0x0F00, BLOB0_STOCK >> 16, BLOB0_STOCK & 0xFFFF]
    expanded_pat = [0x0F00, BLOB0_CAP >> 16, BLOB0_CAP & 0xFFFF]
    if any(H[i:i + 3] == expanded_pat for i in range(len(H) - 2)):
        return e2_raw, False
    for old, new, what in (
        (stock_pat, expanded_pat, "Blob 0 buffer size"),
        ([0x0F23, HEAP6_OLD[0] >> 16, HEAP6_OLD[0] & 0xFFFF],
         [0x0F23, HEAP6_NEW[0] >> 16, HEAP6_NEW[0] & 0xFFFF], "Heap 6 start"),
        ([0x0F13, HEAP6_OLD[1] >> 16, HEAP6_OLD[1] & 0xFFFF],
         [0x0F13, HEAP6_NEW[1] >> 16, HEAP6_NEW[1] & 0xFFFF], "Heap 6 end"),
        ([0x0F04, HEAP6_OLD[0] >> 16, HEAP6_OLD[0] & 0xFFFF],
         [0x0F04, HEAP6_NEW[0] >> 16, HEAP6_NEW[0] & 0xFFFF], "Heap 6 clear start"),
    ):
        _replace_once(H, old, new, what)
    return _from_halfwords(H), True


def patch_entry2(e2_raw: bytes, asm_path: str = ASM_PATH):
    """Inject SHARC metronome code and primitive 0x12e hook into Entry 2."""
    e2_raw, expanded = _ensure_blob0_expanded(e2_raw)
    w2 = list(struct.unpack("<%dI" % (len(e2_raw) // 4), e2_raw))

    cur_rec = _find_registry_record(w2, METRO_PRIM_REC)
    if cur_rec != STOCK_PRIM_REC:
        raise ValueError(
            f"Primitive 0x12e at 0x{METRO_PRIM_REC:x} is not stock "
            f"(got {[hex(x) for x in cur_rec] if cur_rec else None}); already patched?"
        )

    secs, syms = sasm.assemble(open(asm_path).read(), os.path.basename(asm_path))
    assert len(secs) == 1 and secs[0].kind == "pm", "expected one PM section"
    pm_sec = secs[0]
    assert pm_sec.addr == METRO_PM_BASE, f"unexpected PM base {pm_sec.addr:#x}"
    assert len(pm_sec.words) <= METRO_PM_MAX, (
        f"metronome kernel {len(pm_sec.words)} instrs > {METRO_PM_MAX} dead PM slot"
    )
    entry = syms["METRONOME_ENTRY"]

    ldr = []
    ldr += pa.pack_init_l48(pm_sec.addr, pm_sec.words)
    rec = [METRO_PRIM_ID, H822[0], H822[1], H822[2], H822[3], entry, METRO_DM_WORDS, METRO_PM_WORDS]
    ldr += pa.pack_init_l32(METRO_PRIM_REC, rec)

    # Splice right before FINAL_INIT (tag == 0)
    fin = None
    i = 384
    while i + 3 <= len(w2):
        tag, cnt, _ = w2[i:i + 3]
        if tag == 0:
            fin = i
            break
        i += 3 + _LDR_NW.get(tag, lambda c: 0)(cnt)
    assert fin is not None, "FINAL_INIT not found in Entry 2"

    w2 = w2[:fin] + ldr + w2[fin:]
    new_e2 = struct.pack("<%dI" % len(w2), *w2)
    assert len(new_e2) <= E2_MAX, f"Entry 2 {len(new_e2):#x} > partition {E2_MAX:#x}"
    return new_e2, {
        "entry": entry,
        "n_insns": len(pm_sec.words),
        "expanded_blob0": expanded,
        "e2_len": len(new_e2),
        "e2_spare": E2_MAX - len(new_e2),
    }


# ---- Entry 4 parameter definitions ----
def build_metro_params(e4: bytes, info: dict):
    """Build the 7 Metronome Entry 4 parameters (5 visible knobs + TempoSync1/SyncSelect1)."""
    S = info["strings"]
    trem = pa.find_model(info, "HD2_TremoloTremoloMono")
    pre = pa.find_model(info, "HD2_PreampVintagePre")

    def read_meta(model, pname):
        p = next(x for x in model["params"] if x["name"] == pname)
        pm_cnt, pm_off = struct.unpack_from("<2I", e4, p["off"])
        out = []
        for k in range(pm_cnt):
            ks, kt, kv = struct.unpack_from("<3I", e4, pm_off + 12 * k)
            out.append((S[ks], kt, S[kv] if kt == 7 else kv))
        return out

    sync_meta = read_meta(trem, "SyncSelect1")

    return [
        # Node 0: Speed (slot 1, Hz, TempoSync-paired with slots 9 & 10)
        {
            "slot": 1, "pid": 5, "name": "Speed", "state": "SpeedState",
            "type": 3, "op": 10,
            "min_word": f2u(0.25), "max_word": f2u(15.0), "default_word": f2u(2.0),
            "meta": [("displayType", 7, "hz"), ("sync", 7, "1")],
        },
        # Node 1: Beats (slot 2, int 1..8; 1 = Off/uniform, 2..8 = accent beat 1)
        {
            "slot": 2, "pid": 6, "name": "WaveShape", "state": "WaveShapeState",
            "type": 2, "op": 11,
            "min_word": 1, "max_word": 8, "default_word": 4,
            "meta": [
                ("displayType", 7, "list"),
                ("1", 7, "Off"), ("2", 7, "2"), ("3", 7, "3"), ("4", 7, "4"),
                ("5", 7, "5"), ("6", 7, "6"), ("7", 7, "7"), ("8", 7, "8"),
                ("displayName", 7, "Beats"), ("displayNameShort", 7, "Beats"),
            ],
        },
        # Node 2: Tone (slot 3, float 0..1)
        {
            "slot": 3, "pid": 7, "name": "Tone", "state": "ToneState",
            "type": 3, "op": 10,
            "min_word": f2u(0.0), "max_word": f2u(1.0), "default_word": f2u(0.5),
            "meta": [("displayType", 7, "knob"), ("displayName", 7, "Tone"), ("displayNameShort", 7, "Tone")],
        },
        # Node 3: Level (slot 4, float 0..1)
        {
            "slot": 4, "pid": 8, "name": "Level", "state": "LevelState",
            "type": 3, "op": 10,
            "min_word": f2u(0.0), "max_word": f2u(1.0), "default_word": f2u(0.5),
            "meta": [("displayType", 7, "knob"), ("displayName", 7, "Level"), ("displayNameShort", 7, "Level")],
        },
        # Node 4: Dry Thru (slot 5, bool 0/1, default 1 = On)
        {
            "slot": 5, "pid": 9, "name": "Polarity", "state": "PolarityState",
            "type": 1, "op": 13,
            "min_word": 0, "max_word": 0, "default_word": 1,
            "meta": [
                ("displayName", 7, "Dry Thru"), ("displayNameShort", 7, "DryThru"),
                ("true", 7, "On"), ("false", 7, "Off"),
            ],
        },
        # Node 5: SyncSelect1 (slot 9, int 1..19, default 6 = 1/4 note)
        {
            "slot": 9, "pid": None, "name": "SyncSelect1", "state": "SyncSelect1State",
            "type": 2, "op": 11,
            "min_word": 1, "max_word": 19, "default_word": 6,
            "meta": sync_meta,
        },
        # Node 6: TempoSync1 (slot 10, bool, default 1 = Tap Tempo sync ON!)
        {
            "slot": 10, "pid": None, "name": "TempoSync1", "state": "TempoSync1State",
            "type": 1, "op": 13,
            "min_word": 0, "max_word": 0, "default_word": 1,
            "meta": read_meta(trem, "TempoSync1"),
        },
    ]


# ---- Entry 5 (SHARC Graph Library) helpers ----
def metronome_host_blob(comp_id: int, params: list) -> list:
    """Build Entry 5 model blob with native Line 6 TempoSync (op=42 + op=85) pmap.

    Input nodes 0..6: Speed(1), Beats(2), Tone(3), Level(4), DryThru(5),
                      SyncSelect1(9), TempoSync1(10)
    Helper nodes:
      7: op=42 (state=4, data=[0, 0]): in0=TempoSync1(6), in2=SyncSelect1(5)
      8: op=85 (state=9, data=[0.25f, 15.0f]): in0=Speed(0), in1=node7 -> Hz
    Writer nodes 9..13 (op=1, state=3, data=[0x0e, pid, 1]):
      9  <- node 8 (Tempo-synced Speed Hz) -> pid 5
      10 <- node 1 (Beats)                 -> pid 6
      11 <- node 2 (Tone)                  -> pid 7
      12 <- node 3 (Level)                 -> pid 8
      13 <- node 4 (DryThru)               -> pid 9
    """
    n_in = 7
    n_wr = 5
    nA = n_in + 2 + n_wr          # 14 nodes
    a_off = 0x18                  # 24
    data_off = a_off + 10 * nA    # 164

    # Node data payloads: op42 (2w), op85 (2w), 5 writers (3w each = 15w) => 19w
    d_op42 = data_off
    d_op85 = d_op42 + 2
    d_wr0 = d_op85 + 2
    data_words = [0, 0, f2u(0.25), f2u(15.0)]
    writer_pids = [5, 6, 7, 8, 9]
    for pid in writer_pids:
        data_words += [0x0E, pid, 1]

    edges = [
        (6, 7, 0, 0),   # TempoSync1 -> op42.in0
        (5, 7, 0, 2),   # SyncSelect1 -> op42.in2
        (0, 8, 0, 0),   # Speed -> op85.in0
        (7, 8, 0, 1),   # op42 -> op85.in1
        (8, 9, 0, 0),   # op85 -> pid 5 (Speed Hz)
        (1, 10, 0, 0),  # Beats -> pid 6
        (2, 11, 0, 0),  # Tone -> pid 7
        (3, 12, 0, 0),  # Level -> pid 8
        (4, 13, 0, 0),  # DryThru -> pid 9
    ]
    nC = len(edges)
    nD = n_in
    nE = n_in

    c_off = data_off + len(data_words)
    d_off = c_off + 4 * nC
    e_off = d_off + 4 * nD
    end = e_off + 4 * nE

    # Nodes A (10 words each)
    nodes_A = []
    for k, p in enumerate(params):
        nodes_A.append([data_off, 0, k, p["op"], 1, 2, 0, 0, 1, 0])
    nodes_A.append([d_op42, 0, 7, 42, 1, 4, 2, 2, 0, 0])
    nodes_A.append([d_op85, 0, 8, 85, 1, 9, 2, 2, 0, 0])
    for j in range(n_wr):
        nodes_A.append([d_wr0 + 3 * j, 0, 9 + j, 1, 0, 3, 3, 3, 0, 0])

    sum_state = sum(nd[5] for nd in nodes_A)
    sum_nout = sum(nd[4] for nd in nodes_A)

    pm = [a_off, 0, c_off, 0, c_off, 0, d_off, 0, e_off, 0, end, 0]
    pm += [sum_state, nA, nD + sum_nout + n_in, nC + nD + n_in, nD, nE]
    pm += [nA, 0, nC, nD, nE, 0]
    for nd in nodes_A:
        pm += nd
    pm += data_words
    for e in edges:
        pm += list(e)
    for k, p in sorted(enumerate(params), key=lambda kp: kp[1]["slot"]):
        pm += [k, k, p["slot"], 0]
    for k in range(n_in):
        pm += [k, k, k, 0]
    assert len(pm) == end

    # Outer blob layout
    # 0..11: header
    # 12..15: paths [1, 0] (@0x0c = root) and [1, 2] (@0x0e = member 1)
    # 16..: value pairs [1, word] for 7 slot defaults + 5 pid defaults = 12 pairs (24 words)
    v0 = 0x10
    n_pinit = n_in + n_wr
    tree = v0 + 2 * n_pinit
    pmo = tree + 4
    pin = pmo + len(pm)
    ini = pin + 4 * n_pinit
    n_ini = n_wr + n_pinit
    sub = ini + 2 * n_ini

    b = [3, 2, tree, 1, ini, n_ini, pmo, len(pm), sub, 0, pin, n_pinit]
    b += [1, 0, 1, 2]
    # Values for kind-1 (7 slots)
    for p in params:
        b += [1, p["default_word"]]
    # Values for kind-2 (5 pids: Speed, Beats, Tone, Level, DryThru)
    for p in params[:n_wr]:
        b += [1, p["default_word"]]
    # Node tree: root only
    b += [0, comp_id, 0, 0]
    b += pm
    # post_init: kind 1 feeds slots on root (0x0c); kind 2 sets pids on member 1 (0x0e)
    for k, p in enumerate(params):
        b += [0x0C, p["slot"], v0 + 2 * k, 1]
    for j, p in enumerate(params[:n_wr]):
        b += [0x0E, p["pid"], v0 + 2 * (n_in + j), 2]
    # init_list: every word holding a path offset (5 writer data[0] + 12 post_init[0])
    for j in range(n_wr):
        b += [1, pmo + d_wr0 + 3 * j]
    for k in range(n_pinit):
        b += [1, pin + 4 * k]
    assert len(b) == sub
    return b


def patch_entry5(e5: bytes, params: list):
    """Clone 0x6000e1 in Blob 0 -> prim 0x12e and append Metronome blob to Entry 5."""
    w5 = list(struct.unpack("<%dI" % (len(e5) // 4), e5))
    assert w5[0] == 0x28267E5E and w5[1] == 4, f"bad Entry 5 header: {w5[:6]}"
    nblobs, dir_off, b0_off, total_words = w5[2], w5[3], w5[4], w5[5]
    assert total_words == len(w5)
    dir_pairs = [(w5[dir_off + 2 * k], w5[dir_off + 2 * k + 1]) for k in range(nblobs)]

    b0_ln, b0_cur_off = dir_pairs[0]
    b0_words = list(w5[b0_cur_off: b0_cur_off + b0_ln])
    added_blobs = [list(w5[off: off + ln]) for (ln, off) in dir_pairs[N_STOCK_MODELS:]]

    # Clone composite 0x6000e1 at the END of Blob 0 (preserves NAM's DDR2 table offsets!)
    old_cap = pa.SHARC_BLOB0_MAX_WORDS
    old_base = pa.SHARC_BLOB0_BASE
    pa.SHARC_BLOB0_MAX_WORDS = BLOB0_CAP
    pa.SHARC_BLOB0_BASE = BLOB0_BASE
    try:
        b0_words, new_comp_id = pa.clone_composite_in_blob0(b0_words, HOST_COMP_ID)
        ct = b0_words[0x10]
        hdr = b0_words[ct + 7 * (new_comp_id - 0x600000): ct + 7 * (new_comp_id - 0x600000) + 7]
        assert hdr[2] == 3, f"{new_comp_id:#x} expected 3 members, got {hdr[2]}"
        r = hdr[3] + 20
        assert b0_words[r + 6] == 0x80 and b0_words[r + 7] == 1 and b0_words[r + 9] == 1
        b0_words[r + 6] = METRO_PRIM_ID
        b0_words[r + 11] = 0
        b0_words[r + 13] = METRO_DM_WORDS
        b0_words[r + 14] = METRO_PM_WORDS
        for k in range(15, 20):
            b0_words[r + k] = 0
        err = pa.sharc_blob0_check(b0_words, BLOB0_CAP)
        assert err is None, f"Blob 0 check failed: {err}"
    finally:
        pa.SHARC_BLOB0_MAX_WORDS = old_cap
        pa.SHARC_BLOB0_BASE = old_base

    metro_blob = metronome_host_blob(new_comp_id, params)
    added_blobs.append(metro_blob)

    if dir_off > 6:
        w5 = w5[:dir_off]
    new_blob_idx = nblobs
    new_nblobs = nblobs + 1
    new_dir_off = len(w5)
    cur_end = new_dir_off + 2 * new_nblobs
    dir_pairs = list(dir_pairs[:N_STOCK_MODELS])
    dir_pairs[0] = (len(b0_words), cur_end)
    w5[4] = cur_end
    cur_end += len(b0_words)
    for ab in added_blobs:
        dir_pairs.append((len(ab), cur_end))
        cur_end += len(ab)

    for ln, off in dir_pairs:
        w5.extend((ln, off))
    w5.extend(b0_words)
    for ab in added_blobs:
        w5.extend(ab)

    w5[2] = new_nblobs
    w5[3] = new_dir_off
    w5[5] = len(w5)
    new_e5 = struct.pack("<%dI" % len(w5), *w5)
    assert len(new_e5) <= E5_MAX, f"Entry 5 {len(new_e5):#x} > {E5_MAX:#x}"
    return new_e5, new_blob_idx, new_comp_id, len(b0_words)


# ---- Entry 4 (Model Database) helpers ----
def patch_entry4(e4: bytes, blob_index: int, params: list):
    """Append HD2_UtilMetronomeMono to Entry 4 (preserving stock + any NAM models)."""
    info = pa.parse_entry3_full(e4)
    src = pa.find_model(info, HOST_MODEL)

    buf = bytearray(e4)
    h = list(struct.unpack_from("<10I", buf, 0))
    magic, ver, tsize, str_off, scrc, str_len, mtab_off, mcnt, gtab_off, gcnt = h
    assert tsize == len(buf), "Entry 4 size mismatch"

    nstr, slen = struct.unpack_from("<2I", buf, str_off)
    assert slen == str_len
    recs = bytes(buf[str_off + 8: str_off + 8 + 12 * nstr])
    sdata = bytes(buf[str_off + 8 + 12 * nstr: str_off + slen])
    names = {}
    for i in range(nstr):
        roff, crc, ln = struct.unpack_from("<3I", recs, 12 * i)
        names.setdefault(sdata[roff:roff + ln].decode("latin1"), i)
    if METRO_NAME in names:
        raise ValueError(f"{METRO_NAME!r} already exists in Entry 4")

    added_srecs = []

    def intern(sv: str) -> int:
        nonlocal sdata
        if sv in names:
            return names[sv]
        raw = sv.encode("latin1")
        added_srecs.append(struct.pack("<3I", len(sdata), zlib.crc32(raw) & 0xFFFFFFFF, len(raw)))
        sdata += raw + b"\x00"
        names[sv] = nstr + len(added_srecs) - 1
        return names[sv]

    base_end = str_off if str_off > 0x200 else _align(len(buf), 0x200)

    def extract_tail_model(dm):
        m_meta = bytes(buf[dm[1]: dm[1] + 12 * dm[0]])
        m_states = bytes(buf[dm[10]: dm[10] + 20 * dm[6]]) if (dm[6] and dm[10] >= base_end) else None
        p_items = []
        for p_i in range(dm[7]):
            poff = dm[11] + 32 * p_i
            pm_cnt, pm_off, p_ni, p_ty, p_sl, p_mn, p_mx, p_df = struct.unpack_from("<5I3I", buf, poff)
            pmeta_b = bytes(buf[pm_off: pm_off + 12 * pm_cnt]) if (pm_cnt and pm_off >= base_end) else None
            p_items.append((pm_cnt, pm_off, p_ni, p_ty, p_sl, p_mn, p_mx, p_df, pmeta_b))
        return (dm, m_meta, m_states, p_items)

    extra_models = [
        extract_tail_model(list(struct.unpack_from("<14I", buf, mtab_off + 56 * m_i)))
        for m_i in range(N_STOCK_MODELS, mcnt)
    ]

    i_name = intern(METRO_NAME)
    i_disp = intern(METRO_DISPLAY)
    i_key = names["displayName"]
    new_id = mcnt

    d = list(struct.unpack_from("<14I", buf, src["off"]))
    # Read LT's empty-meta offset from src's first state record
    lt_empty_meta_off = struct.unpack_from("<5I", buf, d[10])[1]

    meta = bytearray(buf[d[1]: d[1] + 12 * d[0]])
    for k in range(d[0]):
        ks, kt, kv = struct.unpack_from("<3I", meta, 12 * k)
        if ks == i_key:
            assert kt == 7
            struct.pack_into("<3I", meta, 12 * k, ks, kt, i_disp)

    m_states = b"".join(
        struct.pack("<5I", 0, lt_empty_meta_off, intern(p["state"]), p["type"], k)
        for k, p in enumerate(params)
    )
    d[6] = len(params)
    p_items = []
    for p in params:
        pmeta_b = b"".join(
            struct.pack("<3I", intern(k), t, intern(v) if t == 7 else v)
            for k, t, v in p["meta"]
        )
        p_items.append((
            len(p["meta"]), 0, intern(p["name"]), p["type"], p["slot"],
            p["min_word"], p["max_word"], p["default_word"], pmeta_b,
        ))
    d[7] = len(params)
    d[2] = i_name
    d[3] = new_id
    d[13] = blob_index
    extra_models.append((d, bytes(meta), m_states, p_items))

    n_new = nstr + len(added_srecs)
    section = struct.pack("<2I", n_new, 8 + 12 * n_new + len(sdata)) + recs + b"".join(added_srecs) + sdata

    saved_slots = []
    for k in range(gcnt):
        rec = gtab_off + 32 * k
        lc, lo = struct.unpack_from("<2I", buf, rec + 20)
        lst = list(struct.unpack_from(f"<{lc}I", buf, lo)) if lc else []
        saved_slots.append((k, lc, lo, lst))

    new_str_off = base_end
    new_mtab = _align(new_str_off + len(section), 0x200)
    cur_off = new_mtab + 56 * (mcnt + 1)
    tail_blobs = bytearray()
    desc_tail = bytearray()
    for dm, m_meta, m_states, p_items in extra_models:
        dm[1] = cur_off + len(tail_blobs)
        tail_blobs += m_meta
        tail_blobs += bytes(_align(len(tail_blobs), 4) - len(tail_blobs))
        if m_states is not None:
            dm[10] = cur_off + len(tail_blobs)
            tail_blobs += m_states
            tail_blobs += bytes(_align(len(tail_blobs), 4) - len(tail_blobs))
        if p_items:
            resolved_p = []
            for pm_cnt, pm_off, p_ni, p_ty, p_sl, p_mn, p_mx, p_df, pmeta_b in p_items:
                if pmeta_b is not None:
                    pm_off = cur_off + len(tail_blobs)
                    tail_blobs += pmeta_b
                    tail_blobs += bytes(_align(len(tail_blobs), 4) - len(tail_blobs))
                resolved_p.append(struct.pack("<5I3I", pm_cnt, pm_off, p_ni, p_ty, p_sl, p_mn, p_mx, p_df))
            dm[11] = cur_off + len(tail_blobs)
            tail_blobs += b"".join(resolved_p)
            tail_blobs += bytes(_align(len(tail_blobs), 4) - len(tail_blobs))
        desc_tail += struct.pack("<14I", *dm)

    table = bytes(buf[mtab_off: mtab_off + 56 * N_STOCK_MODELS]) + bytes(desc_tail)
    out = bytearray(buf[:base_end])
    if len(out) < base_end:
        out += bytes(base_end - len(out))
    out += section
    out += bytes(new_mtab - len(out)) + table + tail_blobs
    out += bytes(_align(len(out), 4) - len(out))

    slots = []
    for k, lc, lo, lst in saved_slots:
        rec = gtab_off + 32 * k
        if src["model_id"] in lst:
            lst = lst + [new_id]
            slots.append(k)
        if src["model_id"] in lst or lo >= base_end:
            struct.pack_into("<2I", out, rec + 20, len(lst), len(out))
            out += struct.pack(f"<{len(lst)}I", *lst)

    h[2], h[3], h[5], h[6], h[7] = len(out), new_str_off, len(section), new_mtab, mcnt + 1
    h[4] = zlib.crc32(out[new_str_off:new_str_off + len(section)]) & 0xFFFFFFFF
    struct.pack_into("<10I", out, 0, *h)
    assert len(out) <= E4_MAX, f"Entry 4 {len(out):#x} > {E4_MAX:#x}"
    return bytes(out), new_id, i_name, slots


# ---- Entry 0 (M4 Main App) helpers ----
class _E0Image:
    def __init__(self, e0: bytes):
        self.b = bytearray(e0)
        magic, size, icrc, ver, nsegs = struct.unpack_from("<5I", self.b, 0)
        assert magic == 0x230B0C5E and size == len(self.b), (hex(magic), size, len(self.b))
        self.segs = []
        off = 0x34
        for _ in range(nsegs):
            slen, dst, nxt = struct.unpack_from("<3I", self.b, off)
            assert nxt == off + 12 + slen
            self.segs.append([off, off + 12, slen, dst, nxt])
            off = nxt

    def fo(self, va: int, n: int = 4) -> int:
        for _, p, l, d, _ in self.segs:
            if d <= va and va + n <= d + l:
                return p + va - d
        raise ValueError(f"{va:#x}+{n} not mapped in Entry 0")

    def rd(self, va: int, n: int) -> bytes:
        f = self.fo(va, n)
        return bytes(self.b[f: f + n])

    def wr(self, va: int, data: bytes):
        f = self.fo(va, len(data))
        self.b[f: f + len(data)] = data

    def u32(self, va: int) -> int:
        return struct.unpack("<I", self.rd(va, 4))[0]


def patch_entry0(e0: bytes, src_ni: int, new_ni: int, n_visible: int = 5, n_total: int = 7):
    """Add Metronome to Table 1, Table 2, and Volume/Pan -> Mono browser list in Entry 0."""
    im = _E0Image(e0)

    # 1. Read & extend Table 1
    tab1 = im.u32(TAB1_BASE_PTRS[0])
    assert all(im.u32(p) == tab1 for p in TAB1_BASE_PTRS), "Table 1 pointers inconsistent"
    rd1, n1 = pa._decode_thumb_movw(im.rd(TAB1_CNT_INSN, 4))
    assert im.u32(TAB1_END_PTR) == tab1 + 12 * n1, "Table 1 end pointer mismatch"
    for a in TAB1_CNT_M1_INSNS:
        assert pa._decode_thumb_movw(im.rd(a, 4))[1] == n1 - 1
    t1 = bytearray(im.rd(tab1, 12 * n1))
    rows1 = [struct.unpack_from("<IHHI", t1, 12 * i) for i in range(n1)]
    assert new_ni not in [r[0] for r in rows1], f"name_idx {new_ni} already in Table 1"
    free_pids = sorted(set(range(1, 833)) - {r[1] for r in rows1})
    preset_id = free_pids[0]
    t1 += struct.pack("<IHHI", new_ni, preset_id, 0, METRO_DSP_COST)
    new_n1 = n1 + 1

    # 2. Read & extend Table 2 (cloned from HD2_VolPanGainMono; counts = (5, 7, 7))
    tab2 = im.u32(TAB2_BASE_PTR)
    rd2, n2 = pa._decode_thumb_movw(im.rd(TAB2_CNT_INSN, 4))
    assert n2 == n1
    t2 = bytearray(im.rd(tab2, 44 * n2))
    src_row2 = next(
        t2[44 * i: 44 * (i + 1)]
        for i in range(n2)
        if struct.unpack_from("<I", t2, 44 * i)[0] == src_ni
    )
    row2 = bytearray(src_row2)
    struct.pack_into("<I", row2, 0, new_ni)
    row2[4:20] = METRO_SHORT.encode("latin1")[:16].ljust(16, b"\x00")
    struct.pack_into("<3I", row2, 24, n_visible, n_total, n_total)
    t2 += row2
    new_n2 = n2 + 1

    # 3. Read & extend Volume/Pan -> Mono browser list (16, 0)
    bl_ptr = im.u32(BLIST_PTR_TAB + 4 * METRO_BLIST_IDX)
    bl_cnt = im.u32(BLIST_CNT_TAB + 4 * METRO_BLIST_IDX)
    assert bl_ptr and bl_cnt, "Volume/Pan -> Mono browser list not found"
    bl_raw = bytearray(im.rd(bl_ptr, 48 * bl_cnt))
    src_item = None
    for k in range(bl_cnt):
        bt, mi, ci, u12 = struct.unpack_from("<IIiH", bl_raw, 48 * k)
        if mi == src_ni:
            src_item = bytearray(bl_raw[48 * k: 48 * (k + 1)])
            struct.pack_into("<IIiH", src_item, 0, bt, new_ni, ci, preset_id if ci == -1 else u12)
            src_item[14:40] = METRO_DISPLAY.encode("latin1")[:25].ljust(26, b"\x00")
            struct.pack_into("<2I", src_item, 40, 1, 0)
            break
    assert src_item is not None, f"source model ni={src_ni} not in Volume/Pan -> Mono list"
    bl_new = bytes(bl_raw + src_item)
    new_bl_cnt = bl_cnt + 1

    # 4. Place new tables without disturbing any existing seg0 code hooks!
    s0_va, s0_len = im.segs[0][3], im.segs[0][2]
    in_seg0_adjacent = (
        s0_va <= tab1 < s0_va + s0_len
        and tab2 == tab1 + 12 * n1
        and tab2 + 44 * n2 <= s0_va + s0_len
    )

    if in_seg0_adjacent:
        # NAM build: Table 1 & Table 2 are already adjacent in seg0, so stock
        # Table 2 in seg2 (0x280e0828, 36,212 B) is 100% dead!
        # Put new Table 1 in dead seg2 hole, shift Table 2 down to tab1 in seg0,
        # and put the tiny Volume/Pan->Mono list right after Table 2 in seg0.
        assert len(t1) <= STOCK_TAB2_BYTES, "Table 1 exceeds dead stock Table 2 hole"
        span_end = tab2 + 44 * n2
        a1 = STOCK_TAB2_VA
        a2 = tab1
        a_bl = _align(a2 + len(t2), 4)
        assert a_bl + len(bl_new) <= span_end, (
            f"relocated Table 2 + browser list ({a_bl + len(bl_new) - a2} B) exceeds span ({span_end - a2} B)"
        )
        im.wr(a1, bytes(t1))
        im.wr(a2, bytes(t2))
        im.wr(a_bl, bl_new)
        # Zero leftover tail inside the freed seg0 span for cleanliness
        tail_start = a_bl + len(bl_new)
        if tail_start < span_end:
            im.wr(tail_start, bytes(span_end - tail_start))
        mode = "in-place (NAM seg0 + dead seg2 Table 2 hole)"
        grow_cave = b""
    else:
        # Stock build: append Table 1, Table 2, and Volume/Pan->Mono into seg0 cave
        base = _align(s0_va + s0_len, 4)
        pad0 = base - (s0_va + s0_len)
        cave = bytearray(pad0)

        def put(chunk: bytes) -> int:
            va = s0_va + s0_len + len(cave)
            cave.extend(chunk)
            cave.extend(bytes((-len(cave)) & 3))
            return va

        a1 = put(bytes(t1))
        a2 = put(bytes(t2))
        a_bl = put(bl_new)
        assert s0_va + s0_len + len(cave) <= SEG0_LIMIT, (
            f"seg0 would overflow 0x{SEG0_LIMIT:x} ({s0_va + s0_len + len(cave):#x})"
        )
        mode = "appended to seg0 cave (stock)"
        grow_cave = bytes(cave)

    # 5. Update pointers & counts in seg2 (before any seg0 splice!)
    for p in TAB1_BASE_PTRS:
        im.wr(p, struct.pack("<I", a1))
    im.wr(TAB1_END_PTR, struct.pack("<I", a1 + len(t1)))
    im.wr(TAB1_CNT_INSN, pa._encode_thumb_movw(rd1, new_n1))
    for a in TAB1_CNT_M1_INSNS:
        rd_m1, _ = pa._decode_thumb_movw(im.rd(a, 4))
        im.wr(a, pa._encode_thumb_movw(rd_m1, new_n1 - 1))
    im.wr(TAB2_BASE_PTR, struct.pack("<I", a2))
    im.wr(TAB2_CNT_INSN, pa._encode_thumb_movw(rd2, new_n2))
    im.wr(BLIST_PTR_TAB + 4 * METRO_BLIST_IDX, struct.pack("<I", a_bl))
    im.wr(BLIST_CNT_TAB + 4 * METRO_BLIST_IDX, struct.pack("<I", new_bl_cnt))

    # 6. Splice seg0 growth if needed & fix internal CRCs
    if grow_cave:
        b, segs = im.b, im.segs
        h0, _, l0, d0, n0 = segs[0]
        delta = len(grow_cave)
        out = bytearray(b[:n0]) + grow_cave + b[n0:]
        struct.pack_into("<3I", out, h0, l0 + delta, d0, n0 + delta)
        for h, _, l, d, n in segs[1:]:
            struct.pack_into("<3I", out, h + delta, l, d, n + delta)
        struct.pack_into("<I", out, 4, len(out))
        new_e0 = l6ia.fix_internal_crcs(bytes(out))
    else:
        new_e0 = l6ia.fix_internal_crcs(bytes(im.b))

    return new_e0, {
        "preset_id": preset_id,
        "tab1": (a1, new_n1),
        "tab2": (a2, new_n2),
        "blist": (a_bl, new_bl_cnt),
        "mode": mode,
        "seg0_end": s0_va + s0_len + len(grow_cave),
    }


def patch_image(src_path: str, out_path: str, asm_path: str = ASM_PATH):
    """Patch a Helix LT v3.80.0 .hxf or .l6ia image to add the Metronome block."""
    data, was_hxf = pa.load_l6ia_from_any(src_path)
    ents = l6ia.parse(data)

    e0 = pa.get_entry_swapped(data, E_MAIN)
    e2 = data[ents[E_SHARC]["payload_off"]: ents[E_SHARC]["payload_off"] + ents[E_SHARC]["payload_len"]]
    e4 = pa.get_entry_swapped(data, E_DB)
    e5 = pa.get_entry_swapped(data, E_GL)

    info4 = pa.parse_entry3_full(e4)
    src_ni = pa.find_model(info4, HOST_MODEL)["words"][2]
    params = build_metro_params(e4, info4)

    new_e2, e2_info = patch_entry2(e2, asm_path=asm_path)
    new_e5, blob_idx, comp_id, b0_len = patch_entry5(e5, params)
    new_e4, model_id, new_ni, grp_slots = patch_entry4(e4, blob_idx, params)
    new_e0, e0_info = patch_entry0(e0, src_ni=src_ni, new_ni=new_ni, n_visible=5, n_total=len(params))

    # Re-parse Entry 4 to verify integrity
    chk4 = pa.parse_entry3_full(new_e4)
    assert chk4["models"][-1]["name"] == METRO_NAME
    assert chk4["models"][-1]["model_id"] == model_id
    assert chk4["models"][-1]["blob_index"] == blob_idx

    new_l6ia, _, _ = l6ia.rebuild_archive(
        data,
        {
            E_MAIN: new_e0,
            E_SHARC: l6ia.swap32(new_e2),
            E_DB: new_e4,
            E_GL: new_e5,
        },
    )

    if out_path.lower().endswith(".hxf"):
        if not was_hxf:
            raise ValueError("Cannot pack .hxf when input is .l6ia (use .l6ia output for RAM boot)")
        raw_in = open(src_path, "rb").read()
        out_bytes = hxf.pack(new_l6ia, raw_in)
    else:
        out_bytes = new_l6ia

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    open(out_path, "wb").write(out_bytes)

    return {
        "e2": e2_info,
        "e5": {"blob_idx": blob_idx, "comp_id": comp_id, "b0_len": b0_len},
        "e4": {"model_id": model_id, "name_idx": new_ni, "groups": grp_slots},
        "e0": e0_info,
        "out_path": out_path,
    }


def main():
    ap = argparse.ArgumentParser(description="Add native SHARC Metronome block to Helix LT 3.80.0 firmware")
    ap.add_argument("input", help="Input Helix LT 3.80.0 .hxf or .l6ia")
    ap.add_argument("output", help="Output .l6ia (or .hxf if input is .hxf)")
    args = ap.parse_args()

    res = patch_image(args.input, args.output)
    e2, e5, e4, e0 = res["e2"], res["e5"], res["e4"], res["e0"]
    print(f"Entry 2 (SHARC): {e2['n_insns']} instrs @ 0x{e2['entry']:06x}, prim 0x12e hooked "
          f"(len=0x{e2['e2_len']:x}, spare={e2['e2_spare']} B, blob0_expanded={e2['expanded_blob0']})")
    print(f"Entry 5 (Graph): blob {e5['blob_idx']} on composite 0x{e5['comp_id']:x} "
          f"(Blob 0 = 0x{e5['b0_len']:x} / 0x{BLOB0_CAP:x} words)")
    print(f"Entry 4 (DB)   : '{METRO_DISPLAY}' ({METRO_NAME}) model_id={e4['model_id']}, "
          f"name_idx={e4['name_idx']}, groups={e4['groups']}")
    print(f"Entry 0 (M4)   : preset_id={e0['preset_id']}, Table 1=0x{e0['tab1'][0]:08x} ({e0['tab1'][1]} rows), "
          f"Table 2=0x{e0['tab2'][0]:08x} ({e0['tab2'][1]} rows), "
          f"Vol/Pan->Mono=0x{e0['blist'][0]:08x} ({e0['blist'][1]} items) [{e0['mode']}]")
    print(f"Wrote {res['out_path']}")


if __name__ == "__main__":
    main()
