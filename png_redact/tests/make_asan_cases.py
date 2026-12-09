#!/usr/bin/env python3 -I
"""Emit a single batch case file covering good + every malformed fixture."""
import os
import struct
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import png_fixtures as pf

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.path.join(ROOT, "tests", "tmp")
FIX = os.path.join(ROOT, "tests", "fixtures")
os.makedirs(TMP, exist_ok=True)
os.makedirs(FIX, exist_ok=True)


def w(name, data):
    p = os.path.join(FIX, name)
    with open(p, "wb") as f:
        f.write(data)
    return p


def px(x, y):
    return ((x * 7) & 255, (y * 13) & 255, ((x + y) * 5) & 255,
            255 - ((x ^ y) & 255))


cases = []  # (verb, in_path, out_name, optional fail byte)
good_files = []

# ---- good inputs
w_, h_ = 37, 29
rgba = pf.make_rgba(w_, h_, px)
good_files.append(("rgba", w("asan_rgba.png", rgba), "1 1 4 4"))
good_files.append(("adam7", w("asan_adam7.png",
                              pf.make_rgba(33, 31, px, interlace=True)),
                   "0 0 8 8"))
palette = [(i * 30 & 255, i * 17 & 255, i * 9 & 255) for i in range(8)]
trns = bytes((255, 128, 0, 200, 64, 33, 77, 99))
good_files.append(("paltrns", w(
    "asan_paltrns.png",
    pf.make_palette(20, 12, lambda x, y: (x + 2 * y) % 8, palette,
                    trns=trns)), "2 2 5 5"))
for bd, nc in ((1, 2), (2, 4), (4, 16)):
    pal = [((i * 17) & 255, (i * 31) & 255, (i * 53) & 255) for i in range(nc)]
    tr = bytes((255 - i * 8) & 255 for i in range(nc))
    fn = lambda x, y, nc=nc: (x * 3 + y * 5) % nc
    for inter in (False, True):
        tag = f"asan_pal{bd}_{'i' if inter else 'p'}"
        good_files.append((tag, w(tag + ".png",
                                  pf.make_palette(19, 13, fn, pal, trns=tr,
                                                  interlace=inter,
                                                  bit_depth=bd)), "1 1 6 6"))

for tag, p, rect in good_files:
    cases.append(("ok", p, f"{TMP}/asan_{tag}.png", rect, None))

# ---- malformed inputs
parsed = pf.parse_chunks(rgba)
def reject(name, data):
    cases.append(("fail", w(name + ".png", data),
                  f"{TMP}/asan_{name}.png", "", None))

reject("m_badsig", b"not a png" + rgba[8:])
reject("m_empty", b"")
for cut in (8, 12, len(rgba) // 2, len(rgba) - 1):
    reject(f"m_trunc_{cut}", rgba[:cut])
b = bytearray(rgba); b[8 + 4 + 4 + 13] ^= 0xFF
reject("m_crc", bytes(b))
reject("m_trailing", rgba + b"\x00")
idat_off = next(doff + 2 for off, t, doff, ln, tot in pf.chunk_iter(rgba)
                if t == b"IDAT")
b = bytearray(rgba); b[idat_off] ^= 0x5A
reject("m_badidat", bytes(b))

# truncated IDAT chunk declaration
rebuilt = pf.PNG_SIG
for t, d in parsed:
    if t == b"IDAT":
        rebuilt += struct.pack(">I", len(d) + 5) + t + d
        rebuilt += struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    else:
        rebuilt += pf._chunk(t, d)
reject("m_idattrunc", rebuilt)

raw = zlib.decompress(b"".join(d for t, d in parsed if t == b"IDAT"))
# short stream
short = zlib.compress(raw[:len(raw) // 3])
rebuilt = pf.PNG_SIG
first = True
for t, d in parsed:
    if t == b"IDAT":
        if first:
            rebuilt += pf._chunk(t, short); first = False
    else:
        rebuilt += pf._chunk(t, d)
reject("m_zlibshort", rebuilt)
# too much decompressed data
over = zlib.compress(raw + b"\x00" * (w_ * 4 + 1))
rebuilt = pf.PNG_SIG
first = True
for t, d in parsed:
    if t == b"IDAT":
        if first:
            rebuilt += pf._chunk(t, over); first = False
    else:
        rebuilt += pf._chunk(t, d)
reject("m_zlibover", rebuilt)
# bad adler with valid chunk CRC
good_idat = b"".join(d for t, d in parsed if t == b"IDAT")
ba = bytearray(good_idat); ba[-1] ^= 0xFF
rebuilt = pf.PNG_SIG
first = True
for t, d in parsed:
    if t == b"IDAT":
        if first:
            rebuilt += pf._chunk(t, bytes(ba)); first = False
    else:
        rebuilt += pf._chunk(t, d)
reject("m_adler", rebuilt)

reject("m_noiend", rgba[:rgba.rfind(pf._chunk(b"IEND", b""))])
reject("m_2iend", rgba + pf._chunk(b"IEND", b""))
reject("m_junkiend", rgba + pf._chunk(b"tEXt", b"x\x00y"))

def ihdr_variant(ctype, depth):
    ih = struct.pack(">IIBBBBB", 4, 4, depth, ctype, 0, 0, 0)
    body = b"\x00" * (16 * max(1, depth // 8) *
                      {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype])
    return pf.rebuild([(b"IHDR", ih), (b"IDAT", zlib.compress(body)),
                       (b"IEND", b"")])

reject("m_gray", ihdr_variant(0, 8))
reject("m_rgb", ihdr_variant(2, 8))
reject("m_rgba16", ihdr_variant(6, 16))
reject("m_grayalpha", ihdr_variant(4, 8))
ih = struct.pack(">IIBBBBB", 8193, 4, 8, 6, 0, 0, 0)
reject("m_toowide", pf.rebuild([(b"IHDR", ih),
                                (b"IDAT", zlib.compress(b"")),
                                (b"IEND", b"")]))
reject("m_critical", pf.rebuild([parsed[0]] + [(b"XXYZ", b"h")] +
                                parsed[1:]))
reject("m_actl", pf.rebuild(
    [parsed[0], (b"acTL", struct.pack(">II", 2, 0))] + parsed[1:]))
adam = pf.make_rgba(23, 19, px, interlace=True)
reject("m_adamtrunc", adam[:len(adam) // 2])

# source failures mid-stream (failat) interleaved with healthy requests
g = good_files[0][1]
for fb in (16, 100, len(open(g, "rb").read()) - 1):
    cases.append(("failat", g, f"{TMP}/asan_failat_{fb}.png", "", fb))

# write case file
lines = []
for verb, ip, op, rect, fb in cases:
    if verb == "failat":
        lines.append(f"failat {fb} {ip} {op}")
    else:
        tail = (" RECT " + rect) if (verb == "ok" and rect) else ""
        lines.append(f"{verb} {ip} {op}{tail}")
# end with a healthy request to prove recovery
lines.append(f"ok {good_files[0][1]} {TMP}/asan_final.png RECT 0 0 2 2")
cf = os.path.join(TMP, "asan_cases.txt")
with open(cf, "w") as f:
    f.write("\n".join(lines) + "\n")
print(cf)
print(f"{len(lines)} cases")
