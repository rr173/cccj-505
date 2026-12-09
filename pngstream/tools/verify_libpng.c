/*
 * verify_libpng.c - validate a PNG from stdin with the real libpng and
 * dump dimensions/format.  Independent cross-check of the generator.
 */
#include <png.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int main(void) {
    png_image img;
    memset(&img, 0, sizeof(img));
    img.version = PNG_IMAGE_VERSION;
    if (!png_image_begin_read_from_stdio(&img, stdin)) {
        fprintf(stderr, "libpng begin failed: %s\n", img.message);
        return 1;
    }
    if (img.width == 0 || img.height == 0 || img.width > 8192 ||
        img.height > 8192) {
        fprintf(stderr, "bad dimensions %ux%u\n",
                (unsigned)img.width, (unsigned)img.height);
        return 1;
    }
    img.format = PNG_FORMAT_RGBA;
    size_t rb = PNG_IMAGE_ROW_STRIDE(img);
    uint8_t *buf = malloc(rb * img.height);
    if (!buf)
        return 2;
    if (!png_image_finish_read(&img, NULL, buf, (png_size_t)rb, NULL)) {
        fprintf(stderr, "libpng finish failed: %s\n", img.message);
        return 1;
    }
    printf("libpng OK %ux%u RGBA8 first=%02x%02x%02x%02x last=%02x%02x%02x%02x\n",
           (unsigned)img.width, (unsigned)img.height,
           buf[0], buf[1], buf[2], buf[3],
           buf[(rb * img.height) - 4], buf[(rb * img.height) - 3],
           buf[(rb * img.height) - 2], buf[(rb * img.height) - 1]);
    free(buf);
    return 0;
}
