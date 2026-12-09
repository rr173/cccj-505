# pngstream — chunk-verified streaming PNG upload sessions

`pngstream` accepts a non-interlaced RGBA8 PNG through arbitrarily split
byte fragments and delivers preview scanlines **only from IDAT chunks
whose CRC has already verified**. It is designed for upload pipelines
where the transport pauses inside a chunk: no row backed by not-yet-
accepted bytes is ever shown, and rows from earlier good chunks are
never replayed.

## Guarantees

- **Chunk-level acceptance.** Bytes are buffered per chunk while its CRC
  is accumulated. A row becomes visible only after the whole chunk's CRC
  matches, so a feed that stops before the final four CRC bytes yields
  zero preview rows for that chunk.
- **Ordering, no duplication.** Every complete row reconstructible from
  accepted IDAT data is delivered once, in image order, by the time the
  `pngs_feed()` call that made it possible returns. Rows straddling chunk
  boundaries wait until the bytes that complete them are themselves in a
  verified chunk. One feed may span many chunks.
- **Failure isolation.** A CRC or currently-decidable format failure
  rejects that chunk's contribution; rows already delivered from earlier
  good chunks stay delivered and are never resent. The error is sticky
  for that session; other sessions and new sessions are unaffected.
- **Bounded memory independent of chunk size.** Incoming IDAT data is
  spooled to an immediately-unlinked temporary file instead of being held
  in RAM. After CRC verification it is streamed back through zlib and the
  PNG row filters in fixed 64 KiB buffers with three scanlines. Resident
  memory stays at a few MiB even for a >100 MiB single IDAT.
- **Strict format checks.** Bad signature, illegal chunk length/order,
  CRC mismatch, illegal filter byte, structural truncation, and a zlib
  stream that does not end cleanly while yielding exactly `width*height`
  rows are all reported as `PNGS_FORMAT`. After IEND only end-of-input is
  accepted; any trailing byte fails the image.

## API

```c
#include "pngstream.h"

pngs_session *pngs_new(pngs_row_cb cb, void *user, const char *spool_dir);
pngs_status   pngs_feed(pngs_session *s, const uint8_t *data, size_t len);
pngs_status   pngs_finish(pngs_session *s);
const char   *pngs_error(const pngs_session *s);
void          pngs_close(pngs_session *s);
```

The row callback receives the zero-based row number and the
untransformed RGBA8 samples for that row; the buffer is valid only for
the duration of the call. `spool_dir` may be NULL to use `$TMPDIR` or
`/tmp`. Sessions carry no global state and may be interleaved in one
process (one session per thread, or pumped cooperatively).

Status values: `PNGS_OK` (more input expected), `PNGS_DONE` (IEND
accepted, awaiting end-of-input), `PNGS_FORMAT`, `PNGS_NOMEM`,
`PNGS_IO`, `PNGS_ABORTED` (callback returned non-zero).

## Why spool to disk?

The upload budget is 64 MiB while a single legal IDAT for a
4096×8192 image can exceed 96 MiB, and no row is visible before that
chunk's CRC verifies. Holding the chunk in memory to speculatively
inflate it would blow the budget; discarding it would make preview
impossible. Spooling the unverified bytes off-heap keeps RSS flat, and
the file is unlinked at creation so it is reclaimed automatically.

## Layout

```
include/pngstream.h     public API
src/pngstream.c         chunk state machine, spool, inflate, unfilter
tests/test_pngstream.c  unit tests (self-contained PNG generator)
tools/gen_big.c         constant-memory big-PNG producer (separate process)
tools/consume_big.c     measured streaming consumer
tools/pause_test.c      CRC-pause preview guarantee test
tools/verify_libpng.c   independent libpng cross-check of the producer
tools/rss_poll.py       external /proc-based peak RSS sampler
build.sh / Makefile     build entry points
run_rss.sh              end-to-end memory scenarios
```

## Build and test

```sh
./build.sh                 # direct gcc build (or: make)
./build/test_pngstream     # 775-check unit suite

# End-to-end memory scenarios (producer metered separately):
./run_rss.sh
```

The headline scenario builds a 4096×8192 incompressible RGBA8 image in a
single ~128 MiB IDAT and uploads it in 64 KiB fragments. The consumer's
peak RSS is ~2 MiB (self-reported VmHWM and external sampler agree),
zero rows appear before the IDAT CRC completes, all 8192 rows are
delivered on the verifying feed, and end-of-input confirms `PNGS_DONE`.
