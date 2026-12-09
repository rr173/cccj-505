/*
 * png_redact.h - Reusable entry point for publishing redacted PNG copies.
 *
 * A request consists of:
 *   - a byte source containing exactly one static PNG (possibly non-seekable,
 *     and possibly unreadable part of the way through);
 *   - a list of rectangles to cover with opaque black;
 *   - a publication path.
 *
 * On success the publication path names a newly created, same-size, static
 * RGBA8 PNG whose only chunks are IHDR, IDAT and IEND.  Every pixel inside a
 * requested rectangle is opaque black (0,0,0,255); every other pixel keeps the
 * source sample values and alpha.  Existing files at the publication path are
 * replaced atomically, and are never replaced or truncated on failure.
 *
 * The implementation streams through the input and uses a temporary backing
 * file for the assembled pixels, so even the maximum 8192x8192 RGBA8 image
 * (256 MiB of raw pixels) is processed with a small, bounded resident set.
 */

#ifndef PNG_REDACT_H
#define PNG_REDACT_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Maximum accepted image dimension, per side. */
#define PNR_MAX_DIM 8192u

/* Result codes.  On failure no file is created or replaced at the target. */
typedef enum {
    PNR_OK = 0,
    PNR_ERR_PARAM   = 1,  /* bad argument (NULL pointer, bad rectangle ...) */
    PNR_ERR_FORMAT  = 2,  /* not a supported, valid static PNG */
    PNR_ERR_IO      = 3,  /* source read failure or local filesystem failure */
    PNR_ERR_NOMEM   = 4,  /* bounded allocator / system memory exhausted */
    PNR_ERR_INTERNAL = 5
} pnr_status;

/*
 * A rectangle given by its upper-left corner (x, y) and its width/height.
 * Coordinates are measured from the upper-left corner of the image.  Every
 * rectangle must lie completely inside the image.  Zero-area rectangles are
 * rejected.  Overlapping rectangles are covered exactly once in effect.
 */
typedef struct {
    uint32_t x;
    uint32_t y;
    uint32_t w;
    uint32_t h;
} pnr_rect;

/*
 * Abstract, possibly non-seekable byte source.  The implementation calls
 * read_fn repeatedly; each call must fill the whole requested amount, return
 * 0 at end of input, or return -1 on error.  Short reads other than EOF are
 * reported as failures, so a callback should loop internally over partial
 * reads.
 */
typedef struct pnr_source pnr_source;
struct pnr_source {
    int  (*read_fn)(pnr_source *src, void *buf, size_t len);
    void *ctx;
};

/* Convenience source for an in-memory buffer (the buffer is not copied). */
pnr_source *pnr_source_from_memory(const void *data, size_t len);

/* Human-readable description of a status code. */
const char *pnr_strerror(pnr_status st);

/*
 * Redact one PNG and publish the result at publish_path.
 *
 * rects/num_rects may be NULL/0 to mean "no rectangles".  tmp_dir, when NULL,
 * uses the system default temporary directory.  The call is independent of any
 * other call; after any outcome (including a malformed input) the process can
 * immediately handle another request.
 *
 * Returns PNR_OK on success or one of the PNR_ERR_* codes.
 */
pnr_status pnr_redact_publish(pnr_source *src,
                              const pnr_rect *rects, size_t num_rects,
                              const char *publish_path,
                              const char *tmp_dir);

#ifdef __cplusplus
}
#endif

#endif /* PNG_REDACT_H */
