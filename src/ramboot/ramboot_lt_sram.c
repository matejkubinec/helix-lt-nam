/* ramboot_lt_sram.c - Helix LT Branch C1 RAM-boot receiver (embedded in Entry 0
 * seg0 cave at 0x100112B0 by helix-lt/ramstub.py; triggered via unused
 * updater.c command 11 at 0x2811a308).
 *
 * Unlike Stomp's cold-DFU ramboot.c, this runs after Line 6's stock bootloader
 * has already configured PLL1 (204 MHz), PLL0USB, and the external SDRAM
 * controller (EMC). Therefore it does NOT touch clock or EMC registers:
 *   1. ramboot_lt_entry() disables IRQs, switches CONTROL=0 / MSP=0x10020000,
 *      stops SysTick, NVIC, GPDMA, holds Cortex-M0 in reset (RGU_RESET_CTRL1
 *      bit 24 so M0 releases USB0), and zeroes .bss;
 *   2. measures the live core clock (read-only CGU_FREQ_MON) and tests free
 *      SDRAM at LT_STAGE_BASE (0x29D80000), leaving eMMC untouched (zero eMMC
 *      write code is compiled into this image);
 *   3. detaches USB0 briefly and re-enumerates as 1209:0001 speaking the exact
 *      same RAMB vendor-request protocol as src/ramboot/ramboot.c;
 *   4. on RB_REQ_GO, validates the boot descriptor at LT_DESC (0x29DFF000),
 *      resets USB0, restores SDIO clock to PLL1, zeroes the stale sdmmcDev
 *      card struct (0x10080000..0x1008025c) so the booted app performs a clean
 *      eMMC cold-init, copies ramboot_stub to LT_STUB_ADDR (0x10090000), copies
 *      staged SRAM segments (seg0/seg1/seg3), and jumps to Entry 0. */
#include <stdint.h>
#include "lpc4350.h"
#include "emmc.h"
#include "ramboot.h"

/* Helix LT free SDRAM layout (docs/research/HELIX_LT_RAMBOOT.md) */
#define LT_HOOK_BASE    0x29900000u
#define LT_STAGE_BASE   0x29D80000u
#define LT_DESC         0x29DFF000u
#define LT_FREE_END     0x29E00000u
#define LT_STUB_ADDR    0x10090000u

#define CGU_FREQ_MON             REG32(CGU_BASE + 0x014u)
#define CGU_SEL_PLL1             0x09000800u
#define RGU_RESET_CTRL0          REG32(RGU_BASE + 0x100u)
#define RGU_RESET_CTRL1          REG32(RGU_BASE + 0x104u)
#define RGU_RESET_ACTIVE_STATUS1 REG32(RGU_BASE + 0x154u)
#define GPDMA_CONFIG             REG32(0x40002030u)
#define NVIC_ICER(n)             REG32(0xE000E180u + 4u * (n))
#define NVIC_ICPR(n)             REG32(0xE000E280u + 4u * (n))
#define SCB_CPACR                REG32(0xE000ED88u)

static void spin(uint32_t n) { while (n--) __asm volatile ("nop"); }

static int vendor(const uint8_t *s);
#define USB_VENDOR(s) vendor(s)
#include "usb_mon.h"

static uint8_t chunk[RB_CHUNK] __attribute__((aligned(4096)));
static uint32_t crc_table[256];
static uint32_t ptr, len32, flags, emmc_status, sdram_ok;
static uint32_t core_mhz, emc_mhz, sdram_bad_at;
static uint32_t pending_len;
static volatile int go;

extern uint32_t _sbss, _ebss;
void ramboot_lt_main(void) __attribute__((noreturn, used));

/* Entry jumped to from patched updater.c cmd 11 (0x2811a308).
 * Runs in Thread mode with PSP active, so we MUST switch to MSP at top of SRAM0
 * and disable interrupts before touching any static/stack memory. */
__attribute__((section(".entry"), naked, used))
void ramboot_lt_entry(void) {
    __asm volatile (
        "cpsid i\n"
        "movs r0, #0\n"
        "msr control, r0\n"
        "isb\n"
        "ldr r0, =0x10020000\n"
        "msr msp, r0\n"
        "isb\n"
        "ldr r0, =_sbss\n"
        "ldr r1, =_ebss\n"
        "movs r2, #0\n"
        "1: cmp r0, r1\n"
        "bhs 2f\n"
        "str r2, [r0], #4\n"
        "b 1b\n"
        "2: bl ramboot_lt_main\n"
        "3: b 3b\n"
        ".ltorg\n"
    );
}

/* Read-only CGU frequency monitor: measure core M4 clock against 12 MHz IRC. */
static unsigned measure_core_mhz(void) {
    unsigned source = (CGU_BASE_M4_CLK >> 24) & 0x1Fu;
    if (source == 1u) return 12u;
    CGU_FREQ_MON = (source << 24) | (1u << 23) | 511u;
    for (unsigned n = 0; CGU_FREQ_MON & (1u << 23); ++n) if (n > 4000000u) return 0;
    uint32_t m = CGU_FREQ_MON;
    unsigned counted = (m >> 9) & 0x3FFFu, irc = 511u - (m & 0x1FFu);
    return irc ? (counted * 12u + irc / 2u) / irc : 0;
}

static int sdram_test(uint32_t base, uint32_t bytes) {
    volatile uint32_t *m = (volatile uint32_t *)base;
    for (uint32_t turn = 0; turn < 2; ++turn) {
        uint32_t flip = turn ? 0xFFFFFFFFu : 0u;
        for (uint32_t i = 0; i < bytes / 4u; ++i) m[i] = (i * 0x9E3779B1u + 0x1234567u) ^ flip;
        for (uint32_t i = 0; i < bytes / 4u; ++i) {
            uint32_t want = (i * 0x9E3779B1u + 0x1234567u) ^ flip, got = m[i];
            if (got == want) continue;
            sdram_bad_at = base + 4u * i;
            return 0;
        }
    }
    return 1;
}

static void crc_init(void) {
    for (uint32_t i = 0; i < 256; ++i) {
        uint32_t c = i;
        for (int k = 0; k < 8; ++k) c = (c & 1u) ? (0xEDB88320u ^ (c >> 1)) : (c >> 1);
        crc_table[i] = c;
    }
}
static uint32_t crc_more(uint32_t c, const uint8_t *p, uint32_t n) {
    while (n--) c = crc_table[(c ^ *p++) & 0xFFu] ^ (c >> 8);
    return c;
}

static void put32(uint8_t *p, uint32_t v) { p[0] = v; p[1] = v >> 8; p[2] = v >> 16; p[3] = v >> 24; }

static int in_sdram(uint32_t a, uint32_t n) {
    return a >= SDRAM_BASE && a <= LT_FREE_END && n <= LT_FREE_END - a;
}

static void send_info(unsigned len) {
    static uint8_t b[64] __attribute__((aligned(4)));
    for (unsigned i = 0; i < sizeof b; ++i) b[i] = 0;
    b[0] = 'R'; b[1] = 'A'; b[2] = 'M'; b[3] = 'B';
    put32(b + 4, RB_VERSION);
    put32(b + 8, flags);                        /* 1 SDRAM up and tested, 2 eMMC up */
    put32(b + 12, core_mhz);
    put32(b + 16, emc_mhz);
    put32(b + 20, emmc_status);
    put32(b + 24, emmc_sectors);
    put32(b + 28, sdram_bad_at);
    put32(b + 32, LT_HOOK_BASE);
    put32(b + 36, LT_STAGE_BASE);
    put32(b + 40, LT_DESC);
    put32(b + 44, LT_FREE_END);
    put32(b + 48, RB_CHUNK);
    usb_send(b, sizeof b, len);
    (void)usb_puts; (void)usb_puthex;
}

static void data_done(void) {
    uint32_t *d = (uint32_t *)ptr;
    const uint32_t *s = (const uint32_t *)chunk;
    for (uint32_t i = 0; i < pending_len / 4u; ++i) d[i] = s[i];
    for (uint32_t i = pending_len & ~3u; i < pending_len; ++i) ((uint8_t *)ptr)[i] = chunk[i];
    ptr += pending_len;
    usb_ack();
}

static int vendor(const uint8_t *s) {
    unsigned type = s[0], req = s[1];
    uint32_t value = s[2] | (s[3] << 8u), index = s[4] | (s[5] << 8u), len = s[6] | (s[7] << 8u);
    uint32_t arg = value | (index << 16);
    static uint8_t r[8] __attribute__((aligned(4)));
    if (type == 0xC0 && req == RB_REQ_INFO) { send_info(len); return 1; }
    if (type == 0x40 && req == RB_REQ_ADDR) {
        if (!sdram_ok || !in_sdram(arg, 0)) { usb_stall(); return 1; }
        ptr = arg; usb_ack(); return 1;
    }
    if (type == 0x40 && req == RB_REQ_LEN) { len32 = arg; usb_ack(); return 1; }
    if (type == 0x40 && req == RB_REQ_DATA) {
        if (!sdram_ok || len > RB_CHUNK || !in_sdram(ptr, len)) { usb_stall(); return 1; }
        pending_len = len;
        usb_recv(chunk, len, data_done);
        return 1;
    }
    if (type == 0xC0 && req == RB_REQ_CRC) {
        if (!sdram_ok || !in_sdram(ptr, len32)) { usb_stall(); return 1; }
        put32(r, ~crc_more(0xFFFFFFFFu, (const uint8_t *)ptr, len32));
        usb_send(r, 4, len);
        return 1;
    }
    if (type == 0xC0 && req == RB_REQ_EMMC_CRC) {
        static uint32_t sec[128];
        if (emmc_status) { usb_stall(); return 1; }
        uint32_t c = 0xFFFFFFFFu, st = 0;
        for (uint32_t i = 0; i < len32 && !st; ++i) {
            st = emmc_read(arg + i, sec);
            c = crc_more(c, (const uint8_t *)sec, 512u);
        }
        put32(r, ~c); put32(r + 4, st);
        usb_send(r, 8, len);
        return 1;
    }
    if (type == 0x40 && req == RB_REQ_GO) {
        const uint32_t *d = (const uint32_t *)LT_DESC;
        if (value != RB_GO_KEY || !sdram_ok || d[0] != RB_DESC_MAGIC || d[2] > RB_MAX_COPIES) {
            usb_stall(); return 1;
        }
        usb_ack();
        go = 1;
        return 1;
    }
    return 0;
}

static int allowed_dst(uint32_t a, uint32_t n) {
    static const uint32_t r[4][2] = {
        {0x10000000u, 0x10020000u}, {0x10080000u, 0x10092000u},
        {0x20000000u, 0x20010000u}, {0x28000000u, LT_FREE_END},
    };
    for (unsigned i = 0; i < 4; ++i)
        if (a >= r[i][0] && a <= r[i][1] && n <= r[i][1] - a) return 1;
    return 0;
}

/* Position-independent copy-and-jump stub copied to LT_STUB_ADDR (0x10090000)
 * just before booting the uploaded Entry 0. */
extern const uint8_t ramboot_stub[], ramboot_stub_end[];
__asm__(
    ".text\n .align 2\n .thumb\n .global ramboot_stub\n .global ramboot_stub_end\n"
    ".thumb_func\n ramboot_stub:\n"
    "  cpsid i\n"
    "  ldr r1, [r0, #8]\n"                      /* number of staged SRAM copies */
    "  add r2, r0, #16\n"
    "1: cmp r1, #0\n beq 4f\n"
    "  ldmia r2!, {r3, r4, r5}\n"               /* dst, src, len */
    "2: cmp r5, #0\n beq 3f\n"
    "  ldr r6, [r4], #4\n str r6, [r3], #4\n subs r5, r5, #4\n b 2b\n"
    "3: subs r1, r1, #1\n b 1b\n"
    "4: ldr r1, [r0, #12]\n"                    /* param block (0x1008025c): normal boot = 0 */
    "  cbz r1, 5f\n"
    "  add r4, r1, #16\n str r4, [r1, #4]\n movs r4, #0\n str r4, [r1, #16]\n"
    "5: dsb\n isb\n"
    "  ldr r3, [r0, #4]\n"                      /* entry point (0x100000e5) */
    "  movs r0, #3\n"
    "  bx r3\n"
    ".align 2\n ramboot_stub_end:\n");

static void boot(void) {
    const uint32_t *d = (const uint32_t *)LT_DESC;
    for (uint32_t i = 0; i < d[2]; ++i) {
        uint32_t dst = d[4 + 3 * i], src = d[5 + 3 * i], n = d[6 + 3 * i];
        if (!allowed_dst(dst, n) || !in_sdram(src, n) || (n & 3u)) return;
    }
    for (uint32_t t = 0; t < 2000; ++t) { usb_poll(); spin(10000); }   /* finish GO status stage */

    __asm volatile ("cpsid i");
    USB_CMD &= ~1u;
    USB_CMD |= 2u;
    for (uint32_t t = 0; USB_CMD & 2u; ++t) if (t > 1000000u) break;
    SYST_CSR = 0;
    for (unsigned i = 0; i < 8; ++i) { NVIC_ICER(i) = 0xFFFFFFFFu; NVIC_ICPR(i) = 0xFFFFFFFFu; }
    CGU_BASE_SDIO_CLK = CGU_SEL_PLL1;           /* as the stock bootloader leaves it */

    /* Clear stale sdmmc card struct (0x10080000..0x1008025c, esp. card->magic
     * at 0x10080258 = 0x030a32c0) so the booted app's sdmmcDev_init (0x10005380)
     * always performs a clean full SDMMC + card cold initialization. */
    for (volatile uint32_t *p = (volatile uint32_t *)0x10080000u;
         p < (volatile uint32_t *)0x1008025cu; ++p)
        *p = 0u;

    uint8_t *to = (uint8_t *)LT_STUB_ADDR;
    const uint8_t *from = (const uint8_t *)((uint32_t)ramboot_stub & ~1u);
    for (uint32_t i = 0; i < (uint32_t)(ramboot_stub_end - from); ++i) to[i] = from[i];
    __asm volatile ("dsb\n isb");
    ((void (*)(const uint32_t *))(LT_STUB_ADDR | 1u))(d);
}

void ramboot_lt_main(void) {
    /* Let the bulk OUT ACK for cmd 11 finish cleanly on M0 before taking over USB0 */
    spin(2000000u);

    /* Quiet M4 interrupts, DMA, and hold Cortex-M0 in reset (M0 owns USB0 during normal run) */
    SCB_CPACR |= 0xFu << 20;
    __asm volatile ("dsb\n isb");
    SYST_CSR = 0;
    for (unsigned i = 0; i < 8; ++i) { NVIC_ICER(i) = 0xFFFFFFFFu; NVIC_ICPR(i) = 0xFFFFFFFFu; }
    GPDMA_CONFIG = 0;
    RGU_RESET_CTRL1 = (~RGU_RESET_ACTIVE_STATUS1) | (1u << 24);        /* assert M0APP_RST only */
    __asm volatile ("dsb\n isb");

    /* Detach USB0 pull-up cleanly so host sees 0e41:424a leave before 1209:0001 attaches */
    USB_CMD &= ~1u;
    spin(4000000u);

    /* Do not power-cycle eMMC here: booted Entry 0 cold-inits eMMC via sdmmcDev_init
     * because boot() zeroes 0x10080000..0x1008025c. */
    emmc_status = 0xFFFFFFFFu;
    crc_init();
    core_mhz = measure_core_mhz();
    emc_mhz = core_mhz / 2u;
    if (sdram_test(LT_STAGE_BASE, 0x40000u)) { sdram_ok = 1u; flags |= 1u; }
    (void)emmc_start;

    usb_start();
    for (;;) {
        uint32_t c;
        usb_poll();
        if (usb_command(&c) && ((c & 0xFFu) == 'R' || (c & 0xFFu) == 'D')) {
            RGU_RESET_CTRL0 = 1u;               /* CORE_RST: reboot back to installed firmware */
            for (;;) { }
        }
        if (go) { go = 0; boot(); }
    }
}
