#!/usr/bin/env python3 -I
"""In-process sequencing tests: bad inputs must not poison later requests."""
import os
import subprocess
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import png_fixtures as pf

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.path.join(ROOT, "tests", "tmp")
FIX = os.path.join(ROOT, "tests", "fixtures")
os.makedirs(TMP, exist_ok=True)


def px(x, y):
    return ((x * 7) & 255, (y * 11) & 255, ((x ^ y) * 3) & 255,
            128 + ((x + y) & 127))


def wfix(name, data):
    p = os.path.join(FIX, name)
    with open(p, "wb") as f:
        f.write(data)
    return p


good1 = wfix("seq_good1.png", pf.make_rgba(12, 9, px))
good2 = wfix("seq_good2.png", pf.make_rgba(17, 13, px, interlace=True))
pal = [(i * 30 & 255, i * 17 & 255, i * 9 & 255) for i in range(8)]
good3 = wfix("seq_good3.png",
             pf.make_palette(10, 10, lambda x, y: (x + y) % 8, pal,
                             trns=bytes((255, 0, 128, 64, 200, 33, 77, 99))))
bad1 = wfix("seq_bad1.png", b"garbage not png")
bad2 = wfix("seq_bad2.png", pf.make_rgba(8, 8, px)[:-5])  # truncated
# CRC corruption
v = bytearray(pf.make_rgba(8, 8, px))
v[8 + 4 + 4 + 13] ^= 0x01
bad3 = wfix("seq_bad3.png", bytes(v))
# trailing bytes
bad4 = wfix("seq_bad4.png", pf.make_rgba(8, 8, px) + b"junk")

case_lines = [
    "# bad, bad, good, bad, good, good, bad, good interleaving",
    f"fail {bad1} {TMP}/s1.png",
    f"fail {bad2} {TMP}/s2.png",
    f"ok   {good1} {TMP}/s3.png RECT 1 1 4 4",
    f"fail {bad3} {TMP}/s4.png",
    f"ok   {good2} {TMP}/s5.png RECT 0 0 3 3",
    f"ok   {good3} {TMP}/s6.png",
    f"fail {bad4} {TMP}/s7.png",
    # failed requests must not have produced files
    f"ok   {good1} {TMP}/s8.png",
    # source I/O failure at several points, then a healthy request
    f"failat 16 {good2} {TMP}/s9.png",
    f"failat 100 {good2} {TMP}/s10.png",
    f"failat {max(1, os.path.getsize(good2) - 1)} {good2} {TMP}/s11.png",
    f"ok   {good3} {TMP}/s12.png RECT 2 2 5 5",
]
case_path = os.path.join(TMP, "cases.txt")
for i in range(1, 13):
    p = f"{TMP}/s{i}.png"
    if os.path.exists(p):
        os.unlink(p)
with open(case_path, "w") as f:
    f.write("\n".join(case_lines) + "\n")

r = subprocess.run([os.environ.get("PNR_BATCH_EXE",
                                   os.path.join(ROOT, "pnr_batch")),
                    case_path],
                   capture_output=True, text=True)
print(r.stdout)
print(r.stderr, file=sys.stderr)
assert r.returncode == 0, "batch driver reported failures"

# Verify no output exists for the failed cases and the good ones decode.
for i in (1, 2, 4, 7, 9, 10, 11):
    p = f"{TMP}/s{i}.png"
    assert not os.path.exists(p), f"failed request published {p}"
for i in (3, 5, 6, 8, 12):
    p = f"{TMP}/s{i}.png"
    assert os.path.exists(p), f"successful request missing {p}"
    with open(p, "rb") as f:
        head = f.read(8)
    assert head == pf.PNG_SIG

# Repeated calls on the same process already proven; also verify good output
# pixel content of one case.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_pnr import decode_rgba_output  # reuse decoder
w, h, pixels = decode_rgba_output(f"{TMP}/s3.png")
assert (w, h) == (12, 9)
for y in range(h):
    for x in range(w):
        i = (y * w + x) * 4
        if 1 <= x < 5 and 1 <= y < 5:
            assert pixels[i:i + 4] == b"\x00\x00\x00\xff"
        else:
            assert pixels[i:i + 4] == bytes(px(x, y))
print("sequencing tests OK")
