#!/usr/bin/env python3
"""Diagnostic replay for partially damaged APNG records.

Given an APNG file and a trusted companion *frame directory*, this tool
replays the record and answers queries of the form (frame number, rectangle).
For every pixel of the requested rectangle it reports either the exact
composed color (quantized to RGBA8 only at output time) or the status
"unknown".  It also reports every frame in [1, N] that has been *verified*
as bad by actually decoding its compressed data.

Scope (by design):
  * linear RGBA8 only (8-bit RGBA, composed directly in linear space,
    no gamma conversion),
  * blend ops: SOURCE, OVER (APNG semantics, non-premultiplied),
  * dispose ops: NONE, BACKGROUND, PREVIOUS.

Frame directory (JSON, trusted):

  {
    "canvas": {"width": W, "height": H},
    "frames": [
      {
        "offset":  O,            # byte offset of the frame's compressed
        "length":  L,            #   data interval inside the APNG file
        "x": X, "y": Y,          # position of the frame on the canvas
        "width": W, "height": H, # size of the frame
        "blend":   "SOURCE" | "OVER",
        "dispose": "NONE" | "BACKGROUND" | "PREVIOUS"
      },
      ...                        # frames in playback order, 1-based
    ]
  }

Compressed data interval: a sequence of PNG data chunks, each stored as
length(4, BE) | type(4) | data | CRC32(4, over type+data).  Image data is
the concatenation of IDAT payloads and fdAT payloads (the 4-byte fdAT
sequence number is stripped); other chunk types are ignored but their CRC
is still verified.  The concatenated payload is a zlib stream holding
`height` scanlines of `1 + width*4` bytes (one PNG filter byte followed by
RGBA8 samples, PNG filters 0..4).  A frame is verified *bad* when its
interval is truncated, a chunk CRC mismatches, the zlib stream fails or is
incomplete, the decompressed size is wrong, or a scanline filter is
invalid.  All source pixels of a bad frame are unknown.

Semantics:
  * The canvas starts as transparent black.
  * Composition uses exact linear arithmetic (rational numbers); the
    known/unknown determination is made on the exact values, before
    quantization.  Quantization to RGBA8 happens only at output time,
    rounding to nearest with halves rounded up.
  * A composed pixel with alpha == 0 is reported as (0,0,0,0); invisible
    RGB from the input is never propagated to the output.
  * Unknown propagation: an unknown source pixel makes the result unknown
    (SOURCE replaces, OVER blends with an unknown factor).  A known,
    fully opaque OVER source determines the pixel even over an unknown
    background; a known, partially transparent OVER source over an
    unknown background stays unknown.
  * Disposal comes from the trusted directory and applies even to bad
    frames: BACKGROUND resets the frame area to (known) transparent
    black, PREVIOUS restores the area to its state before the frame.
  * A bad frame is listed in the bad-frame list of every query whose
    frame number is >= the bad frame's number, even if its pixels were
    later fully covered or its influence was erased by PREVIOUS.
  * Decoding faults never stop the service: queries that do not depend
    on bad frames are answered normally, and a fully healthy record
    yields complete colors under the same composition rules.

Usage:
  apng_replay.py RECORD.apng DIRECTORY.json
      [--query "FRAME X Y WIDTH HEIGHT"]...
      [--queries FILE]        # one query per line; '-' reads stdin
      [--verify-all]          # also decode every frame and list bad ones
      [--pretty]

Output: a JSON array with one entry per query:
  {"frame": N, "rect": {"x","y","width","height"},
   "bad_frames": [..],
   "pixels": [[[r,g,b,a], "unknown", ...], ...]}   # row-major
or, for a query that cannot be served:
  {"query": {...}, "error": "message"}
"""

import argparse
import json
import struct
import sys
import zlib
from fractions import Fraction

# --------------------------------------------------------------------------
# Frame payload decoding
# --------------------------------------------------------------------------


class FrameDecodeError(Exception):
    """A frame's compressed data failed verification or decoding."""


def extract_image_stream(seg):
    """Parse a sequence of PNG chunks, verifying every CRC.

    Returns the concatenated image-data payload (IDAT data plus fdAT data
    with sequence numbers stripped).
    """
    out = bytearray()
    pos, n = 0, len(seg)
    while pos < n:
        if n - pos < 8:
            raise FrameDecodeError("truncated chunk header")
        (length,) = struct.unpack_from(">I", seg, pos)
        ctype = bytes(seg[pos + 4:pos + 8])
        pos += 8
        if length > n - pos:
            raise FrameDecodeError("truncated chunk data")
        data = bytes(seg[pos:pos + length])
        pos += length
        if n - pos < 4:
            raise FrameDecodeError("truncated chunk CRC")
        (crc,) = struct.unpack_from(">I", seg, pos)
        pos += 4
        if (zlib.crc32(ctype + data) & 0xFFFFFFFF) != crc:
            raise FrameDecodeError("chunk CRC mismatch")
        if ctype == b"IDAT":
            out += data
        elif ctype == b"fdAT":
            if length < 4:
                raise FrameDecodeError("fdAT chunk too short")
            out += data[4:]
        # Other chunk types: CRC verified above, payload ignored.
    return bytes(out)


def inflate(stream):
    """Inflate a complete zlib stream, rejecting truncation and junk."""
    decomp = zlib.decompressobj()
    try:
        data = decomp.decompress(stream) + decomp.flush()
    except zlib.error as exc:
        raise FrameDecodeError("zlib inflate failed: %s" % exc)
    if not decomp.eof:
        raise FrameDecodeError("truncated zlib stream")
    if decomp.unused_data:
        raise FrameDecodeError("trailing bytes after zlib stream")
    return data


def unfilter(raw, width, height):
    """Reverse PNG scanline filtering for 8-bit RGBA (bpp = 4)."""
    stride = width * 4
    expect = height * (stride + 1)
    if len(raw) != expect:
        raise FrameDecodeError(
            "decompressed size mismatch (%d bytes, expected %d)"
            % (len(raw), expect))
    out = bytearray(height * stride)
    prev = bytearray(stride)
    for y in range(height):
        base = y * (stride + 1)
        ftype = raw[base]
        row = bytearray(raw[base + 1:base + 1 + stride])
        if ftype == 0:  # None
            pass
        elif ftype == 1:  # Sub
            for i in range(4, stride):
                row[i] = (row[i] + row[i - 4]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                a = row[i - 4] if i >= 4 else 0
                row[i] = (row[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = row[i - 4] if i >= 4 else 0
                b = prev[i]
                c = prev[i - 4] if i >= 4 else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 0xFF
        else:
            raise FrameDecodeError("unknown PNG filter %d" % ftype)
        out[y * stride:(y + 1) * stride] = row
        prev = row
    return bytes(out)


def decode_frame(blob, fmeta):
    """Decode one frame's compressed data interval to RGBA8 bytes.

    Raises FrameDecodeError if the data is truncated, fails CRC, fails
    to inflate, or is otherwise undecodable.
    """
    off, length = fmeta["offset"], fmeta["length"]
    if off < 0 or length < 0 or off + length > len(blob):
        raise FrameDecodeError("data interval outside the file")
    raw = inflate(extract_image_stream(blob[off:off + length]))
    return unfilter(raw, fmeta["width"], fmeta["height"])


# --------------------------------------------------------------------------
# Exact compositing
# --------------------------------------------------------------------------
#
# A pixel state is either None ("unknown") or a tuple (r, g, b, a) of
# exact Fractions in [0, 1].  All known/unknown decisions are made on
# these exact values, before any quantization.

_ZERO = Fraction(0)
TRANSPARENT = (_ZERO, _ZERO, _ZERO, _ZERO)

# Exact linear value of an 8-bit sample.
SAMPLE = [Fraction(i, 255) for i in range(256)]


def blend_pixel(dst, src, blend_op):
    """Compose one pixel; `dst`/`src` are pixel states (None = unknown)."""
    if src is None:
        # An unknown source pixel determines nothing: SOURCE would
        # replace the pixel with unknown data, OVER would blend with an
        # unknown factor.  Either way the result is unknown.
        return None
    if blend_op == "SOURCE":
        return src
    # OVER (APNG semantics, non-premultiplied, exact linear arithmetic).
    sr, sg, sb, sa = src
    if sa == 1:
        # Fully opaque healthy pixel: known even over an unknown base.
        return src
    if sa == 0:
        return dst
    if dst is None:
        # Partially transparent source still depends on the unknown base.
        return None
    dr, dg, db, da = dst
    inv = 1 - sa
    ao = sa + da * inv
    return (
        (sr * sa + dr * da * inv) / ao,
        (sg * sa + dg * da * inv) / ao,
        (sb * sa + db * da * inv) / ao,
        ao,
    )


def quantize(value):
    """Quantize an exact Fraction in [0,1] to RGBA8, half up."""
    num, den = value.numerator, value.denominator
    q = (num * 510 + den) // (2 * den)  # floor(v*255 + 1/2)
    return 0 if q < 0 else (255 if q > 255 else q)


def output_pixel(state):
    """Render a pixel state for output: [r,g,b,a] or the string 'unknown'."""
    if state is None:
        return "unknown"
    r, g, b, a = state
    if a == 0:
        # Exact transparent: report (0,0,0,0), never the invisible RGB.
        return [0, 0, 0, 0]
    return [quantize(r), quantize(g), quantize(b), quantize(a)]


# --------------------------------------------------------------------------
# Directory loading
# --------------------------------------------------------------------------

_BLEND_OPS = ("SOURCE", "OVER")
_DISPOSE_OPS = ("NONE", "BACKGROUND", "PREVIOUS")
_FRAME_KEYS = ("offset", "length", "x", "y", "width", "height",
               "blend", "dispose")


def load_directory(path):
    """Load and validate the trusted frame directory."""
    with open(path, "r", encoding="utf-8") as fh:
        doc = json.load(fh)
    canvas = doc["canvas"]
    cw, ch = int(canvas["width"]), int(canvas["height"])
    if cw <= 0 or ch <= 0:
        raise ValueError("directory: canvas dimensions must be positive")
    frames = []
    for idx, f in enumerate(doc["frames"], 1):
        for key in _FRAME_KEYS:
            if key not in f:
                raise ValueError("directory: frame %d missing %r" % (idx, key))
        meta = {k: int(f[k]) for k in
                ("offset", "length", "x", "y", "width", "height")}
        meta["blend"] = f["blend"]
        meta["dispose"] = f["dispose"]
        if meta["blend"] not in _BLEND_OPS:
            raise ValueError("directory: frame %d: bad blend op" % idx)
        if meta["dispose"] not in _DISPOSE_OPS:
            raise ValueError("directory: frame %d: bad dispose op" % idx)
        if meta["width"] < 0 or meta["height"] < 0:
            raise ValueError("directory: frame %d: negative size" % idx)
        frames.append(meta)
    return cw, ch, frames


# --------------------------------------------------------------------------
# Replayer
# --------------------------------------------------------------------------


class Replayer:
    """Replays one record and answers (frame, rectangle) queries."""

    def __init__(self, apng_path, directory_path):
        with open(apng_path, "rb") as fh:
            self.blob = fh.read()
        self.canvas_w, self.canvas_h, self.frames = \
            load_directory(directory_path)
        self._decoded = {}  # 1-based frame index -> RGBA8 bytes or None

    # -- decoding ------------------------------------------------------

    def decode(self, index):
        """Return the frame's RGBA8 pixels, or None if verified bad."""
        if index not in self._decoded:
            try:
                self._decoded[index] = decode_frame(
                    self.blob, self.frames[index - 1])
            except Exception:
                # Any decoding/verification fault: the frame is bad.
                # The fault is contained; the record keeps serving.
                self._decoded[index] = None
        return self._decoded[index]

    def bad_frames_upto(self, index):
        """Verified-bad frame numbers in [1, index] (decoding each one)."""
        return [i for i in range(1, index + 1) if self.decode(i) is None]

    # -- queries -------------------------------------------------------

    def _validate_query(self, q):
        nframes = len(self.frames)
        if not 1 <= q["frame"] <= nframes:
            return "frame %d out of range (record has %d frame%s)" % (
                q["frame"], nframes, "" if nframes == 1 else "s")
        if q["width"] < 1 or q["height"] < 1:
            return "query rectangle must have positive width and height"
        if (q["x"] >= self.canvas_w or q["y"] >= self.canvas_h
                or q["x"] + q["width"] <= 0 or q["y"] + q["height"] <= 0):
            return "query rectangle lies outside the canvas"
        return None

    def _clip(self, x, y, w, h):
        x0, y0 = max(0, x), max(0, y)
        x1 = min(self.canvas_w, x + w)
        y1 = min(self.canvas_h, y + h)
        return x0, y0, x1 - x0, y1 - y0

    def _extract(self, canvas, q):
        fidx = q["frame"]
        x0, y0, w, h = self._clip(q["x"], q["y"], q["width"], q["height"])
        rows = []
        for yy in range(y0, y0 + h):
            rows.append([output_pixel(canvas[yy][xx])
                         for xx in range(x0, x0 + w)])
        return {
            "frame": fidx,
            "rect": {"x": x0, "y": y0, "width": w, "height": h},
            "bad_frames": self.bad_frames_upto(fidx),
            "pixels": rows,
        }

    def run(self, queries):
        """Answer every query; a faulty query never stops the others."""
        results = [None] * len(queries)
        pending = []  # (frame, result slot, query)
        for slot, q in enumerate(queries):
            err = self._validate_query(q)
            if err is not None:
                results[slot] = {"query": q, "error": err}
            else:
                pending.append((q["frame"], slot, q))
        pending.sort(key=lambda item: item[0])

        canvas = [[TRANSPARENT] * self.canvas_w
                  for _ in range(self.canvas_h)]
        pi = 0
        for fidx in range(1, len(self.frames) + 1):
            if pi >= len(pending):
                break
            meta = self.frames[fidx - 1]
            fx, fy = meta["x"], meta["y"]
            fw, fh = meta["width"], meta["height"]
            # Clip the frame rectangle to the canvas (the directory is
            # trusted, but never let geometry stop the service).
            cx0, cy0, cw, ch = self._clip(fx, fy, fw, fh)

            snapshot = None
            if meta["dispose"] == "PREVIOUS" and cw > 0 and ch > 0:
                snapshot = [canvas[yy][cx0:cx0 + cw]
                            for yy in range(cy0, cy0 + ch)]

            data = self.decode(fidx)
            if cw > 0 and ch > 0:
                if data is None:
                    # Bad frame: every source pixel is unknown, so every
                    # covered canvas pixel becomes unknown.
                    for yy in range(cy0, cy0 + ch):
                        canvas[yy][cx0:cx0 + cw] = [None] * cw
                else:
                    blend_op = meta["blend"]
                    for yy in range(cy0, cy0 + ch):
                        crow = canvas[yy]
                        sbase = (yy - fy) * fw * 4
                        for xx in range(cx0, cx0 + cw):
                            o = sbase + (xx - fx) * 4
                            src = (SAMPLE[data[o]], SAMPLE[data[o + 1]],
                                   SAMPLE[data[o + 2]], SAMPLE[data[o + 3]])
                            crow[xx] = blend_pixel(crow[xx], src, blend_op)

            # The canvas now shows frame fidx: answer its queries before
            # applying the frame's disposal.
            while pi < len(pending) and pending[pi][0] == fidx:
                _, slot, q = pending[pi]
                try:
                    results[slot] = self._extract(canvas, q)
                except Exception as exc:  # contain per-query faults
                    results[slot] = {"query": q, "error": str(exc)}
                pi += 1

            dispose = meta["dispose"]
            if dispose == "BACKGROUND" and cw > 0 and ch > 0:
                for yy in range(cy0, cy0 + ch):
                    canvas[yy][cx0:cx0 + cw] = [TRANSPARENT] * cw
            elif dispose == "PREVIOUS" and snapshot is not None:
                for k, yy in enumerate(range(cy0, cy0 + ch)):
                    canvas[yy][cx0:cx0 + cw] = snapshot[k]

        return results


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def parse_query(text):
    parts = text.replace(",", " ").split()
    if len(parts) != 5:
        raise ValueError(
            "query %r: expected 'FRAME X Y WIDTH HEIGHT'" % text)
    frame, x, y, w, h = (int(p) for p in parts)
    return {"frame": frame, "x": x, "y": y, "width": w, "height": h}


def read_queries(path):
    fh = sys.stdin if path == "-" else open(path, "r", encoding="utf-8")
    queries = []
    try:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                queries.append(parse_query(line))
            except ValueError as exc:
                queries.append({"error": "line %d: %s" % (lineno, exc)})
    finally:
        if fh is not sys.stdin:
            fh.close()
    return queries


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Diagnostic replay of partially damaged APNG records.")
    parser.add_argument("apng", help="the APNG record")
    parser.add_argument("directory", help="the trusted frame directory (JSON)")
    parser.add_argument("--query", action="append", default=[],
                        metavar="'FRAME X Y WIDTH HEIGHT'",
                        help="one query; may be repeated")
    parser.add_argument("--queries", metavar="FILE",
                        help="file with one query per line ('-' for stdin)")
    parser.add_argument("--verify-all", action="store_true",
                        help="decode every frame and report all bad ones")
    parser.add_argument("--pretty", action="store_true",
                        help="pretty-print the JSON output")
    args = parser.parse_args(argv)

    queries = []
    for text in args.query:
        try:
            queries.append(parse_query(text))
        except ValueError as exc:
            queries.append({"error": str(exc)})
    if args.queries:
        queries.extend(read_queries(args.queries))
    if not queries and not args.verify_all and not sys.stdin.isatty():
        queries.extend(read_queries("-"))

    replayer = Replayer(args.apng, args.directory)

    output = []
    if args.verify_all:
        output.append({
            "verify_all": {
                "frames": len(replayer.frames),
                "bad_frames": replayer.bad_frames_upto(len(replayer.frames)),
            }
        })

    valid, invalid = [], []
    for q in queries:
        (invalid if "error" in q else valid).append(q)
    results = replayer.run(valid)
    # Re-interleave, preserving the original query order.
    it = iter(results)
    for q in queries:
        if "error" in q:
            output.append({"query": q, "error": q["error"]})
        else:
            output.append(next(it))

    json.dump(output, sys.stdout, indent=2 if args.pretty else None)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
