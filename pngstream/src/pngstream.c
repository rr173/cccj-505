/*
 * pngstream.c - see include/pngstream.h.
 *
 * Memory strategy
 * ---------------
 * An IDAT chunk may be larger than the whole memory budget (a 4096x8192
 * image can carry a >96 MiB single IDAT while only 64 MiB is available),
 * and no row may become visible before the chunk's CRC verifies.  Incoming
 * IDAT bytes are therefore spooled to an unlinked temporary file while the
 * CRC is accumulated incrementally.  Once the CRC matches, the spool is
 * streamed back through zlib and the PNG row filters in fixed-size buffers;
 * delivered rows live only during the callback.  Resident memory is a
 * handful of small buffers plus three scanlines (< 300 KiB worst case),
 * independent of chunk size.
 */
#include "pngstream.h"

#include <errno.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <zlib.h>

#define PNG_SIG_LEN 8
static const uint8_t PNG_SIG[PNG_SIG_LEN] = {
    0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a};

#define FOURCC(a, b, c, d)                                              \
    ((uint32_t)(uint8_t)(a) << 24 | (uint32_t)(uint8_t)(b) << 16 |     \
     (uint32_t)(uint8_t)(c) << 8 | (uint32_t)(uint8_t)(d))

#define CC_IHDR FOURCC('I', 'H', 'D', 'R')
#define CC_IDAT FOURCC('I', 'D', 'A', 'T')
#define CC_IEND FOURCC('I', 'E', 'N', 'D')

/* Fixed working buffers; never grow with image or chunk size. */
#define IN_CAP (64u * 1024u)
#define OUT_CAP (64u * 1024u)

enum phase {
    PH_SIG = 0,   /* 8-byte signature */
    PH_LEN,       /* 4-byte chunk length */
    PH_TYPE,      /* 4-byte chunk type */
    PH_DATA,      /* chunk data */
    PH_CRC        /* 4-byte CRC */
};

enum hdr_state {
    HS_BEFORE_IHDR = 0,
    HS_IHDR_DONE,
    HS_IEND_DONE
};

struct pngs_session {
    pngs_row_cb cb;
    void *user;

    enum phase phase;
    enum hdr_state hstate;
    pngs_status status;
    char errmsg[160];

    /* Header accumulator (len/type/crc all 4 bytes; signature 8). */
    uint8_t hdr[8];
    size_t hdr_used;

    /* Current chunk bookkeeping. */
    uint32_t chunk_len;
    uint32_t chunk_type;
    size_t data_have;
    uint32_t crc; /* running CRC over type + data */

    /* Parsed IHDR. */
    uint8_t ihdr[13];
    uint32_t width;
    uint32_t height;
    size_t stride; /* 1 + width * 4 */

    /* IDAT spool: unlinked file, reset between chunks. */
    char *spool_dir;
    int spool_fd;

    /* zlib inflate, created lazily for the first accepted IDAT. */
    int z_init;
    int z_ended;
    z_stream zs;
    uint8_t *inbuf;
    uint8_t *outbuf;

    /* Row assembly / unfiltering. */
    uint8_t *row_out;  /* filtered scanline being assembled */
    uint8_t *cur;      /* current reconstructed RGBA row */
    uint8_t *prev;     /* previous reconstructed RGBA row */
    size_t row_used;
    uint32_t row_count;
    int stream_trailing; /* non-empty IDAT bytes after zlib stream end */
};

/* ------------------------------------------------------------------ */
/* small helpers                                                       */
/* ------------------------------------------------------------------ */

static const char *chunk_name(uint32_t type, char out[5]) {
    out[0] = (char)(type >> 24);
    out[1] = (char)(type >> 16);
    out[2] = (char)(type >> 8);
    out[3] = (char)type;
    out[4] = '\0';
    return out;
}

static uint32_t be32(const uint8_t *p) {
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static pngs_status fail(pngs_session *s, pngs_status st, const char *fmt, ...) {
    if (s->status == PNGS_OK || s->status == PNGS_DONE) {
        va_list ap;
        va_start(ap, fmt);
        vsnprintf(s->errmsg, sizeof(s->errmsg), fmt, ap);
        va_end(ap);
        s->status = st;
    }
    if (s->spool_fd >= 0) {
        close(s->spool_fd);
        s->spool_fd = -1;
    }
    return st;
}

static int write_all(int fd, const uint8_t *p, size_t n) {
    while (n) {
        ssize_t w = write(fd, p, n);
        if (w > 0) {
            p += (size_t)w;
            n -= (size_t)w;
        } else if (w < 0 && errno == EINTR) {
            continue;
        } else {
            return -1;
        }
    }
    return 0;
}

static int open_spool(pngs_session *s) {
    static const char suffix[] = "/pngs-XXXXXX"; /* 12 chars + NUL */
    const char *dir = s->spool_dir ? s->spool_dir : "/tmp";
    size_t dlen = strlen(dir);
    char *path = malloc(dlen + sizeof(suffix));
    if (!path)
        return -1;
    memcpy(path, dir, dlen);
    memcpy(path + dlen, suffix, sizeof(suffix)); /* copies NUL too */

    int fd = mkstemp(path);
    int e = errno;
    /* Unlink immediately: storage is reclaimed on close/process exit. */
    if (fd >= 0)
        unlink(path);
    free(path);
    errno = e;
    return fd;
}

/* ------------------------------------------------------------------ */
/* PNG row unfiltering (color type 6, 8-bit, 4 bytes per sample)       */
/* ------------------------------------------------------------------ */

static uint8_t paeth(int a, int b, int c) {
    int p = a + b - c;
    int pa = abs(p - a);
    int pb = abs(p - b);
    int pc = abs(p - c);
    if (pa <= pb && pa <= pc)
        return (uint8_t)a;
    if (pb <= pc)
        return (uint8_t)b;
    return (uint8_t)c;
}

static pngs_status emit_row(pngs_session *s) {
    uint32_t bpp = 4;
    size_t rb = (size_t)s->width * 4;
    uint8_t filter = s->row_out[0];
    if (filter > 4)
        return fail(s, PNGS_FORMAT, "illegal filter type %u at row %u",
                    (unsigned)filter, (unsigned)s->row_count);
    if (s->row_count == s->height)
        return fail(s, PNGS_FORMAT, "more than %u rows in IDAT stream",
                    (unsigned)s->height);

    memcpy(s->cur, s->row_out + 1, rb);

    switch (filter) {
    case 0:
        break;
    case 1: /* Sub */
        for (size_t i = bpp; i < rb; i++)
            s->cur[i] = (uint8_t)(s->cur[i] + s->cur[i - bpp]);
        break;
    case 2: /* Up */
        for (size_t i = 0; i < rb; i++)
            s->cur[i] = (uint8_t)(s->cur[i] + s->prev[i]);
        break;
    case 3: /* Average */
        for (size_t i = 0; i < bpp; i++)
            s->cur[i] = (uint8_t)(s->cur[i] + (s->prev[i] >> 1));
        for (size_t i = bpp; i < rb; i++)
            s->cur[i] = (uint8_t)(s->cur[i] +
                                  (((unsigned)s->cur[i - bpp] +
                                    (unsigned)s->prev[i]) >> 1));
        break;
    default: /* 4: Paeth */
        for (size_t i = 0; i < bpp; i++)
            s->cur[i] = (uint8_t)(s->cur[i] + paeth(0, s->prev[i], 0));
        for (size_t i = bpp; i < rb; i++)
            s->cur[i] = (uint8_t)(s->cur[i] +
                                  paeth(s->cur[i - bpp], s->prev[i],
                                        s->prev[i - bpp]));
        break;
    }

    int rc = s->cb(s->row_count, s->cur, s->user);
    if (rc)
        return fail(s, PNGS_ABORTED, "row callback aborted at row %u",
                    (unsigned)s->row_count);

    uint8_t *tmp = s->prev;
    s->prev = s->cur;
    s->cur = tmp;
    s->row_count++;
    s->row_used = 0;
    return PNGS_OK;
}

/* Append decompressed bytes and emit every completed scanline. */
static pngs_status assemble(pngs_session *s, const uint8_t *p, size_t n) {
    while (n) {
        size_t room = s->stride - s->row_used;
        size_t take = n < room ? n : room;
        memcpy(s->row_out + s->row_used, p, take);
        s->row_used += take;
        p += take;
        n -= take;
        if (s->row_used == s->stride) {
            pngs_status st = emit_row(s);
            if (st != PNGS_OK)
                return st;
        }
    }
    return PNGS_OK;
}

/* ------------------------------------------------------------------ */
/* Accepted-IDAT processing                                            */
/* ------------------------------------------------------------------ */

static pngs_status ensure_workbufs(pngs_session *s) {
    if (!s->inbuf) {
        s->inbuf = malloc(IN_CAP);
        s->outbuf = malloc(OUT_CAP);
        if (!s->inbuf || !s->outbuf)
            return fail(s, PNGS_NOMEM, "out of memory allocating buffers");
    }
    if (!s->z_init) {
        s->zs.zalloc = Z_NULL;
        s->zs.zfree = Z_NULL;
        s->zs.opaque = Z_NULL;
        int r = inflateInit2(&s->zs, 15); /* zlib wrapper */
        if (r != Z_OK)
            return fail(s, PNGS_NOMEM, "inflateInit2 failed: %d", r);
        s->z_init = 1;
    }
    return PNGS_OK;
}

/* Stream the spooled IDAT through inflate and the row assembler. */
static pngs_status process_spool(pngs_session *s) {
    if (s->spool_fd < 0)
        return PNGS_OK; /* zero-length IDAT */
    /* Data after stream end is flagged for finish(); just drop spool. */
    if (s->z_ended) {
        close(s->spool_fd);
        s->spool_fd = -1;
        return PNGS_OK;
    }

    pngs_status st = ensure_workbufs(s);
    if (st != PNGS_OK)
        return st;

    if (lseek(s->spool_fd, 0, SEEK_SET) < 0)
        return fail(s, PNGS_IO, "spool seek failed: %s", strerror(errno));

    int ended_here = 0;
    for (;;) {
        ssize_t n = read(s->spool_fd, s->inbuf, IN_CAP);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return fail(s, PNGS_IO, "spool read failed: %s",
                        strerror(errno));
        }
        if (n == 0)
            break;

        s->zs.next_in = s->inbuf;
        s->zs.avail_in = (uInt)n;
        do {
            s->zs.next_out = s->outbuf;
            s->zs.avail_out = (uInt)OUT_CAP;
            int r = inflate(&s->zs, Z_NO_FLUSH);
            size_t produced = OUT_CAP - s->zs.avail_out;
            if (produced) {
                st = assemble(s, s->outbuf, produced);
                if (st != PNGS_OK)
                    return st;
            }
            if (r == Z_STREAM_END) {
                s->z_ended = 1;
                ended_here = 1;
                if (s->zs.avail_in != 0)
                    return fail(s, PNGS_FORMAT,
                                "trailing bytes after zlib stream");
                /* Any further spool byte is garbage after the stream. */
                ssize_t more = read(s->spool_fd, s->inbuf, 1);
                if (more > 0)
                    return fail(s, PNGS_FORMAT,
                                "trailing bytes after zlib stream");
                if (more < 0)
                    return fail(s, PNGS_IO, "spool read failed: %s",
                                strerror(errno));
                break;
            }
            /* Z_BUF_ERROR only means "no progress: feed more input";
             * it is not a data error. Everything else that is not Z_OK
             * (Z_NEED_DICT, Z_DATA_ERROR, Z_STREAM_ERROR, Z_MEM_ERROR)
             * is a genuine failure. */
            if (r == Z_BUF_ERROR)
                break;
            if (r != Z_OK)
                return fail(s, PNGS_FORMAT, "zlib data error %d", r);
        } while (s->zs.avail_out == 0);

        if (ended_here)
            break;
    }

    /* The spool is per-chunk: close it so the next IDAT starts fresh. */
    close(s->spool_fd);
    s->spool_fd = -1;
    return PNGS_OK;
}

/* ------------------------------------------------------------------ */
/* IHDR                                                                */
/* ------------------------------------------------------------------ */

static pngs_status accept_ihdr(pngs_session *s) {
    const uint8_t *p = s->ihdr;
    s->width = be32(p);
    s->height = be32(p + 4);
    uint8_t bit_depth = p[8];
    uint8_t color_type = p[9];
    uint8_t compression = p[10];
    uint8_t filter_method = p[11];
    uint8_t interlace = p[12];

    if (s->width == 0 || s->width > 8192 || s->height == 0 ||
        s->height > 8192)
        return fail(s, PNGS_FORMAT, "IHDR dimensions %ux%u out of range",
                    (unsigned)s->width, (unsigned)s->height);
    if (bit_depth != 8)
        return fail(s, PNGS_FORMAT, "unsupported bit depth %u",
                    (unsigned)bit_depth);
    if (color_type != 6)
        return fail(s, PNGS_FORMAT, "unsupported color type %u",
                    (unsigned)color_type);
    if (compression != 0 || filter_method != 0)
        return fail(s, PNGS_FORMAT, "unsupported compression/filter method");
    if (interlace != 0)
        return fail(s, PNGS_FORMAT, "interlaced PNG not supported");

    s->stride = 1 + (size_t)s->width * 4;
    size_t rb = (size_t)s->width * 4;
    s->row_out = malloc(s->stride);
    s->cur = calloc(1, rb);
    s->prev = calloc(1, rb);
    if (!s->row_out || !s->cur || !s->prev)
        return fail(s, PNGS_NOMEM, "out of memory allocating scanlines");

    s->hstate = HS_IHDR_DONE;
    return PNGS_OK;
}

/* A chunk whose CRC matched. */
static pngs_status accept_chunk(pngs_session *s) {
    if (s->chunk_type == CC_IHDR) {
        return accept_ihdr(s);
    }
    if (s->chunk_type == CC_IDAT) {
        /*
         * Bytes after the zlib stream's end are invalid, but empty IDATs
         * are legal and the structural verdict is finalized at finish();
         * remember the condition instead of failing the feed outright.
         */
        if (s->z_ended && s->chunk_len > 0)
            s->stream_trailing = 1;
        pngs_status st = process_spool(s);
        return st;
    }
    /* IEND: length 0 was enforced when the header was parsed. */
    s->hstate = HS_IEND_DONE;
    s->status = PNGS_DONE;
    return PNGS_DONE;
}

/* ------------------------------------------------------------------ */
/* public API                                                          */
/* ------------------------------------------------------------------ */

pngs_session *pngs_new(pngs_row_cb cb, void *user, const char *spool_dir) {
    if (!cb)
        return NULL;
    pngs_session *s = calloc(1, sizeof(*s));
    if (!s)
        return NULL;
    s->cb = cb;
    s->user = user;
    s->spool_fd = -1;
    s->phase = PH_SIG;
    s->status = PNGS_OK;
    if (spool_dir && *spool_dir) {
        s->spool_dir = strdup(spool_dir);
        if (!s->spool_dir) {
            free(s);
            return NULL;
        }
    }
    return s;
}

/*
 * Append up to n bytes to hdr[] starting at hdr_used.  Returns the
 * number consumed; when the field is complete hdr_used is reset so the
 * caller owns hdr[] and must consume it before the next field.
 */
static size_t fill_hdr(pngs_session *s, const uint8_t *p, size_t n,
                       size_t need) {
    size_t take = n < need - s->hdr_used ? n : need - s->hdr_used;
    memcpy(s->hdr + s->hdr_used, p, take);
    s->hdr_used += take;
    if (s->hdr_used == need)
        s->hdr_used = 0;
    return take;
}

pngs_status pngs_feed(pngs_session *s, const uint8_t *data, size_t len) {
    if (s->status == PNGS_FORMAT || s->status == PNGS_NOMEM ||
        s->status == PNGS_IO || s->status == PNGS_ABORTED)
        return s->status;
    /* IEND already accepted: any further byte makes the image invalid. */
    if (s->status == PNGS_DONE && len > 0)
        return fail(s, PNGS_FORMAT, "trailing bytes after IEND");

    const uint8_t *p = data;
    size_t left = len;

    /*
     * Each iteration handles exactly one phase.  A phase either exhausts
     * the input (state is saved and we return) or completes and performs
     * its own transition, so no phase ever observes bytes meant for the
     * next one.
     */
    while (left > 0) {
        switch (s->phase) {
        case PH_SIG: {
            size_t n = fill_hdr(s, p, left, PNG_SIG_LEN);
            p += n;
            left -= n;
            if (s->hdr_used != 0) /* partial signature */
                return s->status;
            if (memcmp(s->hdr, PNG_SIG, PNG_SIG_LEN) != 0)
                return fail(s, PNGS_FORMAT, "bad PNG signature");
            s->phase = PH_LEN;
            break;
        }

        case PH_LEN: {
            size_t n = fill_hdr(s, p, left, 4);
            p += n;
            left -= n;
            if (s->hdr_used != 0) /* partial length field */
                return s->status;
            s->chunk_len = be32(s->hdr);
            s->data_have = 0;
            s->phase = PH_TYPE;
            break;
        }

        case PH_TYPE: {
            size_t n = fill_hdr(s, p, left, 4);
            p += n;
            left -= n;
            if (s->hdr_used != 0)
                return s->status;
            s->chunk_type = be32(s->hdr);

            /* Order and structural checks decidable before any data. */
            if (s->hstate == HS_BEFORE_IHDR) {
                if (s->chunk_type != CC_IHDR)
                    return fail(s, PNGS_FORMAT,
                                "first chunk is not IHDR");
                if (s->chunk_len != 13)
                    return fail(s, PNGS_FORMAT,
                                "IHDR length is %u, expected 13",
                                (unsigned)s->chunk_len);
            } else if (s->chunk_type != CC_IDAT &&
                       s->chunk_type != CC_IEND) {
                return fail(s, PNGS_FORMAT,
                            "unexpected chunk (only IDAT/IEND allowed)");
            }
            if (s->chunk_type == CC_IEND && s->chunk_len != 0)
                return fail(s, PNGS_FORMAT, "IEND must be empty");
            /* CRC covers type + data; seed with the type bytes now. */
            s->crc = (uint32_t)crc32(0L, s->hdr, 4);
            s->phase = PH_DATA;
            break;
        }

        case PH_DATA: {
            size_t remaining = (size_t)s->chunk_len - s->data_have;
            if (remaining == 0) {
                s->phase = PH_CRC;
                break; /* let the next iteration consume CRC bytes */
            }
            size_t n = left < remaining ? left : remaining;

            if (s->chunk_type == CC_IHDR) {
                memcpy(s->ihdr + s->data_have, p, n);
            } else if (s->chunk_type == CC_IDAT) {
                if (s->spool_fd < 0) {
                    s->spool_fd = open_spool(s);
                    if (s->spool_fd < 0)
                        return fail(s, PNGS_IO,
                                    "cannot create spool: %s",
                                    strerror(errno));
                }
                if (write_all(s->spool_fd, p, n) != 0)
                    return fail(s, PNGS_IO, "spool write failed: %s",
                                strerror(errno));
            }
            /* IEND data length is 0; nothing else reaches here. */

            s->crc = (uint32_t)crc32(s->crc, p, (uInt)n);
            s->data_have += n;
            p += n;
            left -= n;
            if (s->data_have < s->chunk_len)
                return s->status;
            s->phase = PH_CRC;
            break;
        }

        case PH_CRC: {
            size_t n = fill_hdr(s, p, left, 4);
            p += n;
            left -= n;
            if (s->hdr_used != 0)
                return s->status;
            if (be32(s->hdr) != s->crc) {
                char name[5];
                return fail(s, PNGS_FORMAT,
                            "CRC mismatch in chunk %.4s",
                            chunk_name(s->chunk_type, name));
            }
            pngs_status st = accept_chunk(s);
            if (st != PNGS_OK && st != PNGS_DONE)
                return st;
            if (s->hstate == HS_IEND_DONE) {
                /* IEND accepted: nothing may follow. */
                if (left > 0)
                    return fail(s, PNGS_FORMAT,
                                "trailing bytes after IEND");
                return PNGS_DONE;
            }
            s->phase = PH_LEN;
            break;
        }
        }
    }
    return s->status;
}

pngs_status pngs_finish(pngs_session *s) {
    if (s->status != PNGS_OK && s->status != PNGS_DONE)
        return s->status;
    if (s->hstate != HS_IEND_DONE)
        return fail(s, PNGS_FORMAT,
                    "input ended before the PNG structure was complete");
    if (!s->z_init || !s->z_ended)
        return fail(s, PNGS_FORMAT,
                    "IDAT does not contain a complete zlib stream");
    if (s->stream_trailing)
        return fail(s, PNGS_FORMAT,
                    "IDAT carries bytes after the zlib stream");
    if (s->row_used != 0)
        return fail(s, PNGS_FORMAT, "truncated final scanline");
    if (s->row_count != s->height)
        return fail(s, PNGS_FORMAT,
                    "zlib stream yields %u rows, expected %u",
                    (unsigned)s->row_count, (unsigned)s->height);
    return PNGS_DONE;
}

const char *pngs_error(const pngs_session *s) {
    static const char *const names[] = {
        [PNGS_OK] = "ok",
        [PNGS_DONE] = "done",
        [PNGS_FORMAT] = "format error",
        [PNGS_NOMEM] = "out of memory",
        [PNGS_IO] = "i/o error",
        [PNGS_ABORTED] = "aborted by callback",
    };
    if (s->errmsg[0])
        return s->errmsg;
    return names[s->status];
}

void pngs_close(pngs_session *s) {
    if (!s)
        return;
    if (s->spool_fd >= 0)
        close(s->spool_fd);
    if (s->z_init)
        inflateEnd(&s->zs);
    free(s->inbuf);
    free(s->outbuf);
    free(s->row_out);
    free(s->cur);
    free(s->prev);
    free(s->spool_dir);
    free(s);
}
