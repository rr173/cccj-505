/*
 * verify_large.c - verify a redacted RGBA8 output against the gen_large
 * pixel formula and a set of rectangles (x y w h, repeated).
 * Also enforces: only IHDR/IDAT/IEND chunks, non-interlaced RGBA8,
 * given dimensions.
 */
#include <png.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct { uint32_t x, y, w, h; } rect;

static int
in_rect(uint32_t x, uint32_t y, const rect *rs, size_t n)
{
    for (size_t i = 0; i < n; i++)
        if (x >= rs[i].x && x < rs[i].x + rs[i].w &&
            y >= rs[i].y && y < rs[i].y + rs[i].h)
            return 1;
    return 0;
}

int
main(int argc, char **argv)
{
    if (argc < 4) {
        fprintf(stderr, "usage: verify_large FILE W H [RECT x y w h]...\n");
        return 2;
    }
    const char *path = argv[1];
    uint32_t W = (uint32_t)strtoul(argv[2], NULL, 10);
    uint32_t H = (uint32_t)strtoul(argv[3], NULL, 10);

    size_t cap = 8, n = 0;
    rect *rs = calloc(cap, sizeof(*rs));
    for (int i = 4; i + 3 < argc; i += 4) {
        if (n == cap) { cap *= 2; rs = realloc(rs, cap * sizeof(*rs)); }
        rs[n].x = strtoul(argv[i], NULL, 10);
        rs[n].y = strtoul(argv[i + 1], NULL, 10);
        rs[n].w = strtoul(argv[i + 2], NULL, 10);
        rs[n].h = strtoul(argv[i + 3], NULL, 10);
        n++;
    }

    FILE *f = fopen(path, "rb");
    if (!f) { perror("open"); return 2; }
    png_structp p = png_create_read_struct(PNG_LIBPNG_VER_STRING, 0, 0, 0);
    png_infop info = png_create_info_struct(p);
    if (setjmp(png_jmpbuf(p))) { fprintf(stderr, "png error\n"); return 2; }
    png_init_io(p, f);
    png_read_info(p, info);

    if (png_get_image_width(p, info) != W ||
        png_get_image_height(p, info) != H ||
        png_get_bit_depth(p, info) != 8 ||
        png_get_color_type(p, info) != PNG_COLOR_TYPE_RGB_ALPHA ||
        png_get_interlace_type(p, info) != PNG_INTERLACE_NONE) {
        fprintf(stderr, "bad IHDR\n");
        return 1;
    }
    png_read_update_info(p, info);

    unsigned char *row = malloc((size_t)W * 4u);
    unsigned long long bad = 0, black_px = 0, kept_px = 0;
    for (uint32_t y = 0; y < H; y++) {
        png_read_row(p, row, NULL);
        for (uint32_t x = 0; x < W; x++) {
            unsigned char *px = row + (size_t)x * 4u;
            if (in_rect(x, y, rs, n)) {
                if (!(px[0] == 0 && px[1] == 0 && px[2] == 0 &&
                      px[3] == 255))
                    bad++;
                else
                    black_px++;
            } else {
                unsigned char e[4] = {
                    (unsigned char)((x * 7 + y * 3) & 255),
                    (unsigned char)((x * 5 + y * 11) & 255),
                    (unsigned char)((x ^ y) & 255),
                    (unsigned char)((x + y * 2) & 255)
                };
                if (memcmp(px, e, 4) != 0)
                    bad++;
                else
                    kept_px++;
            }
        }
    }
    png_read_end(p, NULL);
    png_destroy_read_struct(&p, &info, NULL);
    free(row);
    free(rs);
    fclose(f);

    /* Independent chunk check: exactly IHDR, one or more IDAT, IEND. */
    f = fopen(path, "rb");
    fseek(f, 0, SEEK_END);
    long sz = ftell(f);
    rewind(f);
    unsigned char *all = malloc((size_t)sz);
    if (fread(all, 1, (size_t)sz, f) != (size_t)sz) { fprintf(stderr, "read\n"); return 2; }
    fclose(f);
    int ok_chunks = 1;
    long pos = 8;
    int stage = 0;       /* 0:IHDR 1:IDAT(s) 2:IEND */
    int nidat = 0;
    while (pos + 8 <= sz) {
        uint32_t len;
        memcpy(&len, all + pos, 4);
        len = ((len >> 24) & 0xff) | ((len << 24) & 0xff) |
              (((len >> 8) & 0xff) << 16) | (((len >> 16) & 0xff) << 8);
        char name[5] = {0};
        memcpy(name, all + pos + 4, 4);
        if (stage == 0) {
            if (strcmp(name, "IHDR") != 0) { ok_chunks = 0; break; }
            stage = 1;
        } else if (stage == 1) {
            if (strcmp(name, "IDAT") == 0)
                nidat++;
            else if (strcmp(name, "IEND") == 0)
                stage = 2;
            else { ok_chunks = 0; break; }
        } else {
            ok_chunks = 0; break;   /* anything after IEND */
        }
        pos += 12 + (long)len;
    }
    if (stage != 2 || nidat < 1 || pos != sz)
        ok_chunks = 0;
    free(all);

    printf("black=%llu kept=%llu bad=%llu chunks_ok=%d\n",
           black_px, kept_px, bad, ok_chunks);
    return (bad == 0 && ok_chunks) ? 0 : 1;
}
