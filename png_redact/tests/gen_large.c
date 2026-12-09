/*
 * gen_large.c - test fixture generator (not part of the service).
 * Generates a deterministic 8192x8192 RGBA8 PNG, Adam7 or flat, with a
 * choice of compression level so the compressed file can be tiny or large.
 */
#include <png.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int
main(int argc, char **argv)
{
    if (argc < 4) {
        fprintf(stderr, "usage: gen_large OUT INTERLACED LEVEL [size]\n");
        return 2;
    }
    const char *out = argv[1];
    int interlaced = atoi(argv[2]);
    int level = atoi(argv[3]);
    uint32_t dim = argc > 4 ? (uint32_t)strtoul(argv[4], NULL, 10) : 8192u;

    FILE *f = fopen(out, "wb");
    if (f == NULL) {
        perror("open");
        return 2;
    }
    png_structp p = png_create_write_struct(PNG_LIBPNG_VER_STRING, 0, 0, 0);
    png_infop info = png_create_info_struct(p);
    if (setjmp(png_jmpbuf(p))) {
        fprintf(stderr, "libpng error\n");
        return 2;
    }
    png_init_io(p, f);
    png_set_compression_level(p, level);
    png_set_IHDR(p, info, dim, dim, 8, PNG_COLOR_TYPE_RGB_ALPHA,
                 interlaced ? PNG_INTERLACE_ADAM7 : PNG_INTERLACE_NONE,
                 PNG_COMPRESSION_TYPE_BASE, PNG_FILTER_TYPE_BASE);
    png_write_info(p, info);

    size_t rowbytes = (size_t)dim * 4u;
    unsigned char *row = malloc(rowbytes);
    if (row == NULL)
        return 2;

    int passes = interlaced ? png_set_interlace_handling(p) : 1;

    for (int pass = 0; pass < passes; pass++) {
        for (uint32_t y = 0; y < dim; y++) {
            /* Adam7: libpng only writes the pass rows; values for skipped
             * coordinates are ignored, so filling every row is harmless. */
            for (uint32_t x = 0; x < dim; x++) {
                unsigned char *px = row + (size_t)x * 4u;
                px[0] = (unsigned char)((x * 7 + y * 3) & 255);
                px[1] = (unsigned char)((x * 5 + y * 11) & 255);
                px[2] = (unsigned char)((x ^ y) & 255);
                px[3] = (unsigned char)((x + y * 2) & 255);
            }
            png_write_row(p, row);
        }
    }
    png_write_end(p, NULL);
    png_destroy_write_struct(&p, &info);
    free(row);
    fclose(f);
    return 0;
}
