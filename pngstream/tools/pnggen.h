/*
 * pnggen.h - tiny PNG writer for tests.  Produces a non-interlaced
 * RGBA8 PNG made of one IHDR, a run of IDATs and one IEND, with full
 * control over IDAT splitting.  Deliberately independent of libpng so
 * tests can also synthesize deliberate corruptions.
 */
#ifndef PNGGEN_H
#define PNGGEN_H

#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <zlib.h>

static uint32_t pg_be32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)(v >> 24);
    p[1] = (uint8_t)(v >> 16);
    p[2] = (uint8_t)(v >> 8);
    p[3] = (uint8_t)v;
    return v;
}

static void pg_chunk(uint8_t **out, size_t *len, size_t *cap,
                     const char type[4], const uint8_t *data, size_t n) {
    size_t need = *len + 12 + n;
    if (need > *cap) {
        while (need > *cap)
            *cap = *cap ? *cap * 2 : 4096;
        *out = realloc(*out, *cap);
    }
    uint8_t *p = *out + *len;
    pg_be32(p, (uint32_t)n);
    memcpy(p + 4, type, 4);
    if (n)
        memcpy(p + 8, data, n);
    uLong c = crc32(0L, Z_NULL, 0);
    c = crc32(c, (const Bytef *)(p + 4), (uInt)(4 + n));
    pg_be32(p + 8 + n, (uint32_t)c);
    *len += 12 + n;
}

/*
 * Build a PNG.  rows is height * width * 4 RGBA bytes.
 * idat_cap > 0 splits the zlib stream across multiple IDATs of at most
 * that many compressed bytes each.  Returns malloc'd buffer (caller
 * frees) and stores length in *out_len.
 */
static uint8_t *pg_build(const uint8_t *rgba, uint32_t width,
                         uint32_t height, size_t idat_cap,
                         size_t *out_len) {
    size_t raw = (size_t)(1 + width * 4) * height;
    uint8_t *rawbuf = malloc(raw);
    for (uint32_t y = 0; y < height; y++) {
        rawbuf[y * (1 + width * 4)] = 0; /* filter None */
        memcpy(rawbuf + y * (1 + width * 4) + 1,
               rgba + (size_t)y * width * 4, (size_t)width * 4);
    }
    uLong clen = compressBound((uLong)raw);
    uint8_t *zbuf = malloc(clen);
    if (compress2(zbuf, &clen, rawbuf, (uLong)raw, Z_BEST_SPEED) != Z_OK)
        abort();
    free(rawbuf);

    size_t cap = 0, len = 0;
    uint8_t *out = NULL;
    static const uint8_t sig[8] = {0x89, 0x50, 0x4e, 0x47,
                                   0x0d, 0x0a, 0x1a, 0x0a};
    pg_chunk(&out, &len, &cap, "xxxx", sig, 0); /* placeholder overwritten */
    memcpy(out, sig, 8);
    len = 8;

    uint8_t ihdr[13];
    pg_be32(ihdr, width);
    pg_be32(ihdr + 4, height);
    ihdr[8] = 8;  /* bit depth */
    ihdr[9] = 6;  /* RGBA */
    ihdr[10] = 0; /* compression */
    ihdr[11] = 0; /* filter */
    ihdr[12] = 0; /* no interlace */
    pg_chunk(&out, &len, &cap, "IHDR", ihdr, 13);

    size_t off = 0;
    if (idat_cap == 0)
        idat_cap = clen;
    while (off < clen) {
        size_t n = clen - off;
        if (n > idat_cap)
            n = idat_cap;
        pg_chunk(&out, &len, &cap, "IDAT", zbuf + off, n);
        off += n;
    }
    free(zbuf);
    pg_chunk(&out, &len, &cap, "IEND", NULL, 0);
    *out_len = len;
    return out;
}

/* Find a chunk by type; returns offset of its length field, or 0. */
static size_t pg_find(const uint8_t *png, size_t len, const char type[4]) {
    size_t pos = 8;
    while (pos + 8 <= len) {
        uint32_t n = ((uint32_t)png[pos] << 24) | ((uint32_t)png[pos + 1] << 16) |
                     ((uint32_t)png[pos + 2] << 8) | png[pos + 3];
        if (memcmp(png + pos + 4, type, 4) == 0)
            return pos;
        pos += 12 + n;
    }
    return 0;
}

#endif /* PNGGEN_H */
