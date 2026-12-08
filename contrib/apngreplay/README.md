# apngreplay — diagnostic replay for partially damaged APNG records

`apng_replay.py` is a diagnostic-station tool that extracts usable canvas
content from APNG records whose frame data is partially damaged.  It
replays the record described by a trusted companion *frame directory* and
answers queries of the form **(frame number, rectangle)**:

* per pixel: the exact composed color (quantized to RGBA8 only at output
  time) or the status `"unknown"`;
* per query: every frame in `[1, N]` (N = the queried frame) that has been
  **verified bad** by actually decoding its compressed data — including
  bad frames whose pixels were later fully covered or whose influence was
  erased by a `PREVIOUS` disposal.

Decoding faults never stop the service: a bad frame only poisons the
pixels that depend on it, and queries independent of bad frames are
delivered normally.  A fully healthy record yields complete colors under
exactly the same composition rules.

## Scope

* linear RGBA8 only (8-bit RGBA, composed directly in linear space, no
  gamma handling);
* blend ops: `SOURCE`, `OVER` (APNG semantics, non-premultiplied);
* dispose ops: `NONE`, `BACKGROUND`, `PREVIOUS`.

## Inputs

### Frame directory (JSON, trusted)

```json
{
  "canvas": {"width": 320, "height": 200},
  "frames": [
    {"offset": 1234, "length": 567,
     "x": 0, "y": 0, "width": 320, "height": 200,
     "blend": "SOURCE", "dispose": "NONE"}
  ]
}
```

* `offset`/`length`: the frame's compressed data interval inside the APNG
  file (byte range `[offset, offset+length)`);
* `x`/`y`/`width`/`height`: the frame's rectangle on the canvas;
* frames appear in playback order and are numbered from 1.

### Compressed data interval

A sequence of PNG data chunks, each stored as
`length(4, BE) | type(4) | data | CRC32(4, over type+data)`:

* image data is the concatenation of `IDAT` payloads and `fdAT` payloads
  (the 4-byte `fdAT` sequence number is stripped); other chunk types are
  ignored but their CRC is still verified;
* the concatenated payload is one zlib stream holding `height` scanlines
  of `1 + width*4` bytes: one PNG filter byte (filters 0–4) followed by
  RGBA8 samples.

A frame is **verified bad** when its interval is truncated, a chunk CRC
mismatches, the zlib stream fails to inflate or is incomplete, the
decompressed size is wrong, or a scanline filter is invalid.  All source
pixels of a bad frame are unknown.

## Semantics

* The canvas starts as transparent black.
* Composition uses exact rational arithmetic in linear space; the
  known/unknown determination is made on the exact values, **before**
  quantization.  Quantization to RGBA8 happens only at output time,
  rounding to nearest with halves rounded up.
* A composed pixel with alpha 0 is reported as `(0,0,0,0)`; invisible RGB
  from the input is never propagated.
* Unknown propagation:
  * an unknown source pixel makes the covered pixel unknown (both
    `SOURCE` and `OVER`);
  * a known, fully opaque `OVER` source determines the pixel even over an
    unknown background;
  * a known, partially transparent `OVER` source over an unknown
    background stays unknown.
* Disposal comes from the trusted directory and applies even to bad
  frames: `BACKGROUND` resets the frame area to (known) transparent
  black; `PREVIOUS` restores the area to its state before the frame — so
  after a bad `PREVIOUS` frame, later frames are composited over the
  pre-bad-frame canvas.
* A query at frame N sees the canvas after frame N has been blended,
  before frame N's own disposal is applied.

## Usage

```
apng_replay.py RECORD.apng DIRECTORY.json
    [--query "FRAME X Y WIDTH HEIGHT"]...
    [--queries FILE]        # one query per line; '-' reads stdin
    [--verify-all]          # decode every frame and list all bad ones
    [--pretty]
```

With no `--query`/`--queries`, queries are read from stdin (one per line,
`#` starts a comment).  Output is a JSON array, one entry per query:

```json
{
  "frame": 3,
  "rect": {"x": 0, "y": 0, "width": 2, "height": 1},
  "bad_frames": [2],
  "pixels": [[[127, 0, 128, 255], "unknown"]]
}
```

`pixels` is row-major; each cell is either `[r,g,b,a]` or the string
`"unknown"`.  Rectangles are clipped to the canvas (`rect` reports the
effective rectangle); unservable queries yield
`{"query": {...}, "error": "..."}` without affecting the others.

## Tests

```
python3 tests/test_replay.py
```
