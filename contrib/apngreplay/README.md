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

## Clip export

`export_clip(apng_bytes, first, last)` carves the 1-based, both-inclusive
frame range `[first, last]` out of an APNG recording and returns a new,
self-contained APNG (as bytes) — no frame directory is needed:

* the clip plays the selected frames **exactly once** on the recording's
  unchanged canvas;
* every exported frame shows the same composed image and declares the
  same delay as the corresponding recording frame, and every frame of the
  range is kept — including frames whose image is unchanged but which
  occupy their own playback time;
* the first exported frame is a full-canvas image of the composed canvas
  at the range start, so the clip is correct even when the range opens on
  a small partial frame that depends on earlier frames, or on a temporary
  (`PREVIOUS`-disposed) overlay whose removal later reveals the base;
* later frames are encoded as minimal deltas (an `OVER` frame whose
  untouched pixels are transparent no-ops, or a `SOURCE` frame over the
  changed bounding box when a pixel becomes transparent), which keeps
  sparse local-update recordings small: a 1024×1024 recording whose 49
  selected frames are a full opaque pseudo-random base plus 48 single
  32×32-region changes exports to well under 8 MiB, even when the changed
  regions jump between opposite corners of the canvas.

The whole recording is verified before any clip is delivered — every
chunk CRC, the declared frame count versus the actual frames, the
animation sequence numbers, and every frame's compressed data, **including
frames after the selected range**.  Any defect raises
`RecordingFormatError`; an out-of-range request raises `ClipRangeError`.
No state is kept between calls, so after a failure the next valid
recording exports normally in the same process.

Supported recordings: non-interlaced RGBA8 APNGs whose default image
takes part in the animation, with pixel alpha limited to 0 or 255, blend
ops `SOURCE`/`OVER` and dispose ops `NONE`/`BACKGROUND`/`PREVIOUS`.

From the command line:

```
apng_replay.py RECORD.apng --export FIRST LAST [--output OUT.apng]
```

(`--output` defaults to standard output; the frame directory argument is
not needed in this mode.)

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
python3 tests/test_replay.py   # replay queries
python3 tests/test_export.py   # clip export
```
