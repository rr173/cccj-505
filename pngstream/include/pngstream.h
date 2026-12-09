/*
 * pngstream.h - Streaming PNG upload sessions.
 *
 * A session is fed arbitrary byte fragments of one non-interlaced RGBA8
 * PNG (signature, one IHDR, a run of IDAT chunks, one IEND).  Bytes are
 * accepted only as whole chunks whose CRC has verified; every complete
 * scanline that can be reconstructed from *accepted* IDAT data is
 * delivered, in image order, through the row callback before pngs_feed()
 * returns.  A chunk whose CRC or other currently-decidable format check
 * fails contributes no rows: rows already delivered from earlier good
 * chunks stay delivered and are never replayed.
 *
 * Session objects hold no global state and independent sessions may be
 * interleaved freely from the same process (one session per thread, or
 * pump them cooperatively).
 */
#ifndef PNGSTREAM_H
#define PNGSTREAM_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Lifecycle state of a session. */
typedef enum pngs_status {
    PNGS_OK = 0,        /* More bytes (or end-of-input) are expected. */
    PNGS_DONE = 1,      /* IEND accepted; waiting for input to end. */
    PNGS_FORMAT = 2,    /* A format/CRC error made the image invalid. */
    PNGS_NOMEM = 3,     /* Memory allocation failure. */
    PNGS_IO = 4,        /* Local I/O failure while spooling a chunk. */
    PNGS_ABORTED = 5    /* The row callback returned non-zero. */
} pngs_status;

typedef struct pngs_session pngs_session;

/*
 * Called for every delivered row, in image order.
 *  y      zero-based row number
 *  rgba   width * 4 untransformed RGBA8 samples; valid for the call only
 *  user   pointer given to pngs_new()
 * Return 0 to continue, non-zero to abort the upload (PNGS_ABORTED).
 */
typedef int (*pngs_row_cb)(uint32_t y, const uint8_t *rgba, void *user);

/*
 * Create a session.  spool_dir holds the (immediately unlinked) spool
 * files used while an IDAT chunk is in flight; NULL selects $TMPDIR or
 * /tmp.  The row callback must not be NULL.
 * Returns NULL only on allocation failure.
 */
pngs_session *pngs_new(pngs_row_cb cb, void *user, const char *spool_dir);

/*
 * Feed len bytes.  The data may be split at any byte boundary and one
 * call may span several chunks.  All rows made deliverable by this call
 * (i.e. backed by chunks whose CRC verified inside this call) have been
 * emitted through the callback before this returns.
 * After an error every subsequent call returns the same error status.
 */
pngs_status pngs_feed(pngs_session *s, const uint8_t *data, size_t len);

/*
 * Signal end of input.  Reports PNGS_DONE exactly when a complete
 * PNG was received ending on the IEND CRC with no trailing bytes and
 * the zlib stream produced exactly width*height rows and ended cleanly.
 */
pngs_status pngs_finish(pngs_session *s);

/* Human-readable description of the current status / last error. */
const char *pngs_error(const pngs_session *s);

/* Free the session and any spool storage.  Safe after any status. */
void pngs_close(pngs_session *s);

#ifdef __cplusplus
}
#endif

#endif /* PNGSTREAM_H */
