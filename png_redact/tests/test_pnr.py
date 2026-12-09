#!/usr/bin/env python3 -I
"""End-to-end tests for the pnr redaction service."""
import os
import struct
import subprocess
import sys
import tempfile
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import png_fixtures as pf

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.path.join(ROOT, "tests", "tmp")
FIX = os.path.join(ROOT, "tests", "fixtures")
os.makedirs(TMP, exist_ok=True)
os.makedirs(FIX, exist_ok=True)

PASS = 0
FAILURES = []


def check(name, cond, detail=""):
    global PASS
    if cond:
        PASS += 1
    else:
        FAILURES.append((name, detail))
        print("FAIL:", name, detail)


def write_fixture(name, data):
    p = os.path.join(FIX, name)
    with open(p, "wb") as f:
        f.write(data)
    return p


def decode_rgba_output(path):
    """Strict decode of an expected RGBA8, non-interlaced output PNG."""
    with open(path, "rb") as f:
        data = f.read()
    assert data[:8] == pf.PNG_SIG, "bad signature"
    chunks = pf.parse_chunks(data)
    types = [t for t, _ in chunks]
    assert types == [b"IHDR", b"IDAT", b"IEND"], f"chunks={types}"
    ihdr = chunks[0][1]
    w, h, depth, ctype, comp, filt, inter = struct.unpack(">IIBBBBB", ihdr)
    assert (depth, ctype, comp, filt, inter) == (8, 6, 0, 0, 0)
    raw = zlib.decompress(b"".join(d for t, d in chunks if t == b"IDAT"))
    stride = w * 4
    assert len(raw) == h * (stride + 1)
    # Reconstruct filters (outputs use filter 0, but validate generally).
    out = bytearray()
    prev = bytearray(stride)
    pos = 0
    for _y in range(h):
        ftype = raw[pos]; pos += 1
        line = bytearray(raw[pos:pos + stride]); pos += stride
        if ftype == 0:
            pass
        elif ftype == 1:  # Sub
            for i in range(stride):
                a = line[i - 4] if i >= 4 else 0
                line[i] = (line[i] + a) & 255
        elif ftype == 2:  # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 255
        elif ftype == 3:  # Avg
            for i in range(stride):
                a = line[i - 4] if i >= 4 else 0
                line[i] = (line[i] + (a + prev[i]) // 2) & 255
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = line[i - 4] if i >= 4 else 0
                b = prev[i]
                c = prev[i - 4] if i >= 4 else 0
                p_ = a + b - c
                pa, pb, pc = abs(p_ - a), abs(p_ - b), abs(p_ - c)
                pr = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 255
        else:
            raise AssertionError(f"bad filter {ftype}")
        out.extend(line)
        prev = line
    return w, h, bytes(out)


def expected_rgba(pixel_fn, w, h, rects):
    exp = bytearray(w * h * 4)
    for y in range(h):
        for x in range(w):
            covered = any(rx <= x < rx + rw and ry <= y < ry + rh
                          for rx, ry, rw, rh in rects)
            i = (y * w + x) * 4
            if covered:
                exp[i:i + 4] = b"\x00\x00\x00\xff"
            else:
                exp[i:i + 4] = bytes(pixel_fn(x, y))
    return bytes(exp)


def run_cli(in_path, out_path, rects=(), stream=None, peak=False):
    exe = os.environ.get("PNR_EXE", os.path.join(ROOT, "pnr"))
    args = [exe, "--in", in_path, "--out", out_path]
    if stream:
        args += ["--stream", str(stream)]
    for r in rects:
        args += ["--rect", "%d,%d,%d,%d" % r]
    if peak:
        args += ["--peakrss"]
    return subprocess.run(args, capture_output=True, text=True)


# ---------------------------------------------------------------- fixtures
def px_basic(x, y):
    return ((x * 7) & 255, (y * 13) & 255, ((x + y) * 5) & 255,
            255 - ((x ^ y) & 255))


def px_alpha(x, y):
    return (10, 20, 30, (x + y) % 256)


def main():
    # ---- valid RGBA8, non-interlaced
    w, h = 37, 29
    img = pf.make_rgba(w, h, px_basic)
    p_in = write_fixture("rgba.png", img)
    rects = [(2, 3, 10, 7), (20, 10, 15, 15), (0, 0, 4, 4)]
    p_out = os.path.join(TMP, "rgba_out.png")
    r = run_cli(p_in, p_out, rects, stream=13)
    check("rgba cli rc", r.returncode == 0, r.stderr)
    ow, oh, pixels = decode_rgba_output(p_out)
    check("rgba size", (ow, oh) == (w, h))
    check("rgba pixels", pixels == expected_rgba(px_basic, w, h, rects))

    # no rectangles: samples and alpha preserved exactly
    p_out2 = os.path.join(TMP, "rgba_norects.png")
    r = run_cli(p_in, p_out2)
    check("norects rc", r.returncode == 0, r.stderr)
    _, _, px2 = decode_rgba_output(p_out2)
    check("norects identity",
          px2 == b"".join(bytes(px_basic(x, y))
                          for y in range(h) for x in range(w)))

    # overlapping rectangles must cover their union exactly; a rect ending
    # exactly on the image edge must be accepted.
    overlap = [(5, 5, 10, 10), (8, 8, 10, 10), (w - 3, h - 2, 3, 2),
               (0, 0, 1, h), (w - 1, 0, 1, h)]
    p_ov = os.path.join(TMP, "overlap_out.png")
    r = run_cli(p_in, p_ov, overlap)
    check("overlap rc", r.returncode == 0, r.stderr)
    if r.returncode == 0:
        _, _, pxo = decode_rgba_output(p_ov)
        check("overlap pixels",
              pxo == expected_rgba(px_basic, w, h, overlap))

    # alpha values preserved, black rects opaque
    wa, ha = 16, 9
    img_a = pf.make_rgba(wa, ha, px_alpha)
    p_a = write_fixture("alpha.png", img_a)
    p_ao = os.path.join(TMP, "alpha_out.png")
    r = run_cli(p_a, p_ao, [(5, 2, 6, 4)])
    check("alpha rc", r.returncode == 0, r.stderr)
    _, _, pxa = decode_rgba_output(p_ao)
    check("alpha expected", pxa == expected_rgba(px_alpha, wa, ha,
                                                  [(5, 2, 6, 4)]))

    # ---- Adam7 RGBA
    wi, hi = 33, 31
    img_i = pf.make_rgba(wi, hi, px_basic, interlace=True)
    p_ii = write_fixture("rgba_adam7.png", img_i)
    rects_i = [(1, 1, 8, 8), (30, 28, 3, 3), (10, 5, 12, 20)]
    p_io = os.path.join(TMP, "adam7_out.png")
    r = run_cli(p_ii, p_io, rects_i)
    check("adam7 rc", r.returncode == 0, r.stderr)
    _, _, pxi = decode_rgba_output(p_io)
    check("adam7 pixels", pxi == expected_rgba(px_basic, wi, hi, rects_i))

    # tiny Adam7 (1x1) and odd sizes exercise empty passes
    for tw, th in ((1, 1), (2, 1), (1, 2), (3, 5), (8, 8), (9, 7)):
        t = pf.make_rgba(tw, th, px_alpha, interlace=True)
        tp = write_fixture(f"adam7_{tw}x{th}.png", t)
        op = os.path.join(TMP, f"adam7_{tw}x{th}_out.png")
        rr = run_cli(tp, op, [(0, 0, tw, th)])
        check(f"adam7 {tw}x{th} rc", rr.returncode == 0, rr.stderr)
        if rr.returncode == 0:
            _, _, pp = decode_rgba_output(op)
            check(f"adam7 {tw}x{th} all black opaque",
                  pp == b"\x00\x00\x00\xff" * (tw * th))

    # ---- palette, no tRNS (opaque)
    palette = [(0, 0, 0), (255, 0, 0), (0, 255, 0), (0, 0, 255),
               (255, 255, 0), (255, 0, 255), (0, 255, 255), (255, 255, 255)]
    wp, hp = 20, 12

    def idx8(x, y):
        return (x + 2 * y) % 8

    img_p = pf.make_palette(wp, hp, idx8, palette)
    p_p = write_fixture("pal8.png", img_p)
    p_po = os.path.join(TMP, "pal8_out.png")
    r = run_cli(p_p, p_po, [(3, 3, 5, 5)], stream=7)
    check("pal8 rc", r.returncode == 0, r.stderr)
    def pal_px(x, y):
        r0, g0, b0 = palette[idx8(x, y)]
        return (r0, g0, b0, 255)
    _, _, pxp = decode_rgba_output(p_po)
    check("pal8 pixels", pxp == expected_rgba(pal_px, wp, hp, [(3, 3, 5, 5)]))

    # ---- palette with tRNS
    trns = bytes((255, 128, 0, 200, 64))
    def pal_px_t(x, y):
        i = idx8(x, y)
        r0, g0, b0 = palette[i]
        return (r0, g0, b0, trns[i] if i < len(trns) else 255)
    img_pt = pf.make_palette(wp, hp, idx8, palette, trns=trns)
    p_pt = write_fixture("pal8trns.png", img_pt)
    p_pto = os.path.join(TMP, "pal8trns_out.png")
    r = run_cli(p_pt, p_pto, [(0, 0, 2, 2), (18, 10, 2, 2)])
    check("pal8trns rc", r.returncode == 0, r.stderr)
    _, _, pxpt = decode_rgba_output(p_pto)
    check("pal8trns pixels",
          pxpt == expected_rgba(pal_px_t, wp, hp,
                                [(0, 0, 2, 2), (18, 10, 2, 2)]))

    # ---- sub-byte palette depths 1/2/4, interlaced + tRNS
    for bd, ncol in ((1, 2), (2, 4), (4, 16)):
        pal = [((i * 17) & 255, (i * 31) & 255, (i * 53) & 255)
               for i in range(ncol)]
        tr = bytes((255 - i * 8) & 255 for i in range(ncol))
        def idx_factory(nc):
            return lambda x, y: (x * 3 + y * 5) % nc
        fn = idx_factory(ncol)
        for inter in (False, True):
            im = pf.make_palette(19, 13, fn, pal, trns=tr,
                                 interlace=inter, bit_depth=bd)
            tag = f"pal{bd}_{'i' if inter else 'p'}"
            ip = write_fixture(tag + ".png", im)
            op = os.path.join(TMP, tag + "_out.png")
            rr = run_cli(ip, op, [(2, 2, 7, 6)])
            check(f"{tag} rc", rr.returncode == 0, rr.stderr)
            if rr.returncode == 0:
                def exp_px(x, y, fn=fn, pal=pal, tr=tr):
                    i = fn(x, y)
                    r0, g0, b0 = pal[i]
                    return (r0, g0, b0, tr[i])
                _, _, q = decode_rgba_output(op)
                check(f"{tag} pixels",
                      q == expected_rgba(exp_px, 19, 13, [(2, 2, 7, 6)]))

    # ---- ancillary chunks present, absent from output
    chunks = pf.parse_chunks(img)
    chunks = [(b"tEXt", b"secret\x00password"),
              (b"zTXt", b"k\x00" + zlib.compress(b"hidden data")),
              (b"pHYs", struct.pack(">IIB", 1, 1, 1))] + \
             [(t, d) for t, d in pf.parse_chunks(img) if t != b"IEND"] + \
             [(b"IEND", b"")]
    p_anc = write_fixture("ancillary.png", pf.rebuild(chunks))
    p_anco = os.path.join(TMP, "anc_out.png")
    r = run_cli(p_anc, p_anco)
    check("ancillary rc", r.returncode == 0, r.stderr)
    out_types = [t for t, _ in pf.parse_chunks(open(p_anco, "rb").read())]
    check("ancillary stripped", out_types == [b"IHDR", b"IDAT", b"IEND"],
          str(out_types))

    # ------------------------------ rejection cases
    def expect_reject(name, data, rects=(), corrupt_pub=False):
        p = write_fixture(name + ".png", data)
        out = os.path.join(TMP, name + "_out.png")
        if os.path.exists(out):
            os.unlink(out)
        marker = None
        if corrupt_pub:
            marker = b"PREEXISTING-CONTENT-" + name.encode()
            with open(out, "wb") as f:
                f.write(marker)
        r = run_cli(p, out, rects)
        check(name + " rejected", r.returncode != 0, r.stderr)
        check(name + " no output", not os.path.exists(out) or
              (corrupt_pub and open(out, "rb").read() == marker))

    # truncated at various offsets
    for cut in (8, 12, 20, len(img) // 2, len(img) - 1, len(img) - 12):
        expect_reject(f"trunc_{cut}", img[:cut])

    # bad signature
    expect_reject("bad_sig", b"not a png at all" + img[8:])
    expect_reject("empty", b"")

    # corrupted CRC (flip a byte in a chunk's CRC field)
    bad = bytearray(img)
    # first CRC sits at offset 8+4+4+13+0 .. find IHDR CRC
    crc_off = 8 + 4 + 4 + 13
    bad[crc_off] ^= 0xFF
    expect_reject("bad_crc", bytes(bad))

    # trailing data after IEND
    expect_reject("trailing", img + b"\x00")
    expect_reject("trailing_png", img + pf.PNG_SIG)

    # tamper IDAT payload (zlib corruption)
    idat_off = None
    for off, typ, doff, length, total in pf.chunk_iter(img):
        if typ == b"IDAT":
            idat_off = doff + min(3, length - 1)
            break
    bad = bytearray(img)
    bad[idat_off] ^= 0x5A
    expect_reject("bad_idat", bytes(bad))

    # truncated IDAT chunk (declare longer than present)
    parsed = pf.parse_chunks(img)
    rebuilt = pf.PNG_SIG
    for i, (t, d) in enumerate(parsed):
        if t == b"IDAT":
            rebuilt += struct.pack(">I", len(d) + 5) + t + d
            rebuilt += struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
        else:
            rebuilt += pf._chunk(t, d)
    expect_reject("idat_truncated_chunk", rebuilt)

    # zlib stream ends early: replace IDAT with a valid stream carrying
    # only part of the rows
    raw = zlib.decompress(b"".join(d for t, d in parsed if t == b"IDAT"))
    short = zlib.compress(raw[:max(1, len(raw) // 3)])
    rebuilt = pf.PNG_SIG
    for t, d in parsed:
        if t == b"IDAT":
            rebuilt += pf._chunk(t, short if t == b"IDAT" else d)
        else:
            rebuilt += pf._chunk(t, d)
    expect_reject("zlib_short", rebuilt)

    # extra bytes inside the zlib stream after proper end
    good_idat = b"".join(d for t, d in parsed if t == b"IDAT")
    bloated = good_idat[:-8] + b"\x00" * 4 + good_idat[-8:]
    rebuilt = pf.PNG_SIG
    first = True
    for t, d in parsed:
        if t == b"IDAT":
            if first:
                rebuilt += pf._chunk(t, bloated)
                first = False
            # skip remaining IDATs
        else:
            rebuilt += pf._chunk(t, d)
    expect_reject("zlib_extra", rebuilt)

    # valid zlib stream that terminates normally but decompresses to MORE
    # than the pixel data declared by IHDR (extra whole row)
    raw_full = zlib.decompress(
        b"".join(d for t, d in parsed if t == b"IDAT"))
    over = zlib.compress(raw_full + b"\x00" * (w * 4 + 1))
    rebuilt = pf.PNG_SIG
    first = True
    for t, d in parsed:
        if t == b"IDAT":
            if first:
                rebuilt += pf._chunk(t, over)
                first = False
        else:
            rebuilt += pf._chunk(t, d)
    expect_reject("zlib_too_much_data", rebuilt)

    # valid zlib stream whose adler32 checksum is wrong (chunk CRC recomputed
    # so that libpng passes the chunk check and zlib itself must catch it)
    bad_adler = bytearray(good_idat)
    bad_adler[-1] ^= 0xFF
    rebuilt = pf.PNG_SIG
    first = True
    for t, d in parsed:
        if t == b"IDAT":
            if first:
                rebuilt += pf._chunk(t, bytes(bad_adler))
                first = False
        else:
            rebuilt += pf._chunk(t, d)
    expect_reject("zlib_bad_adler", rebuilt)

    # interlaced inputs must be validated just as strictly
    adam = pf.make_rgba(23, 19, px_basic, interlace=True)
    expect_reject("adam_trunc", adam[:len(adam) // 2])
    bad = bytearray(adam)
    for off, typ, doff, length, total in pf.chunk_iter(adam):
        if typ == b"IDAT":
            bad[doff + 2] ^= 0xFF
            break
    expect_reject("adam_bad_idat", bytes(bad))
    expect_reject("adam_trailing", adam + b"X")
    # interlaced palette with bad CRC
    pal_bad = bytearray(pf.make_palette(17, 11, lambda x, y: (x + y) % 4,
                                        palette[:4], trns=trns,
                                        interlace=True, bit_depth=2))
    pal_bad[8 + 4 + 4 + 13] ^= 0x01
    expect_reject("adampal_bad_crc", bytes(pal_bad))

    # missing IEND
    no_iend = img[:img.rfind(pf._chunk(b"IEND", b""))]
    expect_reject("no_iend", no_iend)

    # second IEND / junk chunk after IEND
    expect_reject("double_iend", img + pf._chunk(b"IEND", b""))
    expect_reject("junk_after_iend", img + pf._chunk(b"tEXt", b"x\x00y"))

    # unsupported color types / bit depths
    def ihdr_variant(ctype, depth, inter=0):
        ih = struct.pack(">IIBBBBB", 4, 4, depth, ctype, 0, 0, inter)
        body = b"\x00" * (4 * 4 * max(1, depth // 8) *
                          {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype, 1))
        return pf.rebuild([(b"IHDR", ih),
                           (b"IDAT", zlib.compress(body)),
                           (b"IEND", b"")])

    expect_reject("gray", ihdr_variant(0, 8))
    expect_reject("rgb", ihdr_variant(2, 8))
    expect_reject("rgba16", ihdr_variant(6, 16))
    expect_reject("grayalpha", ihdr_variant(4, 8))

    # dimensions out of range
    ih = struct.pack(">IIBBBBB", 8193, 4, 8, 6, 0, 0, 0)
    expect_reject("too_wide",
                  pf.rebuild([(b"IHDR", ih), (b"IDAT", zlib.compress(b"")),
                              (b"IEND", b"")]))
    ih = struct.pack(">IIBBBBB", 0, 4, 8, 6, 0, 0, 0)
    expect_reject("zero_w",
                  pf.rebuild([(b"IHDR", ih), (b"IDAT", zlib.compress(b"")),
                              (b"IEND", b"")]))

    # unknown critical chunk (uppercase first letter = critical per PNG)
    parsed = pf.parse_chunks(img)
    rebuilt = pf.rebuild([parsed[0]] + [(b"XXYZ", b"hello")] +
                         parsed[1:])
    expect_reject("unknown_critical", rebuilt)

    # unknown ancillary chunk (lowercase first letter) is tolerated/dropped
    rebuilt = pf.rebuild([parsed[0]] + [(b"xXYZ", b"hello")] +
                         parsed[1:])
    p_ua = write_fixture("unknown_anc.png", rebuilt)
    p_uao = os.path.join(TMP, "unknown_anc_out.png")
    r = run_cli(p_ua, p_uao)
    check("unknown ancillary accepted", r.returncode == 0, r.stderr)
    if r.returncode == 0:
        out_types = [t for t, _ in
                     pf.parse_chunks(open(p_uao, "rb").read())]
        check("unknown ancillary absent in output",
              out_types == [b"IHDR", b"IDAT", b"IEND"], str(out_types))

    # APNG markers rejected
    rebuilt = pf.rebuild([parsed[0], (b"acTL", struct.pack(">II", 2, 0))] +
                         parsed[1:])
    expect_reject("apng_actl", rebuilt)
    rebuilt = pf.rebuild(parsed[:-1] + [(b"fcTL", b"\x00" * 26)] +
                         [parsed[-1]])
    expect_reject("apng_fctl", rebuilt)

    # rectangle out of bounds / zero area: existing publish untouched
    expect_reject("rect_oob", img, [(w, 0, 1, 1)], corrupt_pub=True)
    expect_reject("rect_oob2", img, [(0, h, 1, 1)], corrupt_pub=True)
    expect_reject("rect_zero", img, [(0, 0, 0, 5)], corrupt_pub=True)

    # atomicity: a pre-existing publication must survive every failure mode
    sentinel_path = os.path.join(TMP, "sentinel.png")
    sentinel = b"UNTOUCHED-PUBLICATION-" + b"\x01" * 97
    with open(sentinel_path, "wb") as f:
        f.write(sentinel)
    atomic_cases = {
        "at_bad_sig": b"not png" + b"\x00" * 20,
        "at_trunc": img[:len(img) // 2],
        "at_bad_crc": bytes(bad),
        "at_trailing": img + b"\x00",
        "at_gray": ihdr_variant(0, 8),
        "at_critical": pf.rebuild([parsed[0]] + [(b"XXYZ", b"h")] +
                                  parsed[1:]),
    }
    for name, data in atomic_cases.items():
        ip = write_fixture(name + ".png", data)
        rr = run_cli(ip, sentinel_path)
        check(name + " rejected", rr.returncode != 0, rr.stderr)
        check(name + " publication preserved",
              open(sentinel_path, "rb").read() == sentinel)
    # an out-of-range rect on an otherwise valid image also must not publish
    rr = run_cli(p_in, sentinel_path, [(w + 1, 0, 1, 1)])
    check("at_rect rejected", rr.returncode != 0, rr.stderr)
    check("at_rect publication preserved",
          open(sentinel_path, "rb").read() == sentinel)
    # and a successful request DOES replace it atomically
    good_out = os.path.join(TMP, "sentinel_good.png")
    rr = run_cli(p_in, sentinel_path, [(1, 1, 2, 2)])
    check("replace rc", rr.returncode == 0, rr.stderr)
    check("replaced content differs",
          open(sentinel_path, "rb").read() != sentinel)
    decode_rgba_output(sentinel_path)  # must be a valid output
    os.unlink(sentinel_path)

    # failing source mid-stream (via batch driver below separately)
    print(f"\nfunctional checks passed: {PASS}, failures: {len(FAILURES)}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
