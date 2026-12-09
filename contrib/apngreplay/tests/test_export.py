#!/usr/bin/env python3
"""End-to-end and unit tests for APNG clip export (export_clip)."""

import importlib.util
import json
import os
import random
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.abspath(os.path.join(HERE, "..", "apng_replay.py"))

spec = importlib.util.spec_from_file_location("apng_replay", TOOL)
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)

PNG_SIG = b"\x89PNG\r\n\x1a\n"
DISPOSE = {"NONE": 0, "BACKGROUND": 1, "PREVIOUS": 2}
BLEND = {"SOURCE": 0, "OVER": 1}


# --------------------------------------------------------------------------
# Recording construction
# --------------------------------------------------------------------------

def chunk(ctype, data, crc_delta=0):
    crc = (zlib.crc32(ctype + data) + crc_delta) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def compress_rows(rows):
    """rows: list of scanlines, each a list of (r,g,b,a) tuples."""
    raw = bytearray()
    for row in rows:
        raw.append(0)
        for px in row:
            raw += bytes(px)
    return zlib.compress(bytes(raw), 9)


def compress_pixels(pixels, w, h):
    """pixels: w*h*4 RGBA8 bytes."""
    stride = w * 4
    rows = [pixels[y * stride:(y + 1) * stride] for y in range(h)]
    return zlib.compress(b"\x00" + b"\x00".join(rows), 9)


class Recording(object):
    """Builds a valid APNG recording and remembers everything about it."""

    def __init__(self, width, height, num_plays=1):
        self.width = width
        self.height = height
        self.num_plays = num_plays
        self.frames = []
        self.intervals = []  # per-frame (offset, length) chunk span

    def add(self, rows=None, pixels=None, w=None, h=None, x=0, y=0,
            blend="SOURCE", dispose="NONE", delay=(1, 30)):
        if pixels is None:
            h = len(rows)
            w = len(rows[0]) if h else 0
            for row in rows:
                assert len(row) == w
            payload = compress_rows(rows)
        else:
            assert len(pixels) == w * h * 4
            payload = compress_pixels(pixels, w, h)
        assert w >= 1 and h >= 1
        assert 0 <= x and x + w <= self.width
        assert 0 <= y and y + h <= self.height
        self.frames.append({
            "x": x, "y": y, "w": w, "h": h, "blend": blend,
            "dispose": dispose, "delay": delay, "payload": payload,
        })
        return self

    def build(self, declared_frames=None, payload_override=None,
              seq_delta=None, default_animated=True, extras=None,
              rect_override=None, ops_override=None):
        """Assemble the recording bytes.

        payload_override: {frame_number: replacement compressed bytes}
        seq_delta: {natural sequence number: delta} (CRC stays valid)
        default_animated: if False, the default image is a static,
            non-animated IDAT and every frame uses fdAT
        extras: {frame_number: [(ctype, data), ...]} chunks inserted
            before that frame's fcTL
        rect_override: {frame_number: (x, y, w, h)} for the fcTL
        ops_override: {frame_number: (dispose_op, blend_op)} for the fcTL
        """
        payload_override = payload_override or {}
        seq_delta = seq_delta or {}
        extras = extras or {}
        rect_override = rect_override or {}
        ops_override = ops_override or {}
        blob = bytearray(PNG_SIG)
        blob += chunk(b"IHDR", struct.pack(">IIBBBBB", self.width,
                                            self.height, 8, 6, 0, 0, 0))
        nframes = len(self.frames)
        blob += chunk(b"acTL", struct.pack(
            ">II", nframes if declared_frames is None else declared_frames,
            self.num_plays))
        if not default_animated:
            static_raw = b"\x00" * (self.height * (self.width * 4 + 1))
            blob += chunk(b"IDAT", zlib.compress(static_raw))
        seq = 0
        self.intervals = []
        for idx, fr in enumerate(self.frames, 1):
            start = len(blob)
            for ctype, data in extras.get(idx, ()):
                blob += chunk(ctype, data)
            x, y, w, h = rect_override.get(
                idx, (fr["x"], fr["y"], fr["w"], fr["h"]))
            dispose_op, blend_op = ops_override.get(
                idx, (DISPOSE[fr["dispose"]], BLEND[fr["blend"]]))
            blob += chunk(b"fcTL", struct.pack(
                ">IIIIIHHBB", seq + seq_delta.get(seq, 0), w, h, x, y,
                fr["delay"][0], fr["delay"][1], dispose_op, blend_op))
            seq += 1
            zdata = payload_override.get(idx, fr["payload"])
            if idx == 1 and default_animated:
                blob += chunk(b"IDAT", zdata)
            else:
                blob += chunk(b"fdAT", struct.pack(
                    ">I", seq + seq_delta.get(seq, 0)) + zdata)
                seq += 1
            self.intervals.append((start, len(blob) - start))
        blob += chunk(b"IEND", b"")
        self.blob = bytes(blob)
        return self.blob

    def directory(self):
        """Frame directory for the replay tool, matching this recording."""
        return {
            "canvas": {"width": self.width, "height": self.height},
            "frames": [
                {"offset": off, "length": length,
                 "x": fr["x"], "y": fr["y"],
                 "width": fr["w"], "height": fr["h"],
                 "blend": fr["blend"], "dispose": fr["dispose"]}
                for fr, (off, length) in zip(self.frames, self.intervals)
            ],
        }


def list_chunks(blob):
    """(ctype, offset, total_length) for every chunk in a PNG/APNG blob."""
    out = []
    pos = 8
    while pos < len(blob):
        (length,) = struct.unpack_from(">I", blob, pos)
        out.append((blob[pos + 4:pos + 8], pos, 12 + length))
        pos += 12 + length
    return out


def flip_crc(blob, offset):
    """Corrupt the CRC of the chunk starting at offset."""
    b = bytearray(blob)
    (length,) = struct.unpack_from(">I", b, offset)
    b[offset + 8 + length] ^= 0xFF
    return bytes(b)


def chunk_offset(blob, ctype, index):
    """Offset of the index-th chunk of the given type."""
    hits = [off for t, off, _ in list_chunks(blob) if t == ctype]
    return hits[index]


# --------------------------------------------------------------------------
# Independent APNG reader/player (verification oracle)
# --------------------------------------------------------------------------

def read_apng(blob):
    """Minimal independent APNG parser used to check recordings and clips."""
    assert blob[:8] == PNG_SIG, "bad signature"
    info = {"frames": []}
    current = None
    pos = 8
    while pos < len(blob):
        (length,) = struct.unpack_from(">I", blob, pos)
        ctype = blob[pos + 4:pos + 8]
        data = blob[pos + 8:pos + 8 + length]
        (crc,) = struct.unpack_from(">I", blob, pos + 8 + length)
        assert len(data) == length and pos + 12 + length <= len(blob)
        assert (zlib.crc32(ctype + data) & 0xFFFFFFFF) == crc, \
            "bad CRC in %r" % ctype
        pos += 12 + length
        if ctype == b"IHDR":
            info["ihdr"] = struct.unpack(">IIBBBBB", data)
        elif ctype == b"acTL":
            info["num_frames"], info["num_plays"] = struct.unpack(">II", data)
        elif ctype == b"fcTL":
            (seq, w, h, x, y, dn, dd, dispose, blend) = struct.unpack(
                ">IIIIIHHBB", data)
            current = {"w": w, "h": h, "x": x, "y": y, "delay": (dn, dd),
                       "dispose": dispose, "blend": blend,
                       "data": bytearray()}
            info["frames"].append(current)
        elif ctype == b"IDAT":
            if current is not None:
                current["data"] += data
        elif ctype == b"fdAT":
            current["data"] += data[4:]
        elif ctype == b"IEND":
            break
    assert info["num_frames"] == len(info["frames"]), "frame count mismatch"
    return info


def unfilter(raw, width, height):
    """Independent PNG unfiltering (filters 0-4, RGBA8)."""
    stride = width * 4
    assert len(raw) == height * (stride + 1), "decompressed size mismatch"
    out = bytearray()
    prev = bytearray(stride)
    for y in range(height):
        base = y * (stride + 1)
        f = raw[base]
        row = bytearray(raw[base + 1:base + 1 + stride])
        if f == 1:
            for i in range(4, stride):
                row[i] = (row[i] + row[i - 4]) & 0xFF
        elif f == 2:
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif f == 3:
            for i in range(stride):
                a = row[i - 4] if i >= 4 else 0
                row[i] = (row[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif f == 4:
            for i in range(stride):
                a = row[i - 4] if i >= 4 else 0
                b = prev[i]
                c = prev[i - 4] if i >= 4 else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 0xFF
        else:
            assert f == 0, "unknown filter %d" % f
        out += row
        prev = row
    return bytes(out)


def play(info):
    """Compose an APNG per spec; yields (delay, canvas_bytes) per frame."""
    w, h = info["ihdr"][0], info["ihdr"][1]
    canvas = bytearray(w * h * 4)
    for fr in info["frames"]:
        pixels = unfilter(zlib.decompress(bytes(fr["data"])),
                          fr["w"], fr["h"])
        saved = None
        if fr["dispose"] == 2:  # PREVIOUS
            saved = []
            for row in range(fr["h"]):
                off = ((fr["y"] + row) * w + fr["x"]) * 4
                saved.append((off, bytes(canvas[off:off + fr["w"] * 4])))
        for row in range(fr["h"]):
            off = ((fr["y"] + row) * w + fr["x"]) * 4
            src = pixels[row * fr["w"] * 4:(row + 1) * fr["w"] * 4]
            if fr["blend"] == 0:  # SOURCE
                canvas[off:off + len(src)] = src
            else:  # OVER, alpha in {0, 255}
                for p in range(fr["w"]):
                    q = p * 4
                    a = src[q + 3]
                    if a == 255:
                        canvas[off + q:off + q + 4] = src[q:q + 4]
                    elif a != 0:
                        raise AssertionError("partial alpha in test data")
        yield fr["delay"], bytes(canvas)
        if fr["dispose"] == 1:  # BACKGROUND
            zero = b"\x00" * (fr["w"] * 4)
            for row in range(fr["h"]):
                off = ((fr["y"] + row) * w + fr["x"]) * 4
                canvas[off:off + len(zero)] = zero
        elif fr["dispose"] == 2:  # PREVIOUS
            for off, data in saved:
                canvas[off:off + len(data)] = data


def images_differ(expected, actual):
    """RGBA8 comparison; RGB of fully transparent pixels does not matter.

    Returns None when the images match, else a description of the first
    differing pixel.
    """
    if expected == actual:
        return None
    for i in range(0, len(expected), 4):
        if expected[i:i + 4] != actual[i:i + 4]:
            if expected[i + 3] == 0 and actual[i + 3] == 0:
                continue
            return "pixel %d: expected %s, got %s" % (
                i // 4, list(expected[i:i + 4]), list(actual[i:i + 4]))
    return None


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------

class ExportTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="apngexport-")

    def assert_clip_matches(self, blob, first, last):
        """The core oracle: the exported clip must reproduce the recording's
        composed image and declared delay for every frame in [first, last],
        play once, keep the canvas size, and keep every selected frame."""
        clip = replay.export_clip(blob, first, last)
        info = read_apng(clip)
        rec_info = read_apng(blob)
        self.assertEqual(info["ihdr"][:2], rec_info["ihdr"][:2])
        self.assertEqual(info["ihdr"][2:], (8, 6, 0, 0, 0))
        self.assertEqual(info["num_frames"], last - first + 1)
        self.assertEqual(info["num_plays"], 1)
        # The clip is self-contained: its first frame covers the canvas.
        f0 = info["frames"][0]
        self.assertEqual((f0["x"], f0["y"], f0["w"], f0["h"]),
                         (0, 0) + rec_info["ihdr"][:2])
        # The clip itself passes the tool's own recording validation.
        cw, ch, parsed = replay._parse_recording(clip)
        self.assertEqual(len(parsed), last - first + 1)
        # Compare composed displays and delays against the recording.
        expected = play(rec_info)
        for _ in range(first - 1):
            next(expected)
        got = play(info)
        for number in range(first, last + 1):
            exp_delay, exp_img = next(expected)
            got_delay, got_img = next(got)
            self.assertEqual(got_delay, exp_delay,
                             "frame %d: delay mismatch" % number)
            diff = images_differ(exp_img, got_img)
            self.assertIsNone(diff, "frame %d: %s" % (number, diff))
        with self.assertRaises(StopIteration):
            next(got)
        return clip

    # -- basic structure, delays, canvas, play-once -------------------------

    def test_basic_export(self):
        rec = Recording(4, 3, num_plays=7)
        rec.add(rows=[[(255, 0, 0, 255)] * 4] * 3, delay=(1, 30))
        rec.add(rows=[[(0, 255, 0, 255)] * 2] * 2, x=1, y=1,
                blend="OVER", delay=(2, 30))
        rec.add(rows=[[(0, 0, 255, 255)] * 4] * 3, delay=(3, 30))
        blob = rec.build()
        self.assert_clip_matches(blob, 2, 3)
        self.assert_clip_matches(blob, 1, 3)
        self.assert_clip_matches(blob, 3, 3)
        self.assert_clip_matches(blob, 1, 1)

    # -- range may start at a partial frame that depends on prior frames ---

    def test_range_starting_at_dependent_partial_frame(self):
        rec = Recording(4, 4)
        rec.add(rows=[[(10, 10, 10, 255)] * 4] * 4, delay=(1, 10))
        rec.add(rows=[[(200, 0, 0, 255)]], x=0, y=0, blend="OVER",
                delay=(2, 10))
        rec.add(rows=[[(0, 0, 200, 255)]], x=3, y=3, blend="SOURCE",
                delay=(3, 10))
        blob = rec.build()
        clip = self.assert_clip_matches(blob, 3, 3)
        # The single exported frame is a full-canvas image carrying the
        # accumulated state of frames 1 and 2.
        info = read_apng(clip)
        f0 = info["frames"][0]
        self.assertEqual((f0["w"], f0["h"]), (4, 4))
        self.assertEqual(f0["blend"], 0)

    # -- temporary overlay (PREVIOUS): the frame after removal shows the
    #    original base again -------------------------------------------------

    def test_overlay_previous_dispose(self):
        rec = Recording(3, 3)
        rec.add(rows=[[(50, 50, 50, 255)] * 3] * 3, delay=(1, 10))
        rec.add(rows=[[(255, 0, 0, 255)] * 2] * 2, x=0, y=0, blend="OVER",
                dispose="PREVIOUS", delay=(2, 10))
        rec.add(rows=[[(0, 0, 255, 255)]], x=2, y=2, blend="OVER",
                delay=(3, 10))
        blob = rec.build()
        # Range starting at the overlay itself ...
        self.assert_clip_matches(blob, 2, 3)
        # ... and a range starting right after the overlay was removed.
        self.assert_clip_matches(blob, 3, 3)

    # -- BACKGROUND disposal punches a transparent hole ---------------------

    def test_background_dispose(self):
        rec = Recording(3, 3)
        rec.add(rows=[[(1, 2, 3, 255)] * 3] * 3, delay=(1, 10))
        rec.add(rows=[[(9, 9, 9, 255)] * 2] * 2, x=0, y=0, blend="SOURCE",
                dispose="BACKGROUND", delay=(2, 10))
        rec.add(rows=[[(7, 7, 7, 255)]], x=2, y=2, blend="OVER",
                delay=(3, 10))
        blob = rec.build()
        self.assert_clip_matches(blob, 1, 3)
        self.assert_clip_matches(blob, 2, 3)
        self.assert_clip_matches(blob, 3, 3)

    # -- identical images keep their own playback time ----------------------

    def test_identical_frames_preserved(self):
        rec = Recording(2, 2)
        rec.add(rows=[[(255, 0, 0, 255)] * 2] * 2, delay=(5, 30))
        rec.add(rows=[[(0, 0, 0, 0)]], x=0, y=0, blend="OVER",
                delay=(9, 30))  # no-op: display unchanged
        rec.add(rows=[[(0, 0, 0, 0)]], x=1, y=1, blend="OVER",
                delay=(7, 30))  # no-op again
        blob = rec.build()
        clip = self.assert_clip_matches(blob, 1, 3)
        info = read_apng(clip)
        self.assertEqual(info["num_frames"], 3)
        self.assertEqual([fr["delay"] for fr in info["frames"]],
                         [(5, 30), (9, 30), (7, 30)])
        # The two no-op frames are 1x1 transparent OVER frames.
        for fr in info["frames"][1:]:
            self.assertEqual((fr["w"], fr["h"]), (1, 1))
            self.assertEqual(fr["blend"], 1)

    # -- transparent pixels carry arbitrary invisible RGB -------------------

    def test_transparent_rgb_dont_care(self):
        rec = Recording(2, 1)
        rec.add(rows=[[(5, 6, 7, 0), (200, 1, 2, 255)]], delay=(1, 10))
        rec.add(rows=[[(9, 9, 9, 0)]], x=1, y=0, blend="SOURCE",
                delay=(2, 10))
        blob = rec.build()
        self.assert_clip_matches(blob, 1, 2)

    # -- static (non-animated) default image is also accepted ---------------

    def test_static_default_image(self):
        rec = Recording(2, 2)
        rec.add(rows=[[(1, 1, 1, 255)] * 2] * 2, delay=(1, 20))
        rec.add(rows=[[(2, 2, 2, 255)]], x=1, y=1, blend="OVER",
                delay=(2, 20))
        blob = rec.build(default_animated=False)
        self.assert_clip_matches(blob, 1, 2)

    # -- unknown ancillary chunks are ignored (but their CRC is checked) ----

    def test_unknown_chunks_ignored(self):
        rec = Recording(2, 2)
        rec.add(rows=[[(1, 1, 1, 255)] * 2] * 2, delay=(1, 20))
        rec.add(rows=[[(2, 2, 2, 255)] * 2] * 2, delay=(2, 20))
        blob = rec.build(extras={2: [(b"tEXt", b"Comment\x00hello")]})
        self.assert_clip_matches(blob, 1, 2)
        # ... but a CRC error in such a chunk is still a format error.
        bad = flip_crc(blob, chunk_offset(blob, b"tEXt", 0))
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 2)

    # -- randomized cross-check against the exact-arithmetic replayer -------

    def test_randomized_against_replayer(self):
        rng = random.Random(20261209)
        for trial in range(25):
            w, h = rng.randint(1, 9), rng.randint(1, 7)
            rec = Recording(w, h, num_plays=rng.choice([0, 1, 3]))
            nframes = rng.randint(1, 12)
            default_animated = rng.random() >= 0.3
            for number in range(1, nframes + 1):
                if number == 1 and default_animated:
                    # The APNG spec requires an animated default image to
                    # be a full-canvas frame at (0, 0).
                    fw, fh = w, h
                else:
                    fw = rng.randint(1, w)
                    fh = rng.randint(1, h)
                rows = [[(rng.randrange(256), rng.randrange(256),
                          rng.randrange(256), rng.choice([0, 255]))
                         for _ in range(fw)] for _ in range(fh)]
                rec.add(rows=rows,
                        x=rng.randint(0, w - fw), y=rng.randint(0, h - fh),
                        blend=rng.choice(["SOURCE", "OVER"]),
                        dispose=rng.choice(["NONE", "BACKGROUND",
                                            "PREVIOUS"]),
                        delay=(rng.randrange(65536), rng.randrange(65536)))
            kwargs = {"default_animated": default_animated}
            if rng.random() < 0.3:
                kwargs["extras"] = {
                    rng.randint(1, nframes): [(b"tEXt", b"k\x00v")]}
            blob = rec.build(**kwargs)
            first = rng.randint(1, nframes)
            last = rng.randint(first, nframes)
            clip = self.assert_clip_matches(blob, first, last)

            # Cross-check every exported display against the replayer's
            # exact-arithmetic composition.
            apng_path = os.path.join(self.tmp, "rec.apng")
            dir_path = os.path.join(self.tmp, "dir.json")
            with open(apng_path, "wb") as fh:
                fh.write(blob)
            with open(dir_path, "w") as fh:
                json.dump(rec.directory(), fh)
            replayer = replay.Replayer(apng_path, dir_path)
            queries = [{"frame": i, "x": 0, "y": 0, "width": w, "height": h}
                       for i in range(first, last + 1)]
            results = replayer.run(queries)
            got = play(read_apng(clip))
            for res in results:
                self.assertEqual(res["bad_frames"], [])
                exp = bytes(c for row in res["pixels"]
                            for px in row for c in px)
                _, got_img = next(got)
                self.assertIsNone(images_differ(exp, got_img),
                                  "frame %d" % res["frame"])

    # -- the 1024x1024 / 49-frame size scenario ------------------------------

    def _big_recording(self, rng, disposes):
        w = h = 1024
        n = w * h
        rgb = rng.randbytes(n * 3)
        base = bytearray(n * 4)
        base[0::4] = rgb[0::3]
        base[1::4] = rgb[1::3]
        base[2::4] = rgb[2::3]
        base[3::4] = b"\xff" * n
        rec = Recording(w, h)
        rec.add(pixels=bytes(base), w=w, h=h, delay=(1, 25))
        corners = [(0, 0), (w - 32, 0), (0, h - 32), (w - 32, h - 32)]
        for i in range(48):
            pn = 32 * 32
            prgb = rng.randbytes(pn * 3)
            patch = bytearray(pn * 4)
            patch[0::4] = prgb[0::3]
            patch[1::4] = prgb[1::3]
            patch[2::4] = prgb[2::3]
            patch[3::4] = b"\xff" * pn
            x, y = corners[i % 4]
            rec.add(pixels=bytes(patch), w=32, h=32, x=x, y=y,
                    blend="OVER" if i % 3 else "SOURCE",
                    dispose=disposes[i % len(disposes)],
                    delay=(i + 2, 100))
        return rec.build()

    def test_big_recording_size_and_content(self):
        rng = random.Random(49)
        blob = self._big_recording(rng, disposes=["NONE"])
        clip = self.assert_clip_matches(blob, 1, 49)
        self.assertLessEqual(len(clip), 8 * 1024 * 1024)
        # A mid-recording range works too, and stays small.
        clip = self.assert_clip_matches(blob, 10, 40)
        self.assertLessEqual(len(clip), 8 * 1024 * 1024)

    def test_big_recording_with_temporary_overlays(self):
        rng = random.Random(51)
        # PREVIOUS-disposed overlays jumping between corners: consecutive
        # displays differ in two far-apart regions.
        blob = self._big_recording(
            rng, disposes=["PREVIOUS", "NONE", "PREVIOUS", "NONE"])
        clip = self.assert_clip_matches(blob, 1, 49)
        self.assertLessEqual(len(clip), 8 * 1024 * 1024)

    # -- format errors --------------------------------------------------------

    def _healthy_blob(self):
        rec = Recording(3, 2)
        rec.add(rows=[[(1, 1, 1, 255)] * 3] * 2, delay=(1, 10))
        rec.add(rows=[[(2, 2, 2, 255)] * 3] * 2, delay=(2, 10))
        rec.add(rows=[[(3, 3, 3, 255)] * 3] * 2, delay=(3, 10))
        rec.add(rows=[[(4, 4, 4, 255)] * 3] * 2, delay=(4, 10))
        return rec.build()

    def test_crc_error_after_range_rejected(self):
        blob = self._healthy_blob()
        # Corrupt the CRC of the last frame's fdAT; the range stops earlier.
        bad = flip_crc(blob, chunk_offset(blob, b"fdAT", -1))
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 2)

    def test_crc_error_in_header_chunks_rejected(self):
        blob = self._healthy_blob()
        for ctype in (b"IHDR", b"acTL"):
            bad = flip_crc(blob, chunk_offset(blob, ctype, 0))
            with self.assertRaises(replay.RecordingFormatError):
                replay.export_clip(bad, 1, 2)

    def test_frame_count_mismatch_rejected(self):
        rec_blob = self._healthy_blob()
        # Rebuild the same recording with a lying acTL frame count.
        rec = Recording(3, 2)
        for i in range(4):
            rec.add(rows=[[(i, i, i, 255)] * 3] * 2, delay=(i + 1, 10))
        for declared in (3, 5, 0):
            bad = rec.build(declared_frames=declared)
            with self.assertRaises(replay.RecordingFormatError):
                replay.export_clip(bad, 1, 2)
        # Sanity: the healthy blob exports fine.
        self.assert_clip_matches(rec_blob, 1, 4)

    def test_sequence_disorder_rejected(self):
        rec = Recording(3, 2)
        for i in range(4):
            rec.add(rows=[[(i, i, i, 255)] * 3] * 2, delay=(i + 1, 10))
        # fcTL of frame 3 carries a wrong sequence number (CRC is valid).
        bad = rec.build(seq_delta={4: 3})
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 2)
        # fdAT of the last frame carries a wrong sequence number.
        bad = rec.build(seq_delta={6: 1})
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 2)

    def test_more_structural_defects_rejected(self):
        blob = self._healthy_blob()
        # Duplicate acTL chunk.
        actl_off = chunk_offset(blob, b"acTL", 0)
        actl = blob[actl_off:actl_off + 20]
        bad = blob[:actl_off] + actl + blob[actl_off:]
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 2)
        # fdAT before any fcTL.
        sig_and_ihdr = blob[:chunk_offset(blob, b"acTL", 0)]
        actl = blob[actl_off:actl_off + 20]
        fdat_off = chunk_offset(blob, b"fdAT", 0)
        (fdat_len,) = struct.unpack_from(">I", blob, fdat_off)
        fdat = blob[fdat_off:fdat_off + 12 + fdat_len]
        bad = sig_and_ihdr + actl + fdat + chunk(b"IEND", b"")
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 1)
        # IDAT showing up among the fdAT frames.
        idat = chunk(b"IDAT", zlib.compress(b"\x00" * 21))
        bad = blob[:fdat_off] + idat + blob[fdat_off:]
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 2)
        # Missing IEND.
        iend_off = chunk_offset(blob, b"IEND", 0)
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(blob[:iend_off], 1, 2)

    def test_truncated_frame_data_rejected(self):
        rec = Recording(3, 2)
        for i in range(4):
            rec.add(rows=[[(i, i, i, 255)] * 3] * 2, delay=(i + 1, 10))
        good = rec.build()
        # Truncated zlib stream inside the last frame (CRC stays valid):
        # the damage is after the selected range and must still fail.
        payload = rec.frames[3]["payload"]
        bad = rec.build(payload_override={4: payload[:-4]})
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 2)
        # Truncated file: cut mid-chunk and at the very end.
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(good[:len(good) - 3], 1, 2)
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(good[:20], 1, 2)

    def test_decompressed_size_mismatch_rejected(self):
        rec = Recording(3, 2)
        for i in range(4):
            rec.add(rows=[[(i, i, i, 255)] * 3] * 2, delay=(i + 1, 10))
        # Frame 4's zlib stream is valid but decodes to the wrong size.
        bad = rec.build(payload_override={
            4: zlib.compress(b"\x00" + b"\x00" * 12)})
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 2)
        # ... and to an oversized payload.
        bad = rec.build(payload_override={
            4: zlib.compress(b"\x00" * 4096)})
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 2)

    def test_structural_defects_rejected(self):
        blob = self._healthy_blob()
        # Not a PNG at all.
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(b"not a png", 1, 1)
        # Missing acTL.
        actl_off = chunk_offset(blob, b"acTL", 0)
        actl_len = 12 + 8
        bad = blob[:actl_off] + blob[actl_off + actl_len:]
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 2)
        # Trailing garbage after IEND.
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(blob + b"junk", 1, 2)
        # Unsupported image formats: interlaced, and truecolor (not RGBA).
        ihdr_off = chunk_offset(blob, b"IHDR", 0)
        for fields in ((3, 2, 8, 6, 0, 0, 1), (3, 2, 8, 2, 0, 0, 0)):
            bad = (blob[:ihdr_off]
                   + chunk(b"IHDR", struct.pack(">IIBBBBB", *fields))
                   + blob[ihdr_off + 12 + 13:])
            with self.assertRaises(replay.RecordingFormatError):
                replay.export_clip(bad, 1, 2)
        # An absurd canvas size is a clean format error, not a memory hog.
        bad = (blob[:ihdr_off]
               + chunk(b"IHDR", struct.pack(">IIBBBBB",
                                            1 << 20, 1 << 20, 8, 6, 0, 0, 0))
               + blob[ihdr_off + 12 + 13:])
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 2)

    def test_frame_level_defects_rejected(self):
        rec = Recording(3, 2)
        for i in range(4):
            rec.add(rows=[[(i, i, i, 255)] * 3] * 2, delay=(i + 1, 10))
        # Frame rectangle exceeding the canvas.
        bad = rec.build(rect_override={3: (0, 0, 4, 2)})
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 2)
        # Unknown dispose / blend ops.
        bad = rec.build(ops_override={2: (7, 0)})
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 2)
        bad = rec.build(ops_override={2: (0, 3)})
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 2)
        # Partial alpha is outside the supported class.
        rec2 = Recording(1, 1)
        rec2.add(rows=[[(10, 10, 10, 128)]])
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(rec2.build(), 1, 1)
        # Invalid scanline filter.
        rec3 = Recording(1, 1)
        rec3.add(rows=[[(1, 2, 3, 255)]])
        bad = rec3.build(payload_override={1: zlib.compress(b"\x09abcd")})
        with self.assertRaises(replay.RecordingFormatError):
            replay.export_clip(bad, 1, 1)

    def test_recovery_after_error(self):
        good = self._healthy_blob()
        expected = replay.export_clip(good, 2, 3)
        bad_variants = [
            flip_crc(good, chunk_offset(good, b"fdAT", -1)),
            good[:25],
            good + b"x",
            b"",
        ]
        for bad in bad_variants:
            with self.assertRaises(replay.RecordingFormatError):
                replay.export_clip(bad, 1, 2)
            # The same process keeps serving valid recordings.
            self.assertEqual(replay.export_clip(good, 2, 3), expected)

    # -- range errors ---------------------------------------------------------

    def test_bad_range_rejected(self):
        blob = self._healthy_blob()
        for first, last in ((0, 2), (3, 2), (2, 99), (5, 5), (-1, 2)):
            with self.assertRaises(replay.ClipRangeError):
                replay.export_clip(blob, first, last)
        with self.assertRaises(TypeError):
            replay.export_clip(blob, 1.5, 2)
        # A valid range right at the edges works.
        self.assert_clip_matches(blob, 1, 4)

    # -- command line ---------------------------------------------------------

    def test_cli_export(self):
        blob = self._healthy_blob()
        apng_path = os.path.join(self.tmp, "rec.apng")
        out_path = os.path.join(self.tmp, "clip.apng")
        with open(apng_path, "wb") as fh:
            fh.write(blob)
        proc = subprocess.run(
            [sys.executable, TOOL, apng_path, "--export", "2", "3",
             "--output", out_path],
            capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        with open(out_path, "rb") as fh:
            clip = fh.read()
        info = read_apng(clip)
        self.assertEqual(info["num_frames"], 2)
        self.assertEqual(info["num_plays"], 1)
        # Without --output the clip goes to stdout.
        proc = subprocess.run(
            [sys.executable, TOOL, apng_path, "--export", "1", "1"],
            capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertEqual(read_apng(proc.stdout)["num_frames"], 1)

    def test_cli_export_errors(self):
        blob = self._healthy_blob()
        apng_path = os.path.join(self.tmp, "rec.apng")
        out_path = os.path.join(self.tmp, "clip.apng")
        with open(apng_path, "wb") as fh:
            fh.write(flip_crc(blob, chunk_offset(blob, b"fdAT", -1)))
        proc = subprocess.run(
            [sys.executable, TOOL, apng_path, "--export", "1", "2",
             "--output", out_path],
            capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"error", proc.stderr.lower())
        self.assertFalse(os.path.exists(out_path))
        # Bad range.
        with open(apng_path, "wb") as fh:
            fh.write(blob)
        proc = subprocess.run(
            [sys.executable, TOOL, apng_path, "--export", "0", "2"],
            capture_output=True)
        self.assertNotEqual(proc.returncode, 0)
        # The replay mode still requires the directory.
        proc = subprocess.run([sys.executable, TOOL, apng_path],
                              capture_output=True)
        self.assertNotEqual(proc.returncode, 0)


class DeltaUnitTests(unittest.TestCase):

    def test_delta_identical_is_noop(self):
        img = bytes([1, 2, 3, 255] * 6)
        x, y, w, h, blend, content = replay._delta_frame(img, img, 3, 2)
        self.assertEqual((x, y, w, h, blend),
                         (0, 0, 1, 1, replay._BLEND_OVER))
        self.assertEqual(content, b"\x00\x00\x00\x00")

    def test_delta_opaque_change_uses_over_holes(self):
        a = (1, 2, 3, 255)
        b = (9, 8, 7, 255)
        prev = bytes(a * 4)
        cur = bytes([*a, *b, *a, *a])
        x, y, w, h, blend, content = replay._delta_frame(prev, cur, 4, 1)
        self.assertEqual((x, y, w, h, blend),
                         (1, 0, 1, 1, replay._BLEND_OVER))
        self.assertEqual(content, bytes(b))

    def test_delta_two_separate_changes_keep_holes(self):
        a = (1, 2, 3, 255)
        b = (9, 8, 7, 255)
        c = (5, 5, 5, 255)
        prev = bytes(a * 5)
        cur = bytes([*b, *a, *a, *a, *c])
        x, y, w, h, blend, content = replay._delta_frame(prev, cur, 5, 1)
        self.assertEqual((x, y, w, h, blend),
                         (0, 0, 5, 1, replay._BLEND_OVER))
        # Changed pixels carry the new values; untouched pixels are holes.
        self.assertEqual(content, bytes([*b, *(0, 0, 0, 0) * 3, *c]))

    def test_delta_transparent_result_forces_source(self):
        a = (1, 2, 3, 255)
        prev = bytes(a * 3)
        cur = bytes([*a, *(0, 0, 0, 0), *a])
        x, y, w, h, blend, content = replay._delta_frame(prev, cur, 3, 1)
        self.assertEqual((x, y, w, h, blend),
                         (1, 0, 1, 1, replay._BLEND_SOURCE))
        self.assertEqual(content, bytes((0, 0, 0, 0)))


if __name__ == "__main__":
    unittest.main()
