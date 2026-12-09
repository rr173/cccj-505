# png_redact — streaming PNG redaction and publication

A reusable, callable entry point for a screenshot-archival service. Given a
single static PNG byte source, a list of rectangles to cover, and a
publication path, it produces a publicly distributable redacted copy.

## What it guarantees

* **Output** is a same-size, static, non-interlaced **RGBA8** PNG whose only
  chunks are **IHDR, IDAT and IEND**.
* Every pixel inside a requested rectangle is **opaque black (0,0,0,255)**.
  Overlapping rectangles simply cover their union. Every other pixel keeps
  the source's exact sample values and alpha.
* Accepted inputs are static **RGBA8** and **indexed-color** PNGs (with or
  without `tRNS`), including **Adam7-interlaced** images, up to 8192 px per
  side. Everything else (grayscale, RGB, 16-bit, animated APNG, unknown
  critical chunks, out-of-range dimensions) is explicitly rejected.
* Strict validation rejects bad signatures, truncated chunks, CRC errors,
  IDAT data that does not form one normally-terminated zlib stream yielding
  exactly the IHDR-declared pixels, missing IEND, and any trailing bytes.
* **No half-finished output is ever published.** The result is written to a
  temporary file in the publication directory, `fsync`-ed, and atomically
  `rename`-d into place. A failed request never creates or replaces the
  publication target (an existing file is left byte-for-byte intact).
* Calls are independent: after any malformed input the same process can
  immediately handle the next valid image.

## Memory model

The raw 8192×8192 RGBA raster is 256 MiB and cannot be held resident within
the 128 MiB budget. The decoder therefore streams rows through libpng and
spills the assembled raster to an unlinked temporary backing file, holding at
most one full image row (32 KiB) plus the interlace scatter row in memory.
All libpng heap allocations go through a built-in bounded allocator capped at
64 MiB. Measured peak resident size of the processing process (no
subprocesses are used) on valid 8192×8192 Adam7 inputs, including a 257 MB
uncompressed source fed through a true streaming descriptor, is about
**2.5–4.3 MiB**, far under the 128 MiB ceiling. Local temporary disk space is
used; the input generator and caller-owned input are not counted.

## API

See `include/png_redact.h`.

```c
pnr_status pnr_redact_publish(pnr_source *src,
                              const pnr_rect *rects, size_t num_rects,
                              const char *publish_path,
                              const char *tmp_dir);
```

`pnr_source` abstracts any non-seekable byte source; a read callback fills the
requested amount, returns 0 at clean EOF, or -1 on I/O error. A convenience
`pnr_source_from_memory()` is provided. `pnr_status` distinguishes parameter,
format, I/O, memory and internal errors.

## Build

```sh
make            # libpngredact.a, pnr (CLI), pnr_batch, gen_large, verify_large
```

Links against system libpng (`pkg-config libpng16`) and zlib.

## Tests

* `tests/png_fixtures.py` — dependency-free PNG fixture builder (RGBA8,
  palette depths 1/2/4/8 with/without tRNS, Adam7, and many corruptions).
* `tests/test_pnr.py` — functional/validation/atomicity suite with an
  independent PNG decoder and per-pixel expected-output comparison.
* `tests/test_sequencing.py` — in-process sequencing via `pnr_batch`:
  malformed inputs interleaved with valid ones, and byte sources that fail
  mid-stream; proves requests are isolated and failures publish nothing.
* `tests/make_asan_cases.py` + `pnr_batch` — run the whole malformed/good
  matrix in one AddressSanitizer/UBSan/LeakSanitizer process.
* `tests/test_alloc.c` — white-box proof that the bounded libpng allocator
  enforces its 64 MiB cap and returns all quota on free.
* `gen_large` / `verify_large` — build and pixel-verify 8192×8192 inputs and
  redacted outputs (flat and Adam7, compressed and uncompressed).

```sh
python3 -I tests/test_pnr.py
python3 -I tests/test_sequencing.py
# ASan:
python3 -I tests/make_asan_cases.py
ASAN_OPTIONS=detect_leaks=1 ./pnr_batch_asan tests/tmp/asan_cases.txt
# Peak RSS on a 257 MB uncompressed Adam7 source:
./pnr --fdstream --in big.png --out out.png --peakrss --rect 0,0,100,100
```
