/*
 * gen_big.c - streaming producer for the memory scenario.
 *
 * Emits one non-interlaced RGBA8 PNG (signature, IHDR, a SINGLE IDAT
 * holding the complete zlib stream, IEND) on stdout, using constant
 * memory regardless of image size.  Runs in its own process so its
 * footprint is measured separately from the consuming session.
 *
 * Usage: gen_big WIDTH HEIGHT [filtmode]
 *   filtmode 0 = filter None on every row (default)
 *             1 = cycle through filters 0..4
 *
 * Pixel pattern (must match consume_big.c):
 *   R=(x+y)&255 G=(3*x)&255 B=(5*y)&255 A=255
 */
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <zlib.h>

static void write_all(int fd, const void *buf, size_t n) {
    const uint8_t *p = buf;
    while (n) {
        ssize_t w = write(fd, p, n);
        if (w > 0) { p += w; n -= (size_t)w; }
        else if (w < 0 && errno == EINTR) {}
        else { perror("write"); exit(2); }
    }
}

static void put_be32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)(v >> 24); p[1] = (uint8_t)(v >> 16);
    p[2] = (uint8_t)(v >> 8);  p[3] = (uint8_t)v;
}

static void chunk_header(uint32_t len, const char type[4], uint32_t *crc) {
    uint8_t hdr[8];
    put_be32(hdr, len);
    memcpy(hdr + 4, type, 4);
    write_all(STDOUT_FILENO, hdr, 8);
    *crc = (uint32_t)crc32(0L, (const Bytef *)(hdr + 4), 4);
}

static void chunk_crc_trailer(uint32_t crc) {
    uint8_t b[4];
    put_be32(b, crc);
    write_all(STDOUT_FILENO, b, 4);
}

static uint8_t paeth(int a, int b, int c) {
    int p = a + b - c, pa = abs(p - a), pb = abs(p - b), pc = abs(p - c);
    if (pa <= pb && pa <= pc) return (uint8_t)a;
    if (pb <= pc) return (uint8_t)b;
    return (uint8_t)c;
}

int main(int argc, char **argv) {
    if (argc < 3) {
        fprintf(stderr,
                "usage: %s WIDTH HEIGHT [filtmode]\n"
                "  filtmode 0=filter None, 1=cycle 0..4, 2=random RGBA\n",
                argv[0]);
        return 2;
    }
    uint32_t w = (uint32_t)strtoul(argv[1], NULL, 10);
    uint32_t h = (uint32_t)strtoul(argv[2], NULL, 10);
    int filtmode = argc > 3 ? atoi(argv[3]) : 0;
    if (w == 0 || h == 0 || w > 8192 || h > 8192) {
        fprintf(stderr, "dimensions out of range\n");
        return 2;
    }
    /* Deterministic PRNG so producer and consumer agree on every byte. */
    uint64_t rng = 0x123456789abcdef0ULL ^
                   ((uint64_t)w << 32) ^ (uint64_t)h;

    /* 1. Deflate filtered scanlines into a temp file (constant memory). */
    FILE *tmp = tmpfile();
    if (!tmp) { perror("tmpfile"); return 2; }
    z_stream zs;
    zs.zalloc = Z_NULL; zs.zfree = Z_NULL; zs.opaque = Z_NULL;
    if (deflateInit2(&zs, Z_BEST_SPEED, Z_DEFLATED, 15, 8,
                     Z_DEFAULT_STRATEGY) != Z_OK)
        return 2;

    size_t rb = (size_t)w * 4, stride = 1 + rb;
    uint8_t *raw = malloc(stride);
    uint8_t *prev = calloc(1, rb);     /* reconstructed row above */
    uint8_t *cur = malloc(rb);         /* reconstructed current row */
    uint8_t *const buf0 = prev, *const buf1 = cur;
    uint8_t zout[65536];
    if (!raw || !prev || !cur) return 2;

    for (uint32_t y = 0; y < h; y++) {
        /* Random mode forces filter None: high-entropy data is
         * incompressible regardless of predictor. */
        uint8_t f = filtmode == 1 ? (uint8_t)(y % 5) : 0;
        raw[0] = f;
        for (size_t i = 0; i < rb; i++) {
            /* All predictors are reconstructed-domain byte values. */
            uint8_t a = i >= 4 ? cur[i - 4] : 0;
            uint8_t b = prev[i];
            uint8_t c = i >= 4 ? prev[i - 4] : 0;
            uint32_t x = i / 4;
            int k = (int)(i & 3);
            uint8_t v;
            if (filtmode == 2) {
                rng = rng * 6364136223846793005ULL + 1442695040888963407ULL;
                v = (uint8_t)(rng >> 33);
            } else {
                switch (k) {
                case 0: v = (uint8_t)((x + y) & 255); break;
                case 1: v = (uint8_t)((3 * x) & 255); break;
                case 2: v = (uint8_t)((5 * y) & 255); break;
                default: v = 255;
                }
            }
            uint8_t enc;
            switch (f) {
            case 0: enc = v; break;
            case 1: enc = (uint8_t)(v - a); break;
            case 2: enc = (uint8_t)(v - b); break;
            case 3: enc = (uint8_t)(v - ((a + b) >> 1)); break;
            default: enc = (uint8_t)(v - paeth(a, b, c));
            }
            raw[1 + i] = enc;
            /* Reconstruct exactly as the decoder must. */
            switch (f) {
            case 0: cur[i] = enc; break;
            case 1: cur[i] = (uint8_t)(enc + a); break;
            case 2: cur[i] = (uint8_t)(enc + b); break;
            case 3: cur[i] = (uint8_t)(enc + ((a + b) >> 1)); break;
            default: cur[i] = (uint8_t)(enc + paeth(a, b, c));
            }
        }
        zs.next_in = raw;
        zs.avail_in = (uInt)stride;
        while (zs.avail_in) {
            zs.next_out = zout;
            zs.avail_out = sizeof(zout);
            if (deflate(&zs, Z_NO_FLUSH) != Z_OK) return 2;
            size_t n = sizeof(zout) - zs.avail_out;
            if (n && fwrite(zout, 1, n, tmp) != n) return 2;
        }
        uint8_t *t = prev;
        prev = cur;
        cur = t;
    }
    free(buf0);
    free(buf1);
    for (;;) {
        zs.next_out = zout;
        zs.avail_out = sizeof(zout);
        int r = deflate(&zs, Z_FINISH);
        size_t n = sizeof(zout) - zs.avail_out;
        if (n && fwrite(zout, 1, n, tmp) != n) return 2;
        if (r == Z_STREAM_END) break;
    }
    deflateEnd(&zs);
    free(raw);
    long clen = ftell(tmp);
    if (clen <= 0) return 2;
    rewind(tmp);

    /* 2. Emit the PNG container. */
    static const uint8_t sig[8] = {0x89, 0x50, 0x4e, 0x47,
                                   0x0d, 0x0a, 0x1a, 0x0a};
    write_all(STDOUT_FILENO, sig, 8);

    uint8_t ihdr[13];
    put_be32(ihdr, w);
    put_be32(ihdr + 4, h);
    ihdr[8] = 8; ihdr[9] = 6; ihdr[10] = 0; ihdr[11] = 0; ihdr[12] = 0;
    uint32_t crc;
    chunk_header(13, "IHDR", &crc);
    crc = (uint32_t)crc32(crc, ihdr, 13);
    write_all(STDOUT_FILENO, ihdr, 13);
    chunk_crc_trailer(crc);

    /* One IDAT over the whole zlib stream; CRC updated while splicing. */
    chunk_header((uint32_t)clen, "IDAT", &crc);
    uint8_t buf[65536];
    long left = clen;
    while (left) {
        size_t n = fread(buf, 1,
                         left < (long)sizeof(buf) ? (size_t)left
                                                  : sizeof(buf), tmp);
        if (n == 0) { perror("fread"); return 2; }
        crc = (uint32_t)crc32(crc, buf, (uInt)n);
        write_all(STDOUT_FILENO, buf, n);
        left -= (long)n;
    }
    chunk_crc_trailer(crc);
    fclose(tmp);

    chunk_header(0, "IEND", &crc);
    chunk_crc_trailer(crc);
    return 0;
}
