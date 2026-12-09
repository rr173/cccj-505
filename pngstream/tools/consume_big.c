/*
 * consume_big.c - measured consumer for the memory scenario.
 *
 * Reads one PNG from stdin in fragments of at most FRAG bytes and feeds
 * a pngstream session.  It is the process whose peak RSS is checked:
 *   - before the (single) IDAT CRC completes, zero rows are delivered;
 *   - the feed that completes that IDAT delivers every row at once;
 *   - after IEND, input end must confirm PNGS_DONE;
 *   - every delivered row is checked against the known pixel pattern.
 *
 * Usage: consume_big WIDTH HEIGHT [FRAG]
 */
#include "pngstream.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static uint32_t g_w, g_h;
static uint32_t g_rows;
static long g_bad_pixels;
static int g_random;
static uint64_t g_rng;

static uint8_t next_rand(void) {
    g_rng = g_rng * 6364136223846793005ULL + 1442695040888963407ULL;
    return (uint8_t)(g_rng >> 33);
}

static int check_row(uint32_t y, const uint8_t *rgba, void *user) {
    (void)user;
    if (y != g_rows) {
        fprintf(stderr, "out-of-order row: got %u after %u\n", y, g_rows);
        g_bad_pixels++;
    }
    for (uint32_t x = 0; x < g_w; x++) {
        const uint8_t *p = rgba + (size_t)x * 4;
        uint8_t want[4];
        if (g_random) {
            want[0] = next_rand();
            want[1] = next_rand();
            want[2] = next_rand();
            want[3] = next_rand();
        } else {
            want[0] = (uint8_t)((x + y) & 255);
            want[1] = (uint8_t)((3 * x) & 255);
            want[2] = (uint8_t)((5 * y) & 255);
            want[3] = 255;
        }
        if (p[0] != want[0] || p[1] != want[1] ||
            p[2] != want[2] || p[3] != want[3]) {
            if (g_bad_pixels < 5)
                fprintf(stderr,
                        "pixel mismatch y=%u x=%u: got %02x%02x%02x%02x\n",
                        y, x, p[0], p[1], p[2], p[3]);
            g_bad_pixels++;
        }
    }
    g_rows++;
    return 0;
}

static long vmhwm_kb(void) {
    FILE *f = fopen("/proc/self/status", "r");
    if (!f)
        return -1;
    char line[256];
    long kb = -1;
    while (fgets(line, sizeof(line), f)) {
        if (strncmp(line, "VmHWM:", 6) == 0) {
            sscanf(line + 6, "%ld", &kb);
            break;
        }
    }
    fclose(f);
    return kb;
}

int main(int argc, char **argv) {
    if (argc < 3) {
        fprintf(stderr,
                "usage: %s WIDTH HEIGHT [FRAG] [MODE]\n"
                "  MODE 0=pattern (default) 1=random RGBA\n", argv[0]);
        return 2;
    }
    g_w = (uint32_t)strtoul(argv[1], NULL, 10);
    g_h = (uint32_t)strtoul(argv[2], NULL, 10);
    size_t frag = argc > 3 ? (size_t)strtoul(argv[3], NULL, 10) : 65536;
    if (frag == 0)
        frag = 65536;
    g_random = argc > 4 ? atoi(argv[4]) : 0;
    g_rng = 0x123456789abcdef0ULL ^
            ((uint64_t)g_w << 32) ^ (uint64_t)g_h;

    pngs_session *s = pngs_new(check_row, NULL, NULL);
    if (!s) {
        fprintf(stderr, "pngs_new failed\n");
        return 2;
    }

    uint8_t *buf = malloc(frag);
    if (!buf)
        return 2;

    int rows_started = 0;
    int saw_full_burst = 0;    /* the first delivery yields every row */
    size_t total = 0;

    for (;;) {
        ssize_t n = read(STDIN_FILENO, buf, frag);
        if (n < 0) {
            perror("read");
            return 2;
        }
        if (n == 0)
            break;
        total += (size_t)n;
        uint32_t before = g_rows;
        pngs_status st = pngs_feed(s, buf, (size_t)n);
        if (st != PNGS_OK && st != PNGS_DONE) {
            fprintf(stderr, "feed failed: %s\n", pngs_error(s));
            return 1;
        }
        uint32_t after = g_rows;
        if (after > before && !rows_started) {
            rows_started = 1;
            /* First delivery must be the whole image at once, because
             * nothing is visible before the single IDAT's CRC verifies. */
            if (before == 0 && after == g_h)
                saw_full_burst = 1;
        }
    }

    pngs_status st = pngs_finish(s);
    if (st != PNGS_DONE) {
        fprintf(stderr, "finish failed: %s\n", pngs_error(s));
        return 1;
    }
    long peak_kb = vmhwm_kb();
    long peak_mib = peak_kb / 1024;

    int ok = 1;
    if (g_rows != g_h) {
        fprintf(stderr, "rows=%u expected=%u\n", g_rows, g_h);
        ok = 0;
    }
    if (g_bad_pixels) {
        fprintf(stderr, "%ld bad pixels / order faults\n", g_bad_pixels);
        ok = 0;
    }
    if (!saw_full_burst) {
        fprintf(stderr,
                "delivery semantics wrong: rows appeared before the "
                "IDAT CRC completed, or not delivered in one burst\n");
        ok = 0;
    }

    printf("bytes=%zu rows=%u peak_rss=%ld KiB (~%ld MiB) %s\n", total,
           g_rows, peak_kb, peak_mib, ok ? "OK" : "FAIL");
    pngs_close(s);
    free(buf);
    return ok ? 0 : 1;
}
