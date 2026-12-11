/* dsp_meter_lt.c - Live DSP usage meter for Helix LT 3.80.0 Signal Flow view.
 *
 * Chained in place of signalFlowView_paint (0x280d72e5 via pointer @ 0x28093c48):
 *   1. Calls stock signalFlowView_paint(fb, view) first.
 *   2. Under dsp_lock(0), reads every block's dsp_cost (hundredths of %, out of
 *      usable block budget 7500 = 9000 max - 1500 fixed overhead) for Path 1
 *      (blocks 0..15) and Path 2 (blocks 16..31), then releases dsp_unlock(0).
 *   3. Under widget_lock(), draws:
 *        - each occupied block's rounded % in crisp white on a compact dark pill
 *          strictly inside the block's 48x48 erase rect;
 *        - Path 1 total ("1:XX/75") above Path 1 right edge (y=56) and
 *          Path 2 total ("2:XX/75") between Path 1 and Path 2 right edge (y=194),
 *          color-coded by load (white < 50, amber 50..64, coral-red >= 65).
 *
 * Purely position-independent (no .data/.bss, no absolute intra-module pointers)
 * so helix-lt/lt_dsp_meter.py can append it directly to Entry 0 seg0's free cave
 * on stock, CANARY, NAM2_PERSONAL, or NAM4_LAYERS without relinking. */
#include <stdint.h>

#define STOCK_SFV_PAINT     0x280D72E5u
#define FILL_RECT_ADDR      0x2808CFF9u
#define WIDGET_LOCK_ADDR    0x2808EF1Du
#define WIDGET_UNLOCK_ADDR  0x2808EF29u
#define DSP_MODEL_PTR       0x284EE4E0u
#define DSP_LOCK_ADDR       0x28144FD5u
#define DSP_UNLOCK_ADDR     0x28144FEDu

#define IMG_BLOCK_NONE      0x99u
#define BLOCK_BUDGET        75u

#define TOTAL_RIGHT         792
#define PATH1_TOTAL_TOP     56
#define PATH2_TOTAL_TOP     194
#define TOTAL_SCALE         2
#define TOTAL_MAX_CHARS     8   /* "1:100/75" */

typedef int  (*paint_fn)(void *fb, void *view);
typedef void (*fill_rect_fn)(void *fb, int x, int y, int w, int h, uint32_t rgb, int anchor);
typedef void (*void_fn)(void);
typedef void (*lock_arg_fn)(int idx);

/* 3x5 bitmap glyphs (bit 14 = top-left, 3 bits per row x 5 rows):
 * 0..9, 10='/', 11='%', 12=':' */
static uint16_t glyph_bits(uint8_t g) {
    switch (g) {
    case 0:  return 0x7B6Fu; /* 111 101 101 101 111 */
    case 1:  return 0x2C97u; /* 010 110 010 010 111 */
    case 2:  return 0x73E7u; /* 111 001 111 100 111 */
    case 3:  return 0x73CFu; /* 111 001 111 001 111 */
    case 4:  return 0x5BC9u; /* 101 101 111 001 001 */
    case 5:  return 0x79CFu; /* 111 100 111 001 111 */
    case 6:  return 0x79EFu; /* 111 100 111 101 111 */
    case 7:  return 0x7249u; /* 111 001 001 001 001 */
    case 8:  return 0x7BEFu; /* 111 101 111 101 111 */
    case 9:  return 0x7BCFu; /* 111 101 111 001 111 */
    case 10: return 0x12A4u; /* 001 001 010 100 100  '/' */
    case 11: return 0x52A5u; /* 101 001 010 100 101  '%' */
    case 12: return 0x0410u; /* 000 010 000 010 000  ':' */
    default: return 0u;
    }
}

static int fmt_uint(uint32_t v, uint8_t *out) {
    if (v > 999u) v = 999u;
    uint8_t tmp[4];
    int n = 0;
    do {
        tmp[n++] = (uint8_t)(v % 10u);
        v /= 10u;
    } while (v);
    for (int i = 0; i < n; ++i) out[i] = tmp[n - 1 - i];
    return n;
}

static void draw_glyphs(void *fb, const uint8_t *gs, int count, int x, int y, int scale, uint32_t color) {
    fill_rect_fn fill = (fill_rect_fn)FILL_RECT_ADDR;
    for (int i = 0; i < count; ++i) {
        uint16_t bits = glyph_bits(gs[i]);
        for (int row = 0; row < 5; ++row) {
            for (int col = 0; col < 3; ++col) {
                if (bits & 0x4000u)
                    fill(fb, x + col * scale, y + row * scale, scale, scale, color, 0);
                bits <<= 1;
            }
        }
        x += 4 * scale;
    }
}

static int32_t block_cost(const uint8_t *model, uint32_t block_idx) {
    uint32_t handle = *(const uint32_t *)(model + block_idx * 0x54u + 0x14u);
    if (handle > 0x4Bu) return -1;
    uint32_t node_tab = *(const uint32_t *)(model + 0x5060u);
    if (!node_tab) return -1;
    uint32_t node = *(const uint32_t *)(node_tab + handle * 4u + 0x24u);
    if (!node) return -1;
    if (*(const uint8_t *)(node + 5u) != 1u) return -1;
    return *(const int32_t *)(node + 0x44u);
}

static void draw_block_pct(void *fb, const uint8_t *w, uint32_t pct) {
    uint8_t gs[4];
    int n = fmt_uint(pct, gs);
    int32_t wx = *(const int32_t *)(w + 0x0Cu);
    int32_t wy = *(const int32_t *)(w + 0x10u);
    int32_t ww = *(const int32_t *)(w + 0x14u);
    int32_t wh = *(const int32_t *)(w + 0x18u);
    uint8_t anchor = *(const uint8_t *)(w + 0x1Cu);
    if (ww <= 0 || wh <= 0) return;

    int col = anchor % 3;
    int row = anchor / 3;
    int left = wx - (col * ww) / 2;
    int top  = wy - (row * wh) / 2;
    int side = ww < wh ? ww : wh;          /* square icon portion (48x48 even in move mode) */
    int cx = left + ww / 2;
    int cy = top + side / 2;

    int scale = 2;
    int tw = (4 * n - 1) * scale;
    int th = 5 * scale;
    if (tw + 6 > ww || th + 6 > side) {
        scale = 1;
        tw = (4 * n - 1);
        th = 5;
        if (tw + 4 > ww || th + 4 > side) return;
    }
    int tx = cx - tw / 2;
    int ty = cy - th / 2;

    /* Compact dark backing pill strictly inside the icon rect for readability on every color/bypass */
    fill_rect_fn fill = (fill_rect_fn)FILL_RECT_ADDR;
    fill(fb, tx - 2, ty - 2, tw + 4, th + 4, 0x080808u, 0);
    draw_glyphs(fb, gs, n, tx, ty, scale, 0xFFFFFFu);
}

static void draw_path_total(void *fb, uint32_t path_num, uint32_t sum_pct, int top_y) {
    fill_rect_fn fill = (fill_rect_fn)FILL_RECT_ADDR;
    int box_w = (4 * TOTAL_MAX_CHARS - 1) * TOTAL_SCALE + 6;
    int box_h = 5 * TOTAL_SCALE + 4;
    fill(fb, TOTAL_RIGHT - box_w, top_y - 2, box_w, box_h, 0x000000u, 0);

    uint8_t gs[10];
    int n = 0;
    gs[n++] = (uint8_t)path_num;           /* '1' or '2' */
    gs[n++] = 12u;                         /* ':' */
    n += fmt_uint(sum_pct, gs + n);
    gs[n++] = 10u;                         /* '/' */
    n += fmt_uint(BLOCK_BUDGET, gs + n);

    uint32_t color = 0xE8F4FFu;
    if (sum_pct >= 65u) color = 0xFF5544u;
    else if (sum_pct >= 50u) color = 0xFFCC33u;

    int tw = (4 * n - 1) * TOTAL_SCALE;
    draw_glyphs(fb, gs, n, TOTAL_RIGHT - tw - 2, top_y, TOTAL_SCALE, color);
}

/* Entry point: placed at offset 0 of the binary (.text.entry) so callers jump to base|1. */
__attribute__((section(".text.entry"), used))
int lt_dsp_meter_paint(void *fb, void *view) {
    int ret = ((paint_fn)STOCK_SFV_PAINT)(fb, view);

    int32_t costs[32];
    for (int i = 0; i < 32; ++i) costs[i] = -1;
    uint32_t sums[2] = {0u, 0u};
    int have_model = 0;

    const uint8_t *model = *(const uint8_t *const *)DSP_MODEL_PTR;
    if (model) {
        ((lock_arg_fn)DSP_LOCK_ADDR)(0);
        model = *(const uint8_t *const *)DSP_MODEL_PTR;
        if (model) {
            have_model = 1;
            for (int p = 0; p < 2; ++p) {
                for (int s = 0; s < 16; ++s) {
                    int idx = p * 16 + s;
                    int32_t c = block_cost(model, (uint32_t)idx);
                    costs[idx] = c;
                    if (c >= 0) sums[p] += ((uint32_t)c + 50u) / 100u;
                }
            }
        }
        ((lock_arg_fn)DSP_UNLOCK_ADDR)(0);
    }

    if (!have_model) return ret;

    ((void_fn)WIDGET_LOCK_ADDR)();
    const uint8_t *v = (const uint8_t *)view;
    for (int p = 0; p < 2; ++p) {
        const uint8_t *w = v + 0x64u + (uint32_t)p * 0x4C0u;
        for (int s = 0; s < 16; ++s, w += 0x4Cu) {
            if (!*(const uint8_t *)(w + 0x1Du)) continue;
            if (*(const uint32_t *)(w + 0x04u) == IMG_BLOCK_NONE) continue;
            int32_t c = costs[p * 16 + s];
            if (c < 0) continue;
            draw_block_pct(fb, w, ((uint32_t)c + 50u) / 100u);
        }
    }
    draw_path_total(fb, 1u, sums[0], PATH1_TOTAL_TOP);
    draw_path_total(fb, 2u, sums[1], PATH2_TOTAL_TOP);
    ((void_fn)WIDGET_UNLOCK_ADDR)();

    return ret;
}
