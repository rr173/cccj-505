/*
 * test_pngstream.c - correctness tests for the streaming PNG session.
 * The large-image RSS scenario lives in gen_big/consume_big so that the
 * data supplier runs in a separately measured process.
 */
#include "pngstream.h"
#include "pnggen.h"

#include <stdio.h>
#include <string.h>
#include <unistd.h>

static int failures;
static int checks;

#define CHECK(cond)                                                      \
    do {                                                                 \
        checks++;                                                        \
        if (!(cond)) {                                                   \
            failures++;                                                  \
            printf("FAIL %d: %s\n", __LINE__, #cond);                    \
        }                                                                \
    } while (0)

/* ------------------------------------------------------------------ */
/* row collector                                                       */
/* ------------------------------------------------------------------ */

typedef struct {
    uint32_t width, height;
    const uint8_t *expect; /* expected RGBA pixels, or NULL to skip */
    uint32_t rows;
    uint32_t max_y_plus_one;
    int order_ok;
    int pixels_ok;
    int feeds_with_rows;
} collector;

static int on_row(uint32_t y, const uint8_t *rgba, void *user) {
    collector *c = user;
    if (!c)
        return 0;
    if (y != c->rows)
        c->order_ok = 0;
    c->rows++;
    if (c->expect &&
        memcmp(rgba, c->expect + (size_t)y * c->width * 4,
               (size_t)c->width * 4) != 0)
        c->pixels_ok = 0;
    return 0;
}

static uint8_t *pattern_pixels(uint32_t w, uint32_t h) {
    uint8_t *px = malloc((size_t)w * h * 4);
    for (uint32_t y = 0; y < h; y++)
        for (uint32_t x = 0; x < w; x++) {
            uint8_t *p = px + ((size_t)y * w + x) * 4;
            p[0] = (uint8_t)((x + y) & 0xff);
            p[1] = (uint8_t)(x & 0xff);
            p[2] = (uint8_t)(y & 0xff);
            p[3] = 255;
        }
    return px;
}

/* Feed png in fixed-size fragments (0 = whole buffer in one call). */
static pngs_status feed_fixed(pngs_session *s, const uint8_t *png,
                              size_t len, size_t frag, collector *c) {
    pngs_status st = PNGS_OK;
    size_t off = 0;
    if (frag == 0)
        frag = len ? len : 1;
    while (off < len) {
        size_t n = len - off;
        if (n > frag)
            n = frag;
        uint32_t before = c ? c->rows : 0;
        st = pngs_feed(s, png + off, n);
        if (c && c->rows > before)
            c->feeds_with_rows++;
        if (st != PNGS_OK && st != PNGS_DONE)
            return st;
        off += n;
    }
    return st;
}

/* ------------------------------------------------------------------ */
/* build variants                                                      */
/* ------------------------------------------------------------------ */

/* Build with every filter type exercised (cycling 0..4 per row). */
static uint8_t *build_filtered(const uint8_t *px, uint32_t w, uint32_t h,
                               size_t idat_cap, size_t *out_len) {
    size_t rb = (size_t)w * 4;
    size_t stride = 1 + rb;
    uint8_t *raw = malloc(stride * h);
    uint8_t *recon_prev = calloc(1, rb); /* reconstructed row above */
    uint8_t *recon_cur = malloc(rb);
    for (uint32_t y = 0; y < h; y++) {
        uint8_t f = (uint8_t)(y % 5);
        uint8_t *line = raw + (size_t)y * stride;
        const uint8_t *cur = px + (size_t)y * rb;
        line[0] = f;
        for (size_t i = 0; i < rb; i++) {
            /* All predictors are reconstructed-domain byte values. */
            uint8_t a = i >= 4 ? recon_cur[i - 4] : 0;
            uint8_t b = recon_prev[i];
            uint8_t cc = i >= 4 ? recon_prev[i - 4] : 0;
            uint8_t x = cur[i];
            uint8_t enc;
            switch (f) {
            case 0:
                enc = x;
                break;
            case 1:
                enc = (uint8_t)(x - a);
                break;
            case 2:
                enc = (uint8_t)(x - b);
                break;
            case 3:
                enc = (uint8_t)(x - ((a + b) >> 1));
                break;
            default: {
                int p = a + b - cc;
                int pa = abs(p - a), pb = abs(p - b), pc = abs(p - cc);
                uint8_t pr = (pa <= pb && pa <= pc) ? a
                             : (pb <= pc) ? b : cc;
                enc = (uint8_t)(x - pr);
                break;
            }
            }
            line[1 + i] = enc;
            /* Reconstruct exactly as the decoder must. */
            switch (f) {
            case 0: recon_cur[i] = enc; break;
            case 1: recon_cur[i] = (uint8_t)(enc + a); break;
            case 2: recon_cur[i] = (uint8_t)(enc + b); break;
            case 3: recon_cur[i] = (uint8_t)(enc + ((a + b) >> 1)); break;
            default: {
                int p = a + b - cc;
                int pa = abs(p - a), pb = abs(p - b), pc = abs(p - cc);
                uint8_t pr = (pa <= pb && pa <= pc) ? a
                             : (pb <= pc) ? b : cc;
                recon_cur[i] = (uint8_t)(enc + pr);
                break;
            }
            }
        }
        if (memcmp(recon_cur, cur, rb) != 0)
            abort(); /* generator self-check */
        uint8_t *t = recon_prev;
        recon_prev = recon_cur;
        recon_cur = t;
    }
    free(recon_prev);
    free(recon_cur);
    uLong clen = compressBound((uLong)(stride * h));
    uint8_t *z = malloc(clen);
    if (compress2(z, &clen, raw, (uLong)(stride * h), Z_BEST_SPEED) != Z_OK)
        abort();
    free(raw);

    size_t cap = 0, len = 0;
    uint8_t *out = NULL;
    static const uint8_t sig[8] = {0x89, 0x50, 0x4e, 0x47,
                                   0x0d, 0x0a, 0x1a, 0x0a};
    pg_chunk(&out, &len, &cap, "xxxx", sig, 0);
    memcpy(out, sig, 8);
    len = 8;
    uint8_t ihdr[13];
    pg_be32(ihdr, w);
    pg_be32(ihdr + 4, h);
    ihdr[8] = 8;
    ihdr[9] = 6;
    ihdr[10] = 0;
    ihdr[11] = 0;
    ihdr[12] = 0;
    pg_chunk(&out, &len, &cap, "IHDR", ihdr, 13);
    size_t off = 0;
    if (idat_cap == 0)
        idat_cap = clen;
    while (off < clen) {
        size_t n = clen - off;
        if (n > idat_cap)
            n = idat_cap;
        pg_chunk(&out, &len, &cap, "IDAT", z + off, n);
        off += n;
    }
    free(z);
    pg_chunk(&out, &len, &cap, "IEND", NULL, 0);
    *out_len = len;
    return out;
}

/* Build a PNG whose IDAT wraps an arbitrary (already zlib) payload. */
static uint8_t *wrap_zlib(uint32_t w, uint32_t h, const uint8_t *z,
                          size_t zlen, size_t idat_cap, size_t *out_len) {
    size_t cap = 0, len = 0;
    uint8_t *out = NULL;
    static const uint8_t sig[8] = {0x89, 0x50, 0x4e, 0x47,
                                   0x0d, 0x0a, 0x1a, 0x0a};
    pg_chunk(&out, &len, &cap, "xxxx", sig, 0);
    memcpy(out, sig, 8);
    len = 8;
    uint8_t ihdr[13];
    pg_be32(ihdr, w);
    pg_be32(ihdr + 4, h);
    ihdr[8] = 8;
    ihdr[9] = 6;
    ihdr[10] = 0;
    ihdr[11] = 0;
    ihdr[12] = 0;
    pg_chunk(&out, &len, &cap, "IHDR", ihdr, 13);
    size_t off = 0;
    if (idat_cap == 0)
        idat_cap = zlen ? zlen : 1;
    while (off < zlen) {
        size_t n = zlen - off;
        if (n > idat_cap)
            n = idat_cap;
        pg_chunk(&out, &len, &cap, "IDAT", z + off, n);
        off += n;
    }
    pg_chunk(&out, &len, &cap, "IEND", NULL, 0);
    *out_len = len;
    return out;
}

static uint8_t *zlib_of(const uint8_t *raw, size_t raw_len,
                        size_t *out_len) {
    uLong clen = compressBound((uLong)raw_len);
    uint8_t *z = malloc(clen);
    if (compress2(z, &clen, raw, (uLong)raw_len, Z_BEST_SPEED) != Z_OK)
        abort();
    *out_len = (size_t)clen;
    return z;
}

/* ------------------------------------------------------------------ */
/* tests                                                               */
/* ------------------------------------------------------------------ */

static void test_basic_various_frags(void) {
    uint32_t w = 53, h = 31;
    uint8_t *px = pattern_pixels(w, h);
    size_t len;
    uint8_t *png = pg_build(px, w, h, 0, &len);
    size_t frags[] = {0, 1, 2, 3, 7, 64, 4096, 100000};
    for (size_t k = 0; k < sizeof(frags) / sizeof(frags[0]); k++) {
        collector c = {w, h, px, 0, 0, 1, 1, 0};
        pngs_session *s = pngs_new(on_row, &c, NULL);
        pngs_status st = feed_fixed(s, png, len, frags[k], &c);
        CHECK(st == PNGS_DONE);
        CHECK(pngs_finish(s) == PNGS_DONE);
        CHECK(c.rows == h);
        CHECK(c.order_ok);
        CHECK(c.pixels_ok);
        pngs_close(s);
    }
    free(png);
    free(px);
}

static void test_all_filters_and_split_idats(void) {
    uint32_t w = 37, h = 23;
    uint8_t *px = pattern_pixels(w, h);
    size_t caps[] = {1, 7, 64, 777, 4096};
    for (size_t k = 0; k < sizeof(caps) / sizeof(caps[0]); k++) {
        size_t len;
        uint8_t *png = build_filtered(px, w, h, caps[k], &len);
        collector c = {w, h, px, 0, 0, 1, 1, 0};
        pngs_session *s = pngs_new(on_row, &c, NULL);
        /* byte-at-a-time: rows straddle chunks constantly. */
        CHECK(feed_fixed(s, png, len, 1, &c) == PNGS_DONE);
        CHECK(pngs_finish(s) == PNGS_DONE);
        CHECK(c.rows == h);
        CHECK(c.order_ok);
        CHECK(c.pixels_ok);
        pngs_close(s);
        free(png);
    }
    free(px);
}

static void test_incremental_delivery_and_no_replay(void) {
    uint32_t w = 17, h = 40;
    uint8_t *px = pattern_pixels(w, h);
    size_t len;
    /* Tiny IDATs so many chunks are required. */
    uint8_t *png = pg_build(px, w, h, 37, &len);

    collector c = {w, h, px, 0, 0, 1, 1, 0};
    pngs_session *s = pngs_new(on_row, &c, NULL);
    size_t off = 0;
    uint32_t last = 0;
    int delivered_in_chunks = 0;
    while (off < len) {
        size_t n = len - off;
        if (n > 16)
            n = 16;
        pngs_status st = pngs_feed(s, png + off, n);
        CHECK(st == PNGS_OK || st == PNGS_DONE);
        CHECK(c.rows >= last); /* never replay, never go backwards */
        if (c.rows > last)
            delivered_in_chunks++;
        last = c.rows;
        off += n;
    }
    CHECK(c.rows == h);
    CHECK(delivered_in_chunks > 1); /* rows really arrived incrementally */
    CHECK(pngs_finish(s) == PNGS_DONE);
    pngs_close(s);
    free(png);
    free(px);
}

static void test_one_feed_spans_chunks(void) {
    uint32_t w = 11, h = 9;
    uint8_t *px = pattern_pixels(w, h);
    size_t len;
    uint8_t *png = pg_build(px, w, h, 23, &len);
    collector c = {w, h, px, 0, 0, 1, 1, 0};
    pngs_session *s = pngs_new(on_row, &c, NULL);
    CHECK(pngs_feed(s, png, len) == PNGS_DONE);
    CHECK(c.rows == h); /* all rows delivered on return of that feed */
    CHECK(pngs_finish(s) == PNGS_DONE);
    pngs_close(s);
    free(png);
    free(px);
}

static void test_zero_length_idats(void) {
    uint32_t w = 5, h = 4;
    uint8_t *px = pattern_pixels(w, h);
    size_t len;
    uint8_t *png = pg_build(px, w, h, 50, &len);

    /* Insert an empty IDAT right after the first IDAT's header. */
    /* Build manually: sig + IHDR + empty IDAT + IDATs + IEND. */
    size_t raw_len = (1 + w * 4) * h;
    uint8_t *raw = calloc(1, raw_len);
    for (uint32_t y = 0; y < h; y++) {
        raw[y * (1 + w * 4)] = 0;
        memcpy(raw + y * (1 + w * 4) + 1, px + (size_t)y * w * 4, w * 4);
    }
    size_t zlen;
    uint8_t *z = zlib_of(raw, raw_len, &zlen);
    free(raw);

    size_t cap = 0, olen = 0;
    uint8_t *out = NULL;
    static const uint8_t sig[8] = {0x89, 0x50, 0x4e, 0x47,
                                   0x0d, 0x0a, 0x1a, 0x0a};
    pg_chunk(&out, &olen, &cap, "xxxx", sig, 0);
    memcpy(out, sig, 8);
    olen = 8;
    uint8_t ihdr[13];
    pg_be32(ihdr, w);
    pg_be32(ihdr + 4, h);
    ihdr[8] = 8; ihdr[9] = 6; ihdr[10] = 0; ihdr[11] = 0; ihdr[12] = 0;
    pg_chunk(&out, &olen, &cap, "IHDR", ihdr, 13);
    pg_chunk(&out, &olen, &cap, "IDAT", NULL, 0);
    pg_chunk(&out, &olen, &cap, "IDAT", z, zlen / 2);
    pg_chunk(&out, &olen, &cap, "IDAT", NULL, 0);
    pg_chunk(&out, &olen, &cap, "IDAT", z + zlen / 2, zlen - zlen / 2);
    pg_chunk(&out, &olen, &cap, "IEND", NULL, 0);
    free(z);

    collector c = {w, h, px, 0, 0, 1, 1, 0};
    pngs_session *s = pngs_new(on_row, &c, NULL);
    CHECK(feed_fixed(s, out, olen, 5, &c) == PNGS_DONE);
    CHECK(pngs_finish(s) == PNGS_DONE);
    CHECK(c.rows == h && c.pixels_ok && c.order_ok);
    pngs_close(s);
    free(out);
    free(png);
    free(px);
}

static void test_bad_signature(void) {
    uint32_t w = 4, h = 4;
    uint8_t *px = pattern_pixels(w, h);
    size_t len;
    uint8_t *png = pg_build(px, w, h, 0, &len);
    png[0] ^= 0xff;
    pngs_session *s = pngs_new(on_row, NULL, NULL);
    CHECK(pngs_feed(s, png, len) == PNGS_FORMAT);
    CHECK(pngs_finish(s) == PNGS_FORMAT); /* sticky */
    pngs_close(s);
    free(png);
    free(px);
}

static void test_bad_crc_keeps_earlier_rows(void) {
    uint32_t w = 9, h = 30;
    uint8_t *px = pattern_pixels(w, h);
    size_t len;
    uint8_t *png = pg_build(px, w, h, 41, &len); /* many IDATs */

    /* Corrupt the CRC of the third IDAT chunk. */
    size_t pos = 8;
    int idat_idx = 0;
    size_t victim = 0;
    while (pos + 8 <= len) {
        uint32_t n = ((uint32_t)png[pos] << 24) | ((uint32_t)png[pos + 1] << 16) |
                     ((uint32_t)png[pos + 2] << 8) | png[pos + 3];
        if (memcmp(png + pos + 4, "IDAT", 4) == 0) {
            idat_idx++;
            if (idat_idx == 3) {
                victim = pos + 8 + n + 2; /* flip a CRC byte */
                break;
            }
        }
        pos += 12 + n;
    }
    CHECK(victim != 0);
    png[victim] ^= 0x5a;

    collector c = {w, h, px, 0, 0, 1, 1, 0};
    pngs_session *s = pngs_new(on_row, &c, NULL);
    pngs_status st = feed_fixed(s, png, len, 13, &c);
    CHECK(st == PNGS_FORMAT);
    uint32_t rows_before = c.rows;
    CHECK(rows_before > 0);                 /* earlier good chunks delivered */
    CHECK(rows_before < h);                 /* bad chunk's rows not visible */
    /* Further feeds never deliver or replay anything. */
    CHECK(pngs_feed(s, png, len) == PNGS_FORMAT);
    CHECK(c.rows == rows_before);
    pngs_close(s);
    free(png);
    free(px);
}

static void test_bad_ihdr_crc(void) {
    uint32_t w = 4, h = 4;
    uint8_t *px = pattern_pixels(w, h);
    size_t len;
    uint8_t *png = pg_build(px, w, h, 0, &len);
    size_t ihdr = pg_find(png, len, "IHDR");
    png[ihdr + 8 + 13 + 1] ^= 0xff; /* IHDR CRC byte */
    pngs_session *s = pngs_new(on_row, NULL, NULL);
    CHECK(pngs_feed(s, png, len) == PNGS_FORMAT);
    pngs_close(s);
    free(png);
    free(px);
}

static void test_truncation_points(void) {
    uint32_t w = 8, h = 6;
    uint8_t *px = pattern_pixels(w, h);
    size_t len;
    uint8_t *png = pg_build(px, w, h, 55, &len);
    /* Every truncation point must error at finish (unless exact end). */
    for (size_t cut = 0; cut < len; cut++) {
        pngs_session *s = pngs_new(on_row, NULL, NULL);
        pngs_status st = feed_fixed(s, png, cut, 37, NULL);
        CHECK(st == PNGS_OK || st == PNGS_DONE);
        st = pngs_finish(s);
        CHECK(st == PNGS_FORMAT);
        pngs_close(s);
    }
    /* And the exact full file is fine. */
    pngs_session *s = pngs_new(on_row, NULL, NULL);
    CHECK(feed_fixed(s, png, len, 37, NULL) == PNGS_DONE);
    CHECK(pngs_finish(s) == PNGS_DONE);
    pngs_close(s);
    free(png);
    free(px);
}

static void test_trailing_bytes(void) {
    uint32_t w = 4, h = 4;
    uint8_t *px = pattern_pixels(w, h);
    size_t len;
    uint8_t *png = pg_build(px, w, h, 0, &len);
    uint8_t *with_tail = malloc(len + 3);
    memcpy(with_tail, png, len);
    memset(with_tail + len, 0xab, 3);
    pngs_session *s = pngs_new(on_row, NULL, NULL);
    CHECK(pngs_feed(s, with_tail, len + 3) == PNGS_FORMAT);
    pngs_close(s);

    /* Trailing byte arriving in a later feed also fails. */
    s = pngs_new(on_row, NULL, NULL);
    CHECK(pngs_feed(s, png, len) == PNGS_DONE);
    CHECK(pngs_feed(s, with_tail + len, 1) == PNGS_FORMAT);
    pngs_close(s);
    free(with_tail);
    free(png);
    free(px);
}

static void test_illegal_filter(void) {
    uint32_t w = 4, h = 2;
    size_t stride = 1 + w * 4;
    uint8_t raw[2 * stride];
    memset(raw, 0, sizeof(raw));
    raw[0] = 5; /* illegal filter type in the first scanline */
    size_t zlen;
    uint8_t *z = zlib_of(raw, sizeof(raw), &zlen);
    size_t len;
    uint8_t *png = wrap_zlib(w, h, z, zlen, 0, &len);
    pngs_session *s = pngs_new(on_row, NULL, NULL);
    CHECK(pngs_feed(s, png, len) == PNGS_FORMAT);
    pngs_close(s);
    free(png);
    free(z);
}

static void test_zlib_too_few_rows(void) {
    uint32_t w = 4, h = 4;
    /* A clean zlib stream that only covers one of four rows. */
    size_t stride = 1 + w * 4;
    uint8_t *raw = calloc(1, stride);
    size_t zlen;
    uint8_t *z = zlib_of(raw, stride, &zlen);
    size_t len;
    uint8_t *png = wrap_zlib(w, h, z, zlen, 0, &len);
    collector c = {w, h, NULL, 0, 0, 1, 1, 0};
    pngs_session *s = pngs_new(on_row, &c, NULL);
    CHECK(pngs_feed(s, png, len) == PNGS_DONE); /* structure complete */
    CHECK(c.rows == 1);
    CHECK(pngs_finish(s) == PNGS_FORMAT);       /* rows don't fill image */
    pngs_close(s);
    free(png);
    free(z);
    free(raw);
}

static void test_bytes_after_zlib_stream(void) {
    uint32_t w = 4, h = 2;
    size_t stride = 1 + w * 4;
    uint8_t *raw = calloc(1, stride * h);
    size_t zlen;
    uint8_t *z = zlib_of(raw, stride * h, &zlen);
    uint8_t *z2 = malloc(zlen + 1);
    memcpy(z2, z, zlen);
    z2[zlen] = 0; /* garbage after a valid zlib stream, inside IDAT */
    size_t len;
    uint8_t *png = wrap_zlib(w, h, z2, zlen + 1, 0, &len);
    pngs_session *s = pngs_new(on_row, NULL, NULL);
    CHECK(pngs_feed(s, png, len) == PNGS_FORMAT);
    pngs_close(s);
    free(png);
    free(z2);
    free(z);
    free(raw);
}

static void test_corrupt_zlib_payload(void) {
    /* Chunk CRC is valid, but the zlib bytes themselves are garbage. */
    uint32_t w = 4, h = 2;
    uint8_t junk[64];
    memset(junk, 0x7e, sizeof(junk));
    size_t len;
    uint8_t *png = wrap_zlib(w, h, junk, sizeof(junk), 0, &len);
    pngs_session *s = pngs_new(on_row, NULL, NULL);
    CHECK(pngs_feed(s, png, len) == PNGS_FORMAT);
    pngs_close(s);
    free(png);
}

static void test_truncated_zlib_stream(void) {
    /* A valid zlib prefix cut before its end: structure completes, but
     * finish() must reject the missing stream end / unfilled rows. */
    uint32_t w = 4, h = 4;
    size_t stride = 1 + w * 4;
    uint8_t *raw = calloc(1, stride * h);
    size_t zlen;
    uint8_t *z = zlib_of(raw, stride * h, &zlen);
    CHECK(zlen > 4);
    size_t cut = zlen - 4; /* drop the adler32 trailer / final block */
    size_t len;
    uint8_t *png = wrap_zlib(w, h, z, cut, 0, &len);
    pngs_session *s = pngs_new(on_row, NULL, NULL);
    pngs_status st = pngs_feed(s, png, len);
    CHECK(st == PNGS_OK || st == PNGS_DONE);
    CHECK(pngs_finish(s) == PNGS_FORMAT);
    pngs_close(s);
    free(png);
    free(z);
    free(raw);
}

static void test_bad_dimensions_and_order(void) {
    uint8_t px16[16] = {0};

    /* Width 0. */
    size_t len;
    uint8_t *png = wrap_zlib(0, 0, NULL, 0, 0, &len);
    /* wrap_zlib wrote width 0 into IHDR; IEND only, no IDAT. */
    pngs_session *s = pngs_new(on_row, NULL, NULL);
    CHECK(pngs_feed(s, png, len) == PNGS_FORMAT);
    pngs_close(s);
    free(png);

    /* Too large. */
    png = wrap_zlib(8193, 1, NULL, 0, 0, &len);
    s = pngs_new(on_row, NULL, NULL);
    CHECK(pngs_feed(s, png, len) == PNGS_FORMAT);
    pngs_close(s);
    free(png);

    /* IDAT before IHDR: sig + IDAT + IEND. */
    size_t cap = 0, olen = 0;
    uint8_t *out = NULL;
    static const uint8_t sig[8] = {0x89, 0x50, 0x4e, 0x47,
                                   0x0d, 0x0a, 0x1a, 0x0a};
    pg_chunk(&out, &olen, &cap, "xxxx", sig, 0);
    memcpy(out, sig, 8);
    olen = 8;
    pg_chunk(&out, &olen, &cap, "IDAT", px16, sizeof(px16));
    pg_chunk(&out, &olen, &cap, "IEND", NULL, 0);
    s = pngs_new(on_row, NULL, NULL);
    CHECK(pngs_feed(s, out, olen) == PNGS_FORMAT);
    pngs_close(s);
    free(out);

    /* Unknown chunk type where only IDAT/IEND are allowed. */
    uint32_t w = 2, h = 2;
    uint8_t *px = pattern_pixels(w, h);
    size_t raw_len2 = (1 + w * 4) * h;
    uint8_t *raw2 = calloc(1, raw_len2);
    for (uint32_t y = 0; y < h; y++)
        memcpy(raw2 + y * (1 + w * 4) + 1,
               px + (size_t)y * w * 4, w * 4);
    size_t zlen2;
    uint8_t *z2b = zlib_of(raw2, raw_len2, &zlen2);
    free(raw2);

    size_t cap2 = 0, len2 = 0;
    uint8_t *built = NULL;
    static const uint8_t sig2[8] = {0x89, 0x50, 0x4e, 0x47,
                                    0x0d, 0x0a, 0x1a, 0x0a};
    pg_chunk(&built, &len2, &cap2, "xxxx", sig2, 0);
    memcpy(built, sig2, 8);
    len2 = 8;
    uint8_t ihdr2[13];
    pg_be32(ihdr2, w);
    pg_be32(ihdr2 + 4, h);
    ihdr2[8] = 8; ihdr2[9] = 6; ihdr2[10] = 0; ihdr2[11] = 0; ihdr2[12] = 0;
    pg_chunk(&built, &len2, &cap2, "IHDR", ihdr2, 13);
    pg_chunk(&built, &len2, &cap2, "tEXt",
             (const uint8_t *)"x", 1);
    pg_chunk(&built, &len2, &cap2, "IDAT", z2b, zlen2);
    pg_chunk(&built, &len2, &cap2, "IEND", NULL, 0);
    free(z2b);
    s = pngs_new(on_row, NULL, NULL);
    CHECK(pngs_feed(s, built, len2) == PNGS_FORMAT);
    pngs_close(s);
    free(built);
    free(px);
}

static void test_iend_nonempty(void) {
    uint32_t w = 2, h = 2;
    uint8_t *px = pattern_pixels(w, h);
    size_t raw_len = (1 + w * 4) * h;
    uint8_t *raw = calloc(1, raw_len);
    size_t zlen;
    uint8_t *z = zlib_of(raw, raw_len, &zlen);

    size_t cap = 0, len = 0;
    uint8_t *out = NULL;
    static const uint8_t sig[8] = {0x89, 0x50, 0x4e, 0x47,
                                   0x0d, 0x0a, 0x1a, 0x0a};
    pg_chunk(&out, &len, &cap, "xxxx", sig, 0);
    memcpy(out, sig, 8);
    len = 8;
    uint8_t ihdr[13];
    pg_be32(ihdr, w);
    pg_be32(ihdr + 4, h);
    ihdr[8] = 8; ihdr[9] = 6; ihdr[10] = 0; ihdr[11] = 0; ihdr[12] = 0;
    pg_chunk(&out, &len, &cap, "IHDR", ihdr, 13);
    pg_chunk(&out, &len, &cap, "IDAT", z, zlen);
    pg_chunk(&out, &len, &cap, "IEND", (const uint8_t *)"x", 1);
    pngs_session *s = pngs_new(on_row, NULL, NULL);
    CHECK(pngs_feed(s, out, len) == PNGS_FORMAT);
    pngs_close(s);
    free(out);
    free(z);
    free(raw);
    free(px);
}

static int abort_row(uint32_t y, const uint8_t *rgba, void *user) {
    (void)y; (void)rgba;
    int *left = user;
    if ((*left)-- == 0)
        return 1;
    return 0;
}

static void test_callback_abort(void) {
    uint32_t w = 4, h = 10;
    uint8_t *px = pattern_pixels(w, h);
    size_t len;
    uint8_t *png = pg_build(px, w, h, 33, &len);
    int left = 3;
    pngs_session *s = pngs_new(abort_row, &left, NULL);
    CHECK(pngs_feed(s, png, len) == PNGS_ABORTED);
    pngs_close(s);
    free(png);
    free(px);
}

static void test_interleaved_sessions(void) {
    uint32_t w = 6, h = 8;
    uint8_t *pxA = pattern_pixels(w, h);
    uint8_t *pxB = pattern_pixels(w, h);
    size_t lenA, lenB;
    uint8_t *pngA = pg_build(pxA, w, h, 29, &lenA);
    uint8_t *pngB = pg_build(pxB, w, h, 31, &lenB);
    pngB[10] ^= 0xff; /* corrupt IHDR data -> CRC failure */

    collector cA = {w, h, pxA, 0, 0, 1, 1, 0};
    pngs_session *A = pngs_new(on_row, &cA, NULL);
    pngs_session *B = pngs_new(on_row, NULL, NULL);

    size_t offA = 0, offB = 0;
    int b_dead = 0;
    while (offA < lenA || offB < lenB) {
        if (offA < lenA) {
            size_t n = lenA - offA;
            if (n > 23) n = 23;
            pngs_status st = pngs_feed(A, pngA + offA, n);
            CHECK(st == PNGS_OK || st == PNGS_DONE);
            offA += n;
        }
        if (offB < lenB) {
            size_t n = lenB - offB;
            if (n > 17) n = 17;
            pngs_status st = pngs_feed(B, pngB + offB, n);
            if (st == PNGS_FORMAT)
                b_dead = 1;
            offB += n;
        }
    }
    CHECK(b_dead);
    CHECK(pngs_finish(A) == PNGS_DONE);
    CHECK(cA.rows == h && cA.pixels_ok);

    /* A brand new session still works after B failed. */
    collector cC = {w, h, pxA, 0, 0, 1, 1, 0};
    pngs_session *C = pngs_new(on_row, &cC, NULL);
    CHECK(feed_fixed(C, pngA, lenA, 11, &cC) == PNGS_DONE);
    CHECK(pngs_finish(C) == PNGS_DONE);
    CHECK(cC.rows == h && cC.pixels_ok);
    pngs_close(A);
    pngs_close(B);
    pngs_close(C);
    free(pngA);
    free(pngB);
    free(pxA);
    free(pxB);
}

static void test_1x1(void) {
    uint8_t px[4] = {1, 2, 3, 4};
    size_t len;
    uint8_t *png = pg_build(px, 1, 1, 0, &len);
    collector c = {1, 1, px, 0, 0, 1, 1, 0};
    pngs_session *s = pngs_new(on_row, &c, NULL);
    CHECK(pngs_feed(s, png, len) == PNGS_DONE);
    CHECK(pngs_finish(s) == PNGS_DONE);
    CHECK(c.rows == 1 && c.pixels_ok);
    pngs_close(s);
    free(png);
}

int main(void) {
    test_basic_various_frags();
    test_all_filters_and_split_idats();
    test_incremental_delivery_and_no_replay();
    test_one_feed_spans_chunks();
    test_zero_length_idats();
    test_bad_signature();
    test_bad_crc_keeps_earlier_rows();
    test_bad_ihdr_crc();
    test_truncation_points();
    test_trailing_bytes();
    test_illegal_filter();
    test_zlib_too_few_rows();
    test_bytes_after_zlib_stream();
    test_corrupt_zlib_payload();
    test_truncated_zlib_stream();
    test_bad_dimensions_and_order();
    test_iend_nonempty();
    test_callback_abort();
    test_interleaved_sessions();
    test_1x1();

    printf("%d checks, %d failures\n", checks, failures);
    return failures ? 1 : 0;
}
