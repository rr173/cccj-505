"""Minimal, dependency-free PNG fixture builder for pnr tests."""
import struct
import zlib

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def _chunk(typ, data):
    return (struct.pack(">I", len(data)) + typ + data +
            struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF))


def _filter_rows(raw_rows):
    out = bytearray()
    for row in raw_rows:
        out.append(0)  # filter type None
        out.extend(row)
    return bytes(out)


def _adam7_split(width, height, raw_rows, pixel_len, stride=None):
    """Yield (pass_index, pass_width, pass_height, pass_raw_bytes)."""
    if stride is None:
        stride = pixel_len * width
    starts = [(0, 0), (4, 0), (0, 4), (2, 0), (0, 2), (1, 0), (0, 1)]
    xinc = (8, 8, 4, 4, 2, 2, 1)
    yinc = (8, 8, 8, 4, 4, 2, 2)
    for p in range(7):
        xs, ys = starts[p]
        cols = (width - xs + xinc[p] - 1) // xinc[p] if width > xs else 0
        rows = (height - ys + yinc[p] - 1) // yinc[p] if height > ys else 0
        if cols == 0 or rows == 0:
            continue
        buf = bytearray()
        for r in range(rows):
            y = ys + r * yinc[p]
            base = y * stride
            buf.append(0)
            for c in range(cols):
                x = xs + c * xinc[p]
                off = base + x * pixel_len
                buf.extend(raw_rows[off:off + pixel_len])
        yield p, cols, rows, bytes(buf)


def make_rgba(width, height, pixel_fn, interlace=False, level=6):
    """pixel_fn(x, y) -> 4-tuple. Returns complete PNG bytes."""
    raw_rows = []
    for y in range(height):
        row = bytearray(width * 4)
        for x in range(width):
            r, g, b, a = pixel_fn(x, y)
            row[x * 4:x * 4 + 4] = bytes((r, g, b, a))
        raw_rows.append(bytes(row))
    raw = b"".join(b"\x00" + row for row in raw_rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0,
                       1 if interlace else 0)
    parts = [PNG_SIG, _chunk(b"IHDR", ihdr)]
    if not interlace:
        parts.append(_chunk(b"IDAT", zlib.compress(raw, level)))
    else:
        stream = zlib.compressobj(level)
        for p, cols, rows, pbuf in _adam7_split(width, height,
                                                 b"".join(raw_rows), 4):
            parts.append(_chunk(b"IDAT", stream.compress(pbuf)))
        parts.append(_chunk(b"IDAT", stream.flush()))
    parts.append(_chunk(b"IEND", b""))
    return b"".join(parts)


def make_palette(width, height, index_fn, palette, trns=None,
                 interlace=False, bit_depth=8, level=6):
    """index_fn(x,y)->palette index. palette: list of (r,g,b). trns: bytes."""
    n = len(palette)
    assert bit_depth in (1, 2, 4, 8) and (1 << bit_depth) >= n
    packed_rows = []
    for y in range(height):
        if bit_depth == 8:
            packed_rows.append(bytes(index_fn(x, y) for x in range(width)))
        else:
            per = 8 // bit_depth
            row = bytearray((width + per - 1) // per)
            mask = (1 << bit_depth) - 1
            for x in range(width):
                v = index_fn(x, y) & mask
                byte = x // per
                shift = (per - 1 - (x % per)) * bit_depth
                row[byte] |= v << shift
            packed_rows.append(bytes(row))
    plte = b"".join(bytes(c) for c in palette)
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, 3, 0, 0,
                       1 if interlace else 0)
    parts = [PNG_SIG, _chunk(b"IHDR", ihdr), _chunk(b"PLTE", plte)]
    if trns is not None:
        parts.append(_chunk(b"tRNS", trns))
    if not interlace:
        raw = b"".join(b"\x00" + r for r in packed_rows)
        parts.append(_chunk(b"IDAT", zlib.compress(raw, level)))
    else:
        stream = zlib.compressobj(level)
        for p in range(7):
            cols = (width - _ADAM7_STARTS[p][0] + _XINC[p] - 1) // _XINC[p] \
                if width > _ADAM7_STARTS[p][0] else 0
            rows = (height - _ADAM7_STARTS[p][1] + _YINC[p] - 1) // _YINC[p] \
                if height > _ADAM7_STARTS[p][1] else 0
            if cols == 0 or rows == 0:
                continue
            pass_stride = (cols * bit_depth + 7) // 8
            per = 8 // bit_depth
            mask = (1 << bit_depth) - 1
            repacked = bytearray()
            for r in range(rows):
                row = bytearray(pass_stride)
                for c in range(cols):
                    v = index_fn(starts_x(p, c), starts_y(p, r)) & mask
                    shift = (per - 1 - (c % per)) * bit_depth
                    row[c // per] |= v << shift
                repacked.append(0)
                repacked.extend(row)
            parts.append(_chunk(b"IDAT", stream.compress(bytes(repacked))))
        parts.append(_chunk(b"IDAT", stream.flush()))
    parts.append(_chunk(b"IEND", b""))
    return b"".join(parts)


_ADAM7_STARTS = [(0, 0), (4, 0), (0, 4), (2, 0), (0, 2), (1, 0), (0, 1)]
_XINC = (8, 8, 4, 4, 2, 2, 1)
_YINC = (8, 8, 8, 4, 4, 2, 2)


def starts_x(p, c):
    return _ADAM7_STARTS[p][0] + c * _XINC[p]


def starts_y(p, r):
    return _ADAM7_STARTS[p][1] + r * _YINC[p]


def chunk_iter(data):
    """Yield (offset, type, chunk_data_offset, length, total_len)."""
    assert data[:8] == PNG_SIG
    pos = 8
    while pos + 8 <= len(data):
        length, = struct.unpack(">I", data[pos:pos + 4])
        typ = data[pos + 4:pos + 8]
        total = 12 + length
        yield pos, typ, pos + 8, length, total
        if typ == b"IEND":
            return
        pos += total


def rebuild(chunks):
    """chunks: list of (type, data)."""
    return PNG_SIG + b"".join(_chunk(t, d) for t, d in chunks)


def parse_chunks(data):
    out = []
    for off, typ, doff, length, total in chunk_iter(data):
        out.append((typ, data[doff:doff + length]))
    return out
