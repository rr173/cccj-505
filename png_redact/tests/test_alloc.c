/*
 * test_alloc.c - white-box test for the bounded libpng allocator.
 * Includes the implementation to reach the static allocator functions.
 */
#include "../src/png_redact.c"

#include <png.h>

int
main(void)
{
    alloc_state as = { 0, 0 };
    png_structp p = png_create_read_struct_2(
        PNG_LIBPNG_VER_STRING, NULL, NULL, NULL,
        &as, bounded_malloc, bounded_free);
    if (p == NULL) {
        fprintf(stderr, "cannot create png struct\n");
        return 2;
    }
    /* The png struct itself is allocated through the bounded allocator. */
    size_t baseline = as.cur;
    if (baseline == 0) {
        fprintf(stderr, "struct allocation not tracked\n");
        return 1;
    }

    /* Small allocations succeed and are accounted for. */
    void *a = png_malloc(p, 1024);
    void *b = png_malloc(p, 4096);
    if (a == NULL || b == NULL || as.cur <= baseline) {
        fprintf(stderr, "basic alloc failed\n");
        return 1;
    }
    size_t after_two = as.cur;
    if (as.peak < after_two) {
        fprintf(stderr, "peak not tracked\n");
        return 1;
    }

    /* Freeing returns the quota down to the struct baseline. */
    png_free(p, a);
    png_free(p, b);
    if (as.cur != baseline) {
        fprintf(stderr, "free did not return quota: cur=%zu base=%zu\n",
                as.cur, baseline);
        return 1;
    }

    /* An allocation beyond the cap must fail (return NULL via the _warn
     * variant) rather than handing out unbounded memory. */
    void *huge = png_malloc_warn(p, PNR_PNG_ALLOC_LIMIT + 1);
    if (huge != NULL) {
        fprintf(stderr, "cap not enforced\n");
        return 1;
    }

    /* Fill close to the cap in bounded chunks, then prove the next one
     * fails and everything still frees cleanly. */
    enum { CHUNK = 8 * 1024 * 1024 };
    void *blocks[16];
    int n = 0;
    for (int i = 0; i < 16; i++) {
        blocks[i] = png_malloc_warn(p, CHUNK);
        if (blocks[i] == NULL)
            break;
        n++;
    }
    if (as.cur > PNR_PNG_ALLOC_LIMIT) {
        fprintf(stderr, "cap exceeded: cur=%zu\n", as.cur);
        return 1;
    }
    void *one_more = png_malloc_warn(p, PNR_PNG_ALLOC_LIMIT);
    if (one_more != NULL) {
        fprintf(stderr, "expected capped failure at cur=%zu peak=%zu\n",
                as.cur, as.peak);
        return 1;
    }
    for (int i = 0; i < n; i++)
        png_free(p, blocks[i]);
    if (as.cur != baseline) {
        fprintf(stderr, "quota not drained to baseline: cur=%zu base=%zu\n",
                as.cur, baseline);
        return 1;
    }

    png_destroy_read_struct(&p, NULL, NULL);
    if (as.cur != 0) {
        fprintf(stderr, "struct quota not released: cur=%zu\n", as.cur);
        return 1;
    }
    printf("allocator test OK: peak=%zu bytes (%.1f MiB), cap=%u MiB\n",
           as.peak, as.peak / (1024.0 * 1024.0),
           PNR_PNG_ALLOC_LIMIT / (1024u * 1024u));
    return 0;
}
