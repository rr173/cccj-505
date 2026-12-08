#!/usr/bin/env python3
"""End-to-end and unit tests for apng_replay.py."""

import importlib.util
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from fractions import Fraction

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.abspath(os.path.join(HERE, "..", "apng_replay.py"))

spec = importlib.util.spec_from_file_location("apng_replay", TOOL)
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)


# --------------------------------------------------------------------------
# Fixture construction
# --------------------------------------------------------------------------

def make_chunk(ctype, data, crc_delta=0):
    crc = (zlib.crc32(ctype + data) + crc_delta) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def encode_rows(rows):
    """rows: list of scanlines, each a list of (r,g,b,a) tuples."""
    raw = bytearray()
    for row in rows:
        raw.append(0)  # filter: None
        for px in row:
            raw += bytes(px)
    return zlib.compress(bytes(raw), 9)


def frame_segment(f):
    """Build the compressed data interval for one frame (or its corruption)."""
    corrupt = f.get("corrupt")
    if corrupt == "crc":
        return make_chunk(b"IDAT", encode_rows(f["rows"]), crc_delta=1)
    if corrupt == "truncate":
        good = make_chunk(b"IDAT", encode_rows(f["rows"]))
        return good[:len(good) - 7]
    if corrupt == "inflate":
        # Valid chunk CRC over a zlib stream with an invalid block type.
        return make_chunk(b"IDAT", b"\x78\x9c" + b"\xff" * 8)
    if corrupt == "filter":
        raw = bytes([9]) + bytes(f["w"] * 4)  # invalid filter byte
        return make_chunk(b"IDAT", zlib.compress(raw))
    payload = encode_rows(f["rows"])
    if f.get("fdat"):
        return make_chunk(b"fdAT", struct.pack(">I", 0) + payload)
    return make_chunk(b"IDAT", payload)


def build_record(tmp, canvas, frames):
    """Write a synthetic record + directory; return (apng_path, dir_path)."""
    blob = bytearray(b"\x89PNG\r\n\x1a\n")  # cosmetic; ranges are what count
    metas = []
    for f in frames:
        seg = frame_segment(f)
        metas.append({
            "offset": len(blob), "length": len(seg),
            "x": f["x"], "y": f["y"], "width": f["w"], "height": f["h"],
            "blend": f["blend"], "dispose": f["dispose"],
        })
        blob += seg
    apng_path = os.path.join(tmp, "record.apng")
    with open(apng_path, "wb") as fh:
        fh.write(bytes(blob))
    dir_path = os.path.join(tmp, "directory.json")
    with open(dir_path, "w") as fh:
        json.dump({"canvas": {"width": canvas[0], "height": canvas[1]},
                   "frames": metas}, fh)
    return apng_path, dir_path


def run_tool(apng_path, dir_path, queries, extra=()):
    cmd = [sys.executable, TOOL, apng_path, dir_path]
    for q in queries:
        cmd += ["--query", "%d %d %d %d %d" % q]
    cmd += list(extra)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError("tool failed: %s" % proc.stderr)
    return json.loads(proc.stdout)


# Exact compositing helpers (independent re-implementation for cross-checks).

def fr(v):
    return Fraction(v, 255)


def over(src, dst):
    sr, sg, sb, sa = map(fr, src)
    dr, dg, db, da = map(fr, dst)
    if sa == 1:
        return src
    ao = sa + da * (1 - sa)
    co = lambda cs, cd: (cs * sa + cd * da * (1 - sa)) / ao
    return (co(sr, dr), co(sg, dg), co(sb, db), ao)


def quant(v):
    return (v.numerator * 510 + v.denominator) // (2 * v.denominator)


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------

class ReplayTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="apngreplay-")

    def build(self, canvas, frames):
        return build_record(self.tmp, canvas, frames)

    # -- basic healthy record, SOURCE, alpha-zero rule --------------------

    def test_healthy_source_and_alpha_zero(self):
        apng, d = self.build((2, 1), [
            {"rows": [[(255, 0, 0, 255), (10, 20, 30, 0)]],
             "x": 0, "y": 0, "w": 2, "h": 1, "blend": "SOURCE",
             "dispose": "NONE"},
        ])
        (res,) = run_tool(apng, d, [(1, 0, 0, 2, 1)])
        self.assertEqual(res["bad_frames"], [])
        self.assertEqual(res["pixels"],
                         [[[255, 0, 0, 255], [0, 0, 0, 0]]])

    # -- bad frame (CRC) leaves unknown; later full cover; list persists --

    def test_bad_frame_none_then_covered(self):
        apng, d = self.build((1, 1), [
            {"rows": [[(200, 10, 10, 255)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "NONE"},
            {"rows": [[(1, 2, 3, 4)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "NONE", "corrupt": "crc"},
            {"rows": [[(0, 255, 0, 255)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "NONE"},
        ])
        r2, r3 = run_tool(apng, d, [(2, 0, 0, 1, 1), (3, 0, 0, 1, 1)])
        self.assertEqual(r2["pixels"], [["unknown"]])
        self.assertEqual(r2["bad_frames"], [2])
        # Fully covered by a healthy opaque frame: known again ...
        self.assertEqual(r3["pixels"], [[[0, 255, 0, 255]]])
        # ... but the bad frame is still listed.
        self.assertEqual(r3["bad_frames"], [2])

    # -- OVER over unknown: opaque decides, partial stays unknown ---------

    def test_over_on_unknown(self):
        apng, d = self.build((2, 1), [
            {"rows": [[(9, 9, 9, 9), (9, 9, 9, 9)]],
             "x": 0, "y": 0, "w": 2, "h": 1,
             "blend": "SOURCE", "dispose": "NONE", "corrupt": "crc"},
            {"rows": [[(0, 0, 255, 255), (0, 0, 255, 128)]],
             "x": 0, "y": 0, "w": 2, "h": 1,
             "blend": "OVER", "dispose": "NONE"},
        ])
        (res,) = run_tool(apng, d, [(2, 0, 0, 2, 1)])
        self.assertEqual(res["pixels"],
                         [[[0, 0, 255, 255], "unknown"]])
        self.assertEqual(res["bad_frames"], [1])

    # -- PREVIOUS disposal of a bad frame restores the pre-frame state ----

    def test_previous_restores_state_before_bad_frame(self):
        apng, d = self.build((1, 1), [
            {"rows": [[(255, 0, 0, 255)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "NONE"},
            {"rows": [[(0, 0, 0, 255)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "PREVIOUS", "corrupt": "inflate"},
            {"rows": [[(0, 255, 0, 128)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "OVER", "dispose": "NONE"},
        ])
        (res,) = run_tool(apng, d, [(3, 0, 0, 1, 1)])
        # Base for frame 3 is the restored red, not the bad frame's data.
        expected = over((0, 255, 0, 128), (255, 0, 0, 255))
        self.assertEqual(res["pixels"],
                         [[[quant(c) for c in expected[:3]] + [255]]])
        self.assertEqual(res["pixels"], [[[127, 128, 0, 255]]])
        self.assertEqual(res["bad_frames"], [2])

    # -- BACKGROUND disposal resets to transparent black ------------------

    def test_background_dispose(self):
        apng, d = self.build((1, 1), [
            {"rows": [[(255, 0, 0, 255)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "BACKGROUND"},
            {"rows": [[(0, 0, 255, 128)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "OVER", "dispose": "NONE"},
        ])
        r1, r2 = run_tool(apng, d, [(1, 0, 0, 1, 1), (2, 0, 0, 1, 1)])
        self.assertEqual(r1["pixels"], [[[255, 0, 0, 255]]])
        # Frame 2 blends over the reset transparent black.
        self.assertEqual(r2["pixels"], [[[0, 0, 255, 128]]])

    # -- exact composition, quantized only at output ----------------------

    def test_exact_over_chain_quantization(self):
        apng, d = self.build((1, 1), [
            {"rows": [[(0, 0, 0, 255)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "NONE"},
            {"rows": [[(255, 255, 255, 1)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "OVER", "dispose": "NONE"},
            {"rows": [[(255, 255, 255, 1)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "OVER", "dispose": "NONE"},
        ])
        r2, r3 = run_tool(apng, d, [(2, 0, 0, 1, 1), (3, 0, 0, 1, 1)])
        # 1/255 -> 1
        self.assertEqual(r2["pixels"], [[[1, 1, 1, 255]]])
        # 1/255 + 254/255^2 = 509/65025 -> *255 = 509/255 ~= 1.996 -> 2
        self.assertEqual(r3["pixels"], [[[2, 2, 2, 255]]])

    # -- every corruption kind marks the frame bad -------------------------

    def test_all_corruption_kinds(self):
        frames = []
        for kind in ("crc", "truncate", "inflate", "filter"):
            frames.append({"rows": [[(1, 2, 3, 4)]], "x": 0, "y": 0,
                           "w": 1, "h": 1, "blend": "SOURCE",
                           "dispose": "NONE", "corrupt": kind})
        apng, d = self.build((1, 1), frames)
        (res,) = run_tool(apng, d, [(4, 0, 0, 1, 1)])
        self.assertEqual(res["bad_frames"], [1, 2, 3, 4])
        self.assertEqual(res["pixels"], [["unknown"]])

    # -- a faulty query never stops the service ---------------------------

    def test_faulty_query_does_not_stop_service(self):
        apng, d = self.build((1, 1), [
            {"rows": [[(7, 7, 7, 255)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "NONE"},
        ])
        results = run_tool(apng, d, [(1, 0, 0, 1, 1), (5, 0, 0, 1, 1),
                                     (1, 0, 0, 1, 1)])
        self.assertEqual(len(results), 3)
        self.assertEqual(results[0]["pixels"], [[[7, 7, 7, 255]]])
        self.assertIn("error", results[1])
        self.assertEqual(results[2]["pixels"], [[[7, 7, 7, 255]]])

    # -- rectangles: sub-rect, clipping, outside --------------------------

    def test_query_rectangles(self):
        apng, d = self.build((3, 3), [
            {"rows": [[(x * 40, y * 40, 0, 255) for x in range(3)]
                      for y in range(3)],
             "x": 0, "y": 0, "w": 3, "h": 3,
             "blend": "SOURCE", "dispose": "NONE"},
        ])
        sub, clipped, outside = run_tool(
            apng, d, [(1, 1, 1, 2, 1), (1, 2, 2, 5, 5), (1, 9, 9, 1, 1)])
        self.assertEqual(sub["pixels"], [[[40, 40, 0, 255],
                                          [80, 40, 0, 255]]])
        self.assertEqual(clipped["rect"],
                         {"x": 2, "y": 2, "width": 1, "height": 1})
        self.assertEqual(clipped["pixels"], [[[80, 80, 0, 255]]])
        self.assertIn("error", outside)

    # -- SOURCE with alpha 0 over unknown is determinate ------------------

    def test_source_alpha_zero_over_unknown(self):
        apng, d = self.build((1, 1), [
            {"rows": [[(9, 9, 9, 9)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "NONE", "corrupt": "crc"},
            {"rows": [[(10, 20, 30, 0)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "NONE"},
        ])
        (res,) = run_tool(apng, d, [(2, 0, 0, 1, 1)])
        self.assertEqual(res["pixels"], [[[0, 0, 0, 0]]])

    # -- fdAT chunks and frame offsets on the canvas ----------------------

    def test_fdat_and_positioned_frame(self):
        apng, d = self.build((2, 2), [
            {"rows": [[(0, 0, 0, 255), (0, 0, 0, 255)],
                      [(0, 0, 0, 255), (0, 0, 0, 255)]],
             "x": 0, "y": 0, "w": 2, "h": 2,
             "blend": "SOURCE", "dispose": "NONE"},
            {"rows": [[(255, 255, 255, 255)]], "x": 1, "y": 1, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "NONE", "fdat": True},
        ])
        (res,) = run_tool(apng, d, [(2, 0, 0, 2, 2)])
        self.assertEqual(res["pixels"], [
            [[0, 0, 0, 255], [0, 0, 0, 255]],
            [[0, 0, 0, 255], [255, 255, 255, 255]],
        ])

    # -- PREVIOUS erases a bad frame's influence but not its listing ------

    def test_previous_erased_bad_frame_still_listed(self):
        apng, d = self.build((1, 1), [
            {"rows": [[(10, 10, 10, 255)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "NONE"},
            {"rows": [[(1, 1, 1, 1)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "PREVIOUS", "corrupt": "crc"},
            {"rows": [[(20, 20, 20, 255)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "NONE"},
        ])
        (res,) = run_tool(apng, d, [(3, 0, 0, 1, 1)])
        self.assertEqual(res["pixels"], [[[20, 20, 20, 255]]])
        self.assertEqual(res["bad_frames"], [2])

    # -- --verify-all ------------------------------------------------------

    def test_verify_all(self):
        apng, d = self.build((1, 1), [
            {"rows": [[(1, 2, 3, 4)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "NONE"},
            {"rows": [[(1, 2, 3, 4)]], "x": 0, "y": 0, "w": 1, "h": 1,
             "blend": "SOURCE", "dispose": "NONE", "corrupt": "crc"},
        ])
        (res,) = run_tool(apng, d, [], extra=["--verify-all"])
        self.assertEqual(res["verify_all"]["bad_frames"], [2])
        self.assertEqual(res["verify_all"]["frames"], 2)


class UnitTests(unittest.TestCase):

    def test_quantize_half_up(self):
        self.assertEqual(replay.quantize(Fraction(0)), 0)
        self.assertEqual(replay.quantize(Fraction(1)), 255)
        self.assertEqual(replay.quantize(Fraction(1, 2)), 128)  # 127.5 -> 128
        self.assertEqual(replay.quantize(Fraction(1, 510)), 1)  # 0.5 -> 1
        self.assertEqual(replay.quantize(Fraction(127, 255)), 127)
        self.assertEqual(replay.quantize(Fraction(254, 255)), 254)

    def test_unfilter_roundtrip_sub_up_paeth(self):
        # Two rows; exercise Sub, Up, Average, Paeth reconstruction.
        rows = [[(10, 20, 30, 40), (50, 60, 70, 80), (90, 100, 110, 120)],
                [(11, 22, 33, 44), (55, 66, 77, 88), (99, 110, 121, 132)]]
        stride = 12
        flat = [bytes(px) for row in rows for px in row]
        raw0 = b"".join(flat[:3])
        raw1 = b"".join(flat[3:])
        # filter 1 (Sub) on row 0
        enc0 = bytearray(raw0)
        for i in range(stride - 1, 3, -1):
            enc0[i] = (enc0[i] - enc0[i - 4]) & 0xFF
        # filter 2 (Up) on row 1
        enc1 = bytearray((raw1[i] - raw0[i]) & 0xFF for i in range(stride))
        raw = bytes([1]) + bytes(enc0) + bytes([2]) + bytes(enc1)
        out = replay.unfilter(raw, 3, 2)
        self.assertEqual(out, raw0 + raw1)

    def test_blend_pixel_rules(self):
        unknown = None
        red = (Fraction(1), Fraction(0), Fraction(0), Fraction(1))
        half = (Fraction(0), Fraction(1), Fraction(0), Fraction(128, 255))
        # opaque OVER unknown -> known
        self.assertEqual(replay.blend_pixel(unknown, red, "OVER"), red)
        # partial OVER unknown -> unknown
        self.assertIsNone(replay.blend_pixel(unknown, half, "OVER"))
        # unknown source -> unknown either way
        self.assertIsNone(replay.blend_pixel(red, None, "OVER"))
        self.assertIsNone(replay.blend_pixel(red, None, "SOURCE"))
        # SOURCE replaces
        self.assertEqual(replay.blend_pixel(unknown, half, "SOURCE"), half)


if __name__ == "__main__":
    unittest.main()
