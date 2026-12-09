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

Clip export (no frame directory needed):
  export_clip(apng_bytes, first, last) carves the 1-based inclusive frame
  range [first, last] out of an APNG recording and returns a new,
  self-contained APNG (bytes) that plays the selected frames exactly once
  on the unchanged canvas, each with its original declared delay.  The
  whole recording is verified first (chunk CRCs, declared frame count,
  sequence numbers, every frame's compressed data — even frames after the
  range); any defect raises RecordingFormatError, an invalid range raises
  ClipRangeError, and no state is kept between calls.

Usage:
  apng_replay.py RECORD.apng DIRECTORY.json
      [--query "FRAME X Y WIDTH HEIGHT"]...
      [--queries FILE]        # one query per line; '-' reads stdin
      [--verify-all]          # also decode every frame and list bad ones
      [--pretty]
  apng_replay.py RECORD.apng --export FIRST LAST [--output OUT.apng]

Output: a JSON array with one entry per query:
  {"frame": N, "rect": {"x","y","width","height"},
   "bad_frames": [..],
   "pixels": [[[r,g,b,a], "unknown", ...], ...]}   # row-major
or, for a query that cannot be served:
  {"query": {...}, "error": "message"}
"""

import argparse
import json
import operator
import re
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
# APNG clip export
# --------------------------------------------------------------------------
#
# export_clip() carves a 1-based inclusive frame range out of an APNG
# recording and returns a new, self-contained APNG that plays the selected
# frames exactly once.  The recording is parsed and verified in full
# (every chunk CRC, the declared frame count, the animation sequence
# numbers, and every frame's compressed data — including frames after the
# selected range) before any clip is delivered.
#
# The exported clip contains one frame per selected recording frame.  The
# first exported frame is a full-canvas SOURCE image of the composed
# canvas at the range start, so the clip needs no earlier context: it is
# correct even when the range opens on a small partial frame or on a
# temporary (PREVIOUS-disposed) overlay.  Each subsequent exported frame
# is the minimal delta from the previously displayed canvas to the next
# one: an OVER frame whose unchanged pixels are transparent (a no-op that
# compresses to nothing), or a SOURCE frame over the bounding box when a
# changed pixel becomes transparent (OVER cannot produce transparency).
# Frames whose image is unchanged become a 1x1 transparent no-op, so every
# selected frame keeps its own declared delay.


class RecordingFormatError(Exception):
    """The recording bytes are not a valid, supported APNG recording."""


class ClipRangeError(ValueError):
    """The requested 1-based inclusive frame range is invalid."""


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# APNG fcTL field values.
_BLEND_SOURCE = 0
_BLEND_OVER = 1
_DISPOSE_NONE = 0
_DISPOSE_BACKGROUND = 1
_DISPOSE_PREVIOUS = 2

_NONZERO_RUN = re.compile(rb"[^\x00]+")

# Sanity bound on the canvas size: recordings far larger than this are
# rejected with a clear error instead of exhausting memory.
_MAX_CANVAS_PIXELS = 1 << 28


class _Frame(object):
    """One animation frame's fcTL data plus its compressed image data."""

    __slots__ = ("width", "height", "x", "y", "delay_num", "delay_den",
                 "dispose", "blend", "data")

    def __init__(self, width, height, x, y, delay_num, delay_den,
                 dispose, blend):
        self.width = width
        self.height = height
        self.x = x
        self.y = y
        self.delay_num = delay_num
        self.delay_den = delay_den
        self.dispose = dispose
        self.blend = blend
        self.data = bytearray()


def _parse_recording(buf):
    """Parse and structurally validate an APNG recording.

    Verifies the signature, every chunk's CRC, the chunk ordering, the
    animation sequence numbers, and the acTL frame-count declaration.
    Returns (canvas_width, canvas_height, frames).  Raises
    RecordingFormatError on any defect.
    """
    if len(buf) < 8 or buf[:8] != _PNG_SIGNATURE:
        raise RecordingFormatError(
            "not a PNG recording: bad 8-byte signature")
    pos, n = 8, len(buf)
    canvas_w = canvas_h = None
    declared_frames = None
    frames = []
    expected_seq = 0
    seen_idat = False
    seen_fdat = False
    default_animated = False  # first fcTL arrived before any IDAT
    current = None            # frame currently collecting image data
    saw_iend = False
    prev_ctype = None
    while pos < n:
        if n - pos < 8:
            raise RecordingFormatError(
                "truncated chunk header at offset %d" % pos)
        (length,) = struct.unpack_from(">I", buf, pos)
        ctype = bytes(buf[pos + 4:pos + 8])
        data_end = pos + 8 + length
        if data_end + 4 > n:
            raise RecordingFormatError(
                "truncated chunk %r at offset %d" % (ctype, pos))
        data = buf[pos + 8:data_end]
        (crc,) = struct.unpack_from(">I", buf, data_end)
        if (zlib.crc32(ctype + data) & 0xFFFFFFFF) != crc:
            raise RecordingFormatError(
                "CRC mismatch in chunk %r at offset %d" % (ctype, pos))
        pos = data_end + 4

        if canvas_w is None:
            if ctype != b"IHDR":
                raise RecordingFormatError(
                    "first chunk must be IHDR, found %r" % ctype)
            if length != 13:
                raise RecordingFormatError("bad IHDR length %d" % length)
            (canvas_w, canvas_h, depth, color, comp, filt,
             interlace) = struct.unpack(">IIBBBBB", data)
            if canvas_w == 0 or canvas_h == 0:
                raise RecordingFormatError(
                    "canvas dimensions must be positive")
            if canvas_w * canvas_h > _MAX_CANVAS_PIXELS:
                raise RecordingFormatError(
                    "canvas of %d x %d pixels is too large to process"
                    % (canvas_w, canvas_h))
            if (depth, color, comp, filt, interlace) != (8, 6, 0, 0, 0):
                raise RecordingFormatError(
                    "unsupported image format: bit depth %d, color type %d, "
                    "compression %d, filter %d, interlace %d; only "
                    "non-interlaced RGBA8 recordings are supported"
                    % (depth, color, comp, filt, interlace))
            prev_ctype = ctype
            continue

        if ctype == b"IHDR":
            raise RecordingFormatError("duplicate IHDR chunk")
        if ctype == b"acTL":
            if declared_frames is not None:
                raise RecordingFormatError("duplicate acTL chunk")
            if frames or seen_idat or seen_fdat:
                raise RecordingFormatError("acTL chunk after animation data")
            if length != 8:
                raise RecordingFormatError("bad acTL length %d" % length)
            declared_frames, _num_plays = struct.unpack(">II", data)
            if declared_frames == 0:
                raise RecordingFormatError("animation declares zero frames")
        elif ctype == b"fcTL":
            if declared_frames is None:
                raise RecordingFormatError("fcTL chunk before acTL")
            if length != 26:
                raise RecordingFormatError("bad fcTL length %d" % length)
            (seq, fw, fh, fx, fy, dnum, dden, dispose_op, blend_op) = \
                struct.unpack(">IIIIIHHBB", data)
            if seq != expected_seq:
                raise RecordingFormatError(
                    "animation sequence disorder: expected sequence number "
                    "%d, found %d" % (expected_seq, seq))
            expected_seq += 1
            fno = len(frames) + 1
            if fw == 0 or fh == 0:
                raise RecordingFormatError("frame %d: zero-sized frame" % fno)
            if fx + fw > canvas_w or fy + fh > canvas_h:
                raise RecordingFormatError(
                    "frame %d: rectangle (%d, %d, %d x %d) exceeds the "
                    "%d x %d canvas"
                    % (fno, fx, fy, fw, fh, canvas_w, canvas_h))
            if dispose_op > _DISPOSE_PREVIOUS:
                raise RecordingFormatError(
                    "frame %d: unknown dispose op %d" % (fno, dispose_op))
            if blend_op > _BLEND_OVER:
                raise RecordingFormatError(
                    "frame %d: unknown blend op %d" % (fno, blend_op))
            current = _Frame(fw, fh, fx, fy, dnum, dden,
                             dispose_op, blend_op)
            frames.append(current)
            if len(frames) == 1 and not seen_idat:
                default_animated = True
        elif ctype == b"IDAT":
            if seen_fdat:
                raise RecordingFormatError("IDAT chunk after fdAT")
            if seen_idat and prev_ctype != b"IDAT":
                raise RecordingFormatError("non-consecutive IDAT chunks")
            if frames:
                if len(frames) > 1:
                    raise RecordingFormatError(
                        "IDAT chunk inside animation frame data")
                current.data += data
            # With no preceding fcTL the IDAT is the static default image,
            # which is not part of the animation: its CRC is verified but
            # its payload is not needed.
            seen_idat = True
        elif ctype == b"fdAT":
            if current is None:
                raise RecordingFormatError("fdAT chunk before any fcTL")
            if default_animated and current is frames[0]:
                raise RecordingFormatError(
                    "fdAT chunk for the default-image frame")
            if length < 4:
                raise RecordingFormatError("fdAT chunk too short")
            (seq,) = struct.unpack_from(">I", data)
            if seq != expected_seq:
                raise RecordingFormatError(
                    "animation sequence disorder: expected sequence number "
                    "%d, found %d" % (expected_seq, seq))
            expected_seq += 1
            current.data += data[4:]
            seen_fdat = True
        elif ctype == b"IEND":
            if length != 0:
                raise RecordingFormatError("bad IEND length %d" % length)
            saw_iend = True
            if pos != n:
                raise RecordingFormatError("trailing data after IEND")
        # Other chunk types: CRC verified above, payload ignored.
        prev_ctype = ctype

    if not saw_iend:
        raise RecordingFormatError("recording ends without IEND (truncated)")
    if declared_frames is None:
        raise RecordingFormatError(
            "missing acTL chunk: not an APNG recording")
    if len(frames) != declared_frames:
        raise RecordingFormatError(
            "animation declares %d frames but contains %d"
            % (declared_frames, len(frames)))
    return canvas_w, canvas_h, frames


def _decode_frame_pixels(fr, number):
    """Decode and verify one frame's compressed data to RGBA8 pixels."""
    try:
        raw = inflate(bytes(fr.data))
        pixels = unfilter(raw, fr.width, fr.height)
    except FrameDecodeError as exc:
        raise RecordingFormatError("frame %d: %s" % (number, exc)) from exc
    alphas = pixels[3::4]
    if alphas.count(0) + alphas.count(255) != len(alphas):
        raise RecordingFormatError(
            "frame %d: alpha values other than 0 and 255 are not supported"
            % number)
    return pixels


def _blend_frame(canvas, canvas_w, pixels, fr):
    """Blend one decoded frame onto the canvas (alpha is only 0 or 255)."""
    fw, fh = fr.width, fr.height
    stride = fw * 4
    off = (fr.y * canvas_w + fr.x) * 4
    row_step = canvas_w * 4
    if fr.blend == _BLEND_SOURCE:
        for row in range(fh):
            canvas[off:off + stride] = pixels[row * stride:(row + 1) * stride]
            off += row_step
        return
    # OVER with alpha in {0, 255}: an opaque source pixel replaces the
    # canvas, a transparent one leaves it untouched.
    for row in range(fh):
        src = pixels[row * stride:(row + 1) * stride]
        alphas = src[3::4]
        if alphas.count(0) != fw:
            if alphas.count(255) == fw:
                canvas[off:off + stride] = src
            else:
                dst = canvas[off:off + stride]
                out = bytearray(stride)
                for p in range(fw):
                    q = p * 4
                    if src[q + 3] == 255:
                        out[q:q + 4] = src[q:q + 4]
                    else:
                        out[q:q + 4] = dst[q:q + 4]
                canvas[off:off + stride] = out
        off += row_step


def _snapshot_rect(canvas, canvas_w, x, y, w, h):
    """Copy a canvas rectangle (for a PREVIOUS disposal) as (offset, row)."""
    saved = []
    off = (y * canvas_w + x) * 4
    n = w * 4
    for _ in range(h):
        saved.append((off, bytes(canvas[off:off + n])))
        off += canvas_w * 4
    return saved


def _restore_rect(canvas, saved):
    for off, data in saved:
        canvas[off:off + len(data)] = data


def _clear_rect(canvas, canvas_w, x, y, w, h):
    """Reset a canvas rectangle to transparent black (BACKGROUND disposal)."""
    zero = b"\x00" * (w * 4)
    off = (y * canvas_w + x) * 4
    for _ in range(h):
        canvas[off:off + len(zero)] = zero
        off += canvas_w * 4


def _diff_spans(prev, cur, width, height):
    """Maximal horizontal spans of pixels that differ between two canvases.

    Yields (y, x0, x1) with x1 exclusive, in row order.
    """
    stride = width * 4
    for y in range(height):
        a = prev[y * stride:(y + 1) * stride]
        b = cur[y * stride:(y + 1) * stride]
        if a == b:
            continue
        x = (int.from_bytes(a, "big")
             ^ int.from_bytes(b, "big")).to_bytes(stride, "big")
        span = None
        for m in _NONZERO_RUN.finditer(x):
            p0 = m.start() // 4
            p1 = (m.end() - 1) // 4 + 1
            if span is not None and p0 <= span[1]:
                span = (span[0], max(span[1], p1))
            else:
                if span is not None:
                    yield y, span[0], span[1]
                span = (p0, p1)
        if span is not None:
            yield y, span[0], span[1]


def _delta_frame(prev, cur, width, height):
    """Build the output frame that turns displayed canvas `prev` into `cur`.

    Returns (x, y, w, h, blend_op, pixel_bytes).  Unchanged pixels inside
    an OVER frame are fully transparent (a no-op), so a delta covering two
    far-apart changes still compresses well.
    """
    spans = list(_diff_spans(prev, cur, width, height))
    if not spans:
        # Identical image: a 1x1 fully transparent OVER frame changes
        # nothing but occupies its own playback time.
        return 0, 0, 1, 1, _BLEND_OVER, b"\x00\x00\x00\x00"
    min_x = min(s[1] for s in spans)
    max_x = max(s[2] for s in spans)
    min_y = spans[0][0]
    max_y = spans[-1][0]
    # OVER cannot turn a pixel transparent; if any changed pixel is
    # transparent in `cur`, the whole bounding box must be written SOURCE.
    need_source = False
    for (y, x0, x1) in spans:
        base = y * width * 4
        if 0 in cur[base + x0 * 4 + 3:base + x1 * 4:4]:
            need_source = True
            break
    bw, bh = max_x - min_x, max_y - min_y + 1
    if need_source:
        content = bytearray(bw * bh * 4)
        o = 0
        for y in range(min_y, max_y + 1):
            base = (y * width + min_x) * 4
            content[o:o + bw * 4] = cur[base:base + bw * 4]
            o += bw * 4
        return min_x, min_y, bw, bh, _BLEND_SOURCE, bytes(content)
    content = bytearray(bw * bh * 4)  # transparent holes stay unchanged
    for (y, x0, x1) in spans:
        src_off = (y * width + x0) * 4
        dst_off = ((y - min_y) * bw + (x0 - min_x)) * 4
        n = (x1 - x0) * 4
        content[dst_off:dst_off + n] = cur[src_off:src_off + n]
    return min_x, min_y, bw, bh, _BLEND_OVER, bytes(content)


def _filter_none(content, w, h):
    """Prefix each scanline with PNG filter byte 0 (None)."""
    stride = w * 4
    rows = [content[y * stride:(y + 1) * stride] for y in range(h)]
    return b"\x00" + b"\x00".join(rows)


def _png_chunk(ctype, data):
    return (struct.pack(">I", len(data)) + ctype + data
            + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF))


def export_clip(apng_bytes, first, last):
    """Export a frame range of an APNG recording as a standalone APNG clip.

    `apng_bytes` is the raw recording; `first` and `last` are 1-based
    frame numbers, both inclusive.  The returned bytes are a complete
    APNG file that plays the selected frames exactly once on the
    recording's unchanged canvas: every exported frame shows the same
    composed image and declares the same delay as the corresponding
    recording frame.  The first exported frame is a full-canvas image, so
    the clip is self-contained even when the range starts at a partial
    frame or at a temporary overlay.

    The whole recording is verified before the clip is delivered — every
    chunk CRC, the declared frame count, the animation sequence numbers,
    and every frame's compressed data, including frames after the selected
    range.  Any defect raises RecordingFormatError; an invalid range
    raises ClipRangeError.  No state is kept between calls, so after a
    failure the next valid recording exports normally.
    """
    first = operator.index(first)
    last = operator.index(last)
    buf = bytes(apng_bytes)
    canvas_w, canvas_h, frames = _parse_recording(buf)
    total = len(frames)
    if first < 1:
        raise ClipRangeError("frame numbers start at 1 (got %d)" % first)
    if first > last:
        raise ClipRangeError("empty frame range: %d..%d" % (first, last))
    if last > total:
        raise ClipRangeError(
            "frame range %d..%d exceeds the recording's %d frame%s"
            % (first, last, total, "" if total == 1 else "s"))

    canvas = bytearray(canvas_w * canvas_h * 4)
    out_frames = []  # (x, y, w, h, blend, delay_num, delay_den, zlib_data)
    prev_display = None
    for number in range(1, last + 1):
        fr = frames[number - 1]
        pixels = _decode_frame_pixels(fr, number)
        saved = None
        if fr.dispose == _DISPOSE_PREVIOUS:
            saved = _snapshot_rect(canvas, canvas_w, fr.x, fr.y,
                                   fr.width, fr.height)
        _blend_frame(canvas, canvas_w, pixels, fr)
        if number >= first:
            cur = bytes(canvas)
            if prev_display is None:
                spec = (0, 0, canvas_w, canvas_h, _BLEND_SOURCE, cur)
            else:
                spec = _delta_frame(prev_display, cur, canvas_w, canvas_h)
            x, y, w, h, blend, content = spec
            zdata = zlib.compress(_filter_none(content, w, h), 9)
            out_frames.append((x, y, w, h, blend,
                               fr.delay_num, fr.delay_den, zdata))
            prev_display = cur
        if fr.dispose == _DISPOSE_BACKGROUND:
            _clear_rect(canvas, canvas_w, fr.x, fr.y, fr.width, fr.height)
        elif fr.dispose == _DISPOSE_PREVIOUS:
            _restore_rect(canvas, saved)

    # Frames after the selected range take no part in the clip, but the
    # recording is only delivered if every frame verifies: decode them all.
    for number in range(last + 1, total + 1):
        _decode_frame_pixels(frames[number - 1], number)

    out = bytearray(_PNG_SIGNATURE)
    out += _png_chunk(b"IHDR", struct.pack(">IIBBBBB", canvas_w, canvas_h,
                                            8, 6, 0, 0, 0))
    out += _png_chunk(b"acTL", struct.pack(">II", len(out_frames), 1))
    seq = 0
    for index, (x, y, w, h, blend, dnum, dden, zdata) in enumerate(out_frames):
        out += _png_chunk(b"fcTL", struct.pack(">IIIIIHHBB", seq, w, h, x, y,
                                               dnum, dden, _DISPOSE_NONE,
                                               blend))
        seq += 1
        if index == 0:
            out += _png_chunk(b"IDAT", zdata)
        else:
            out += _png_chunk(b"fdAT", struct.pack(">I", seq) + zdata)
            seq += 1
    out += _png_chunk(b"IEND", b"")
    return bytes(out)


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
        description="Diagnostic replay of partially damaged APNG records, "
                    "and APNG clip export.")
    parser.add_argument("apng", help="the APNG record")
    parser.add_argument("directory", nargs="?",
                        help="the trusted frame directory (JSON); "
                             "not needed with --export")
    parser.add_argument("--export", nargs=2, type=int, default=None,
                        metavar=("FIRST", "LAST"),
                        help="export frames FIRST..LAST (1-based, both "
                             "inclusive) as a standalone play-once APNG "
                             "clip; no frame directory is needed")
    parser.add_argument("--output", metavar="FILE",
                        help="output file for --export (default: stdout)")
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

    if args.export is not None:
        first, last = args.export
        try:
            with open(args.apng, "rb") as fh:
                blob = fh.read()
            clip = export_clip(blob, first, last)
        except (RecordingFormatError, ClipRangeError) as exc:
            sys.stderr.write("error: %s\n" % exc)
            return 2
        except OSError as exc:
            sys.stderr.write("error: cannot read %s: %s\n"
                             % (args.apng, exc.strerror or exc))
            return 2
        if args.output:
            with open(args.output, "wb") as fh:
                fh.write(clip)
        else:
            sys.stdout.buffer.write(clip)
        return 0

    if args.directory is None:
        parser.error("the frame directory is required unless --export "
                     "is given")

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
