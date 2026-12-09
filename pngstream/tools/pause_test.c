/*
 * pause_test.c - verify the headline preview guarantee on a single-IDAT
 * PNG: feeding every byte up to (but not including) the IDAT's four CRC
 * bytes must deliver zero rows; delivering those four bytes (then the
 * trailing IEND) must deliver every row, in order, exactly once.
 *
 * Usage: pause_test WIDTH HEIGHT MODE  (reads the PNG from stdin)
 */
#include "pngstream.h"

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static uint32_t g_w, g_h, g_rows;
static int g_random;
static uint64_t g_rng;

static uint8_t rnd(void) {
    g_rng = g_rng * 6364136223846793005ULL + 1442695040888963407ULL;
    return (uint8_t)(g_rng >> 33);
}

static int on_row(uint32_t y, const uint8_t *rgba, void *user) {
    (void)user;
    if (y != g_rows) {
        fprintf(stderr, "order fault: y=%u expected=%u\n", y, g_rows);
        return 1;
    }
    for (uint32_t x = 0; x < g_w; x++) {
        const uint8_t *p = rgba + (size_t)x * 4;
        uint8_t want[4];
        if (g_random) {
            want[0] = rnd(); want[1] = rnd();
            want[2] = rnd(); want[3] = rnd();
        } else {
            want[0] = (uint8_t)((x + y) & 255);
            want[1] = (uint8_t)((3 * x) & 255);
            want[2] = (uint8_t)((5 * y) & 255);
            want[3] = 255;
        }
        if (memcmp(p, want, 4) != 0) {
            fprintf(stderr, "pixel fault y=%u x=%u\n", y, x);
            return 1;
        }
    }
    g_rows++;
    return 0;
}

static uint32_t be32(const uint8_t *p) {
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8) | p[3];
}

int main(int argc, char **argv) {
    if (argc < 4) {
        fprintf(stderr, "usage: %s WIDTH HEIGHT MODE < png\n", argv[0]);
        return 2;
    }
    g_w = (uint32_t)strtoul(argv[1], NULL, 10);
    g_h = (uint32_t)strtoul(argv[2], NULL, 10);
    g_random = atoi(argv[3]);
    g_rng = 0x123456789abcdef0ULL ^
            ((uint64_t)g_w << 32) ^ (uint64_t)g_h;

    /* Slurp stdin (this is the test harness, not the measured session). */
    size_t cap = 1 << 20, len = 0;
    uint8_t *buf = malloc(cap);
    for (;;) {
        if (len == cap) {
            cap *= 2;
            buf = realloc(buf, cap);
        }
        ssize_t n = read(STDIN_FILENO, buf + len, cap - len);
        if (n <= 0)
            break;
        len += (size_t)n;
    }

    /* Walk chunks to find the (single) IDAT's CRC offset. */
    if (len < 8 || memcmp(buf, (uint8_t[]){0x89, 'P', 'N', 'G',
                        0x0d, 0x0a, 0x1a, 0x0a}, 8) != 0) {
        fprintf(stderr, "not a png\n");
        return 2;
    }
    size_t pos = 8, idat_crc = 0, n_idat = 0;
    while (pos + 8 <= len) {
        uint32_t clen = be32(buf + pos);
        int is_idat = memcmp(buf + pos + 4, "IDAT", 4) == 0;
        if (is_idat) {
            n_idat++;
            idat_crc = pos + 8 + clen; /* start of this IDAT's CRC */
        }
        pos += 12 + (size_t)clen;
    }
    if (n_idat != 1 || idat_crc == 0 || idat_crc + 4 > len) {
        fprintf(stderr, "test requires exactly one IDAT (found %zu)\n",
                n_idat);
        return 2;
    }

    pngs_session *s = pngs_new(on_row, NULL, NULL);

    /* 1. Everything before the IDAT CRC: zero rows. */
    pngs_status st = pngs_feed(s, buf, idat_crc);
    if (st != PNGS_OK) {
        fprintf(stderr, "pre-CRC feed failed: %s\n", pngs_error(s));
        return 1;
    }
    if (g_rows != 0) {
        fprintf(stderr, "FAIL: %u rows visible before CRC\n", g_rows);
        return 1;
    }

    /* 2. The four CRC bytes plus the rest (IEND): all rows at once. */
    st = pngs_feed(s, buf + idat_crc, len - idat_crc);
    if (st != PNGS_DONE) {
        fprintf(stderr, "post-CRC feed failed: %s\n", pngs_error(s));
        return 1;
    }
    if (g_rows != g_h) {
        fprintf(stderr, "FAIL: after CRC rows=%u expected=%u\n",
                g_rows, g_h);
        return 1;
    }
    if (pngs_finish(s) != PNGS_DONE) {
        fprintf(stderr, "FAIL finish: %s\n", pngs_error(s));
        return 1;
    }
    printf("pause_test OK: zero rows before IDAT CRC, then %u rows\n",
           g_rows);
    pngs_close(s);
    free(buf);
    return 0;
}
