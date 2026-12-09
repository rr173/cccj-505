/*
 * png_redact.c - streaming PNG redaction and atomic publication.
 *
 * Pipeline:
 *
 *   1. Strictly validate the single input PNG (signature, IHDR, every chunk
 *      CRC, exact zlib termination, exact IEND, no trailing bytes) with libpng's
 *      sequential reader.  Only static 8-bit RGBA and palette (with optional
 *      tRNS) images up to 8192 px per side are accepted.
 *   2. Decode rows into RGBA8 form and write them into an unlinked temporary
 *      backing file.  For Adam7 images each pass row is scattered into its
 *      final raster positions using the standard Adam7 mapping.  At most one
 *      full image row is held in memory.
 *   3. Re-read the backing file one row at a time, paint every requested
 *      rectangle with opaque black, and encode a non-interlaced RGBA8 PNG
 *      containing only IHDR/IDAT/IEND into a temporary file in the publication
 *      directory.
 *   4. fsync and rename into place.  Nothing at the publication path is
 *      touched until the whole output is complete.
 *
 * libpng memory is bounded by a custom allocator (64 MiB) on top of the
 * process's small fixed footprint, keeping peak RSS well under 128 MiB even
 * for an 8192x8192 input.
 */

#include "png_redact.h"

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <png.h>
#include <setjmp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

/*
 * Hard ceiling on memory handed to libpng.  The process's own fixed
 * allocations (one image row, small row buffers, structs) stay far below the
 * remaining budget to the 128 MiB process-wide requirement.
 */
#define PNR_PNG_ALLOC_LIMIT (64u * 1024u * 1024u)
#define PNR_IO_CHUNK 4096u

/* Maximum raw raster: 8192 * 8192 * 4 bytes. */
#define PNR_MAX_RASTER ((uint64_t)PNR_MAX_DIM * PNR_MAX_DIM * 4u)

#ifndef PNR_TMPDIR_DEFAULT
#define PNR_TMPDIR_DEFAULT "/tmp"
#endif

const char *
pnr_strerror(pnr_status st)
{
    switch (st) {
    case PNR_OK:         return "ok";
    case PNR_ERR_PARAM:  return "invalid argument";
    case PNR_ERR_FORMAT: return "unsupported or malformed PNG";
    case PNR_ERR_IO:     return "input/output error";
    case PNR_ERR_NOMEM:  return "out of memory";
    case PNR_ERR_INTERNAL: return "internal error";
    }
    return "unknown error";
}

/* ------------------------------------------------------------------------- */
/* In-memory convenience source                                              */
/* ------------------------------------------------------------------------- */

typedef struct {
    pnr_source base;
    const unsigned char *data;
    size_t len;
    size_t pos;
} mem_source;

static int
mem_read(pnr_source *src, void *buf, size_t len)
{
    mem_source *ms = (mem_source *)src;
    size_t avail = ms->len - ms->pos;

    if (len == 0)
        return 1;
    /* An in-memory source cannot have a transport failure: reaching the
     * buffer end is plain EOF, which the reader maps to truncation. */
    if (avail == 0 || len > avail)
        return 0;
    memcpy(buf, ms->data + ms->pos, len);
    ms->pos += len;
    return 1;
}

pnr_source *
pnr_source_from_memory(const void *data, size_t len)
{
    mem_source *ms;

    if (data == NULL && len != 0)
        return NULL;
    ms = (mem_source *)calloc(1, sizeof(*ms));
    if (ms == NULL)
        return NULL;
    ms->base.read_fn = mem_read;
    ms->base.ctx = ms;
    ms->data = (const unsigned char *)data;
    ms->len = len;
    return &ms->base;
}

/* ------------------------------------------------------------------------- */
/* Per-request state                                                         */
/* ------------------------------------------------------------------------- */

typedef struct {
    /* input */
    pnr_source *src;
    int src_failed;          /* the source callback reported an I/O error */
    int src_eof;             /* clean end of input observed */

    /* bounded libpng allocator state */
    size_t alloc_cur;
    size_t alloc_peak;

    /* libpng error bridge */
    jmp_buf jmp;
    int jmp_ready;
    pnr_status pending;      /* status to surface after a longjmp */
    char errmsg[160];

    /* image properties, valid after IHDR processing */
    uint32_t width;
    uint32_t height;
    int interlaced;
    size_t rowbytes;         /* RGBA8 row size after transforms */

    /* temporary raster backing file */
    int rast_fd;
    char *rast_name;         /* malloc'd path, unlinked on creation */
    size_t rast_size;

    /* row buffers (kept here, not in setjmp-scoped locals) */
    unsigned char *row;
    unsigned char *full_row;

    /* publication */
    const char *publish_path;
    int out_fd;
    char *out_name;
} worker;

static void
worker_set_error(worker *w, pnr_status st, const char *msg)
{
    w->pending = st;
    if (msg != NULL && msg[0] != '\0') {
        size_t n = strlen(msg);
        if (n >= sizeof(w->errmsg))
            n = sizeof(w->errmsg) - 1;
        memcpy(w->errmsg, msg, n);
        w->errmsg[n] = '\0';
    }
}

/* Update only the diagnostic message, preserving the recorded status. */
static void
worker_set_error_msg_only(worker *w, const char *msg)
{
    if (msg != NULL && msg[0] != '\0') {
        size_t n = strlen(msg);
        if (n >= sizeof(w->errmsg))
            n = sizeof(w->errmsg) - 1;
        memcpy(w->errmsg, msg, n);
        w->errmsg[n] = '\0';
    }
}

/* ------------------------------------------------------------------------- */
/* Bounded allocator passed to libpng                                        */
/* ------------------------------------------------------------------------- */

typedef struct {
    size_t cur;
    size_t peak;
} alloc_state;

/* Each allocation carries an 8-byte size header. */
static void *
bounded_malloc(png_structp png_ptr, png_alloc_size_t size)
{
    alloc_state *as;
    unsigned char *block;
    size_t total;

    as = (alloc_state *)png_get_mem_ptr(png_ptr);
    if (size == 0 || size > PTRDIFF_MAX - sizeof(uint64_t) - 64)
        return NULL;
    total = (size_t)size + sizeof(uint64_t);
    if (as->cur > PNR_PNG_ALLOC_LIMIT ||
        total > PNR_PNG_ALLOC_LIMIT - as->cur)
        return NULL;

    block = (unsigned char *)malloc(total);
    if (block == NULL)
        return NULL;
    memcpy(block, &total, sizeof(uint64_t));
    as->cur += total;
    if (as->cur > as->peak)
        as->peak = as->cur;
    return block + sizeof(uint64_t);
}

static void
bounded_free(png_structp png_ptr, void *ptr)
{
    alloc_state *as;
    unsigned char *block;
    size_t total;

    if (ptr == NULL)
        return;
    as = (alloc_state *)png_get_mem_ptr(png_ptr);
    block = (unsigned char *)ptr - sizeof(uint64_t);
    memcpy(&total, block, sizeof(uint64_t));
    if (total <= as->cur)
        as->cur -= total;
    free(block);
}

/* ------------------------------------------------------------------------- */
/* libpng error/warning bridge                                               */
/* ------------------------------------------------------------------------- */

static void PNGAPI
libpng_error(png_structp png_ptr, png_const_charp msg)
{
    worker *w = (worker *)png_get_error_ptr(png_ptr);

    /* An I/O callback may already have recorded the more specific PNR_ERR_IO
     * (a transport failure) before calling png_error; do not downgrade it to
     * a format error. */
    if (w->pending != PNR_ERR_IO)
        worker_set_error(w, PNR_ERR_FORMAT, msg);
    else if (msg != NULL && msg[0] != '\0')
        worker_set_error_msg_only(w, msg);
    if (w->jmp_ready)
        longjmp(w->jmp, 1);
    /* Defensive: never return from a fatal error handler. */
    abort();
}

static void PNGAPI
libpng_warning(png_structp png_ptr, png_const_charp msg)
{
    /* This service treats every libpng warning as a rejection. */
    libpng_error(png_ptr, msg);
}

/* ------------------------------------------------------------------------- */
/* libpng I/O callbacks                                                      */
/* ------------------------------------------------------------------------- */

static void PNGAPI
src_read(png_structp png_ptr, png_bytep data, png_size_t length)
{
    worker *w = (worker *)png_get_io_ptr(png_ptr);
    size_t off = 0;

    while (off < length) {
        size_t want = length - off;
        int r;

        if (want > PNR_IO_CHUNK)
            want = PNR_IO_CHUNK;
        r = w->src->read_fn(w->src, data + off, want);
        if (r < 0) {
            w->src_failed = 1;
            worker_set_error(w, PNR_ERR_IO, "source read failure");
            png_error(png_ptr, "source read failure");
        }
        if (r == 0) {
            /* Unexpected end of input. */
            worker_set_error(w, PNR_ERR_FORMAT, "truncated PNG input");
            png_error(png_ptr, "truncated PNG input");
        }
        off += want;
    }
}

static void PNGAPI
noop_flush(png_structp png_ptr)
{
    (void)png_ptr;
}

static void PNGAPI
fd_write(png_structp png_ptr, png_bytep data, png_size_t length)
{
    worker *w = (worker *)png_get_io_ptr(png_ptr);
    size_t off = 0;

    while (off < length) {
        ssize_t n = write(w->out_fd, data + off, length - off);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            worker_set_error(w, PNR_ERR_IO, "write failure");
            png_error(png_ptr, "write failure");
        }
        if (n == 0) {
            worker_set_error(w, PNR_ERR_IO, "short write");
            png_error(png_ptr, "short write");
        }
        off += (size_t)n;
    }
}

/* ------------------------------------------------------------------------- */
/* Chunk policy                                                              */
/* ------------------------------------------------------------------------- */

static int PNGAPI
user_chunk_cb(png_structp png_ptr, png_unknown_chunkp chunk)
{
    worker *w = (worker *)png_get_user_chunk_ptr(png_ptr);

    /* Reject APNG animation structures explicitly. */
    if (memcmp(chunk->name, "acTL", 4) == 0 ||
        memcmp(chunk->name, "fcTL", 4) == 0 ||
        memcmp(chunk->name, "fdAT", 4) == 0) {
        worker_set_error(w, PNR_ERR_FORMAT,
                         "animated PNGs are not supported");
        png_chunk_error(png_ptr, "animated PNGs are not supported");
    }

    /* Unknown ancillary chunks: discard (CRC was already verified). */
    if (chunk->name[0] >= 'a' && chunk->name[0] <= 'z')
        return 1;

    /* Unknown critical chunk: the image is out of scope. */
    worker_set_error(w, PNR_ERR_FORMAT,
                     "unsupported critical chunk in PNG");
    png_chunk_error(png_ptr, "unsupported critical chunk in PNG");
    return -1;
}

/* Known ancillary chunks that carry no usable RGBA8 pixel information. */
static const png_byte discard_ancillary[][5] = {
    { 'b','K','G','D', 0 }, { 'c','H','R','M', 0 },
    { 'g','A','M','A', 0 }, { 'h','I','S','T', 0 },
    { 'i','C','C','P', 0 }, { 'i','T','X','t', 0 },
    { 'o','F','F','s', 0 }, { 'p','C','A','L', 0 },
    { 'p','H','Y','s', 0 }, { 's','B','I','T', 0 },
    { 's','C','A','L', 0 }, { 's','P','L','T', 0 },
    { 's','R','G','B', 0 }, { 's','T','E','R', 0 },
    { 't','E','X','t', 0 }, { 't','I','M','E', 0 },
    { 'z','T','X','t', 0 }, { 'e','X','I','f', 0 },
    { 'c','I','C','P', 0 }, { 'm','D','C','v', 0 }
};

/* ------------------------------------------------------------------------- */
/* Local helpers                                                             */
/* ------------------------------------------------------------------------- */

static pnr_status
full_pread(int fd, void *buf, size_t len, off_t off)
{
    unsigned char *p = (unsigned char *)buf;
    size_t done = 0;

    while (done < len) {
        ssize_t n = pread(fd, p + done, len - done, off + (off_t)done);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return PNR_ERR_IO;
        }
        if (n == 0)
            return PNR_ERR_IO;
        done += (size_t)n;
    }
    return PNR_OK;
}

static pnr_status
full_pwrite(int fd, const void *buf, size_t len, off_t off)
{
    const unsigned char *p = (const unsigned char *)buf;
    size_t done = 0;

    while (done < len) {
        ssize_t n = pwrite(fd, p + done, len - done, off + (off_t)done);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return PNR_ERR_IO;
        }
        if (n == 0)
            return PNR_ERR_IO;
        done += (size_t)n;
    }
    return PNR_OK;
}

static pnr_status
validate_rects(uint32_t width, uint32_t height,
               const pnr_rect *rects, size_t num_rects)
{
    size_t i;

    for (i = 0; i < num_rects; i++) {
        const pnr_rect *r = &rects[i];
        uint64_t x2 = (uint64_t)r->x + r->w;
        uint64_t y2 = (uint64_t)r->y + r->h;

        if (r->w == 0 || r->h == 0 ||
            x2 > width || y2 > height)
            return PNR_ERR_PARAM;
    }
    return PNR_OK;
}

/* Paint rectangles intersecting image row y onto an RGBA8 row. */
static void
apply_rects(unsigned char *row, uint32_t y,
            const pnr_rect *rects, size_t num_rects)
{
    size_t i;

    for (i = 0; i < num_rects; i++) {
        const pnr_rect *r = &rects[i];
        uint32_t x, end;

        if (y < r->y || y >= r->y + r->h)
            continue;
        end = r->x + r->w;
        for (x = r->x; x < end; x++) {
            unsigned char *px = row + (size_t)x * 4u;
            px[0] = 0;
            px[1] = 0;
            px[2] = 0;
            px[3] = 255;
        }
    }
}

static pnr_status
make_temp_file(const char *dir, const char *prefix, int *fd_out,
               char **name_out)
{
    const char *d = (dir != NULL && dir[0] != '\0') ? dir : PNR_TMPDIR_DEFAULT;
    char *path;
    size_t need;
    int fd;

    need = strlen(d) + 1 + strlen(prefix) + 16;
    path = (char *)malloc(need);
    if (path == NULL)
        return PNR_ERR_NOMEM;
    snprintf(path, need, "%s/%sXXXXXX", d, prefix);

    fd = mkstemp(path);
    if (fd < 0) {
        free(path);
        return PNR_ERR_IO;
    }
    if (fchmod(fd, 0644) != 0) {
        close(fd);
        unlink(path);
        free(path);
        return PNR_ERR_IO;
    }
    *fd_out = fd;
    *name_out = path;
    return PNR_OK;
}

/* Create a temp file in the directory that will hold the published file,
 * guaranteeing the final rename is atomic (same filesystem). */
static pnr_status
make_temp_file_parent(const char *publish_path, const char *prefix,
                      int *fd_out, char **name_out)
{
    char *copy;
    char *slash;
    pnr_status st;

    copy = strdup(publish_path);
    if (copy == NULL)
        return PNR_ERR_NOMEM;
    slash = strrchr(copy, '/');
    if (slash == NULL) {
        free(copy);
        return make_temp_file(".", prefix, fd_out, name_out);
    }
    if (slash == copy)
        copy[1] = '\0';
    else
        *slash = '\0';

    st = make_temp_file(copy, prefix, fd_out, name_out);
    free(copy);
    return st;
}

/* fsync the directory of a path so the rename is durable. */
static void
fsync_parent_dir(const char *path)
{
    char *copy;
    char *slash;
    int dfd;

    copy = strdup(path);
    if (copy == NULL)
        return;
    slash = strrchr(copy, '/');
    if (slash == NULL) {
        free(copy);
        return;
    }
    if (slash == copy)
        copy[1] = '\0';
    else
        *slash = '\0';
    dfd = open(copy, O_RDONLY | O_DIRECTORY);
    if (dfd >= 0) {
        (void)fsync(dfd);
        close(dfd);
    }
    free(copy);
}

/* ------------------------------------------------------------------------- */
/* Decode phase                                                              */
/* ------------------------------------------------------------------------- */

static pnr_status
decode_to_raster(worker *w, const pnr_rect *rects, size_t num_rects,
                 const char *tmp_dir)
{
    png_structp png_ptr = NULL;
    png_infop info_ptr = NULL;
    alloc_state as = { 0, 0 };
    pnr_status st = PNR_OK;
    uint32_t width, height;
    int bit_depth, color_type, interlace_type;
    int compression_type, filter_type;
    size_t rowbytes;

    w->alloc_cur = 0;

    png_ptr = png_create_read_struct_2(PNG_LIBPNG_VER_STRING, w,
                                       libpng_error, libpng_warning,
                                       &as, bounded_malloc, bounded_free);
    if (png_ptr == NULL) {
        st = PNR_ERR_NOMEM;
        goto done;
    }
    if (setjmp(w->jmp)) {
        st = (w->pending != PNR_OK) ? w->pending : PNR_ERR_FORMAT;
        goto done;
    }
    w->jmp_ready = 1;

    info_ptr = png_create_info_struct(png_ptr);
    if (info_ptr == NULL) {
        st = PNR_ERR_NOMEM;
        goto done;
    }

    png_set_read_fn(png_ptr, w, src_read);
    /* Every CRC mismatch and every benign/warning condition is fatal. */
    png_set_crc_action(png_ptr, PNG_CRC_ERROR_QUIT, PNG_CRC_ERROR_QUIT);
    png_set_benign_errors(png_ptr, 0);
    png_set_chunk_cache_max(png_ptr, 0);
    png_set_user_limits(png_ptr, PNR_MAX_DIM, PNR_MAX_DIM);

    /*
     * Known ancillary chunks we never need are discarded by name.  Every
     * other unknown chunk (including unknown critical chunks and APNG
     * markers) is routed to user_chunk_cb, which rejects animation and
     * critical chunks.  Do NOT install a global default here: a global
     * PNG_HANDLE_CHUNK_NEVER would silently drop unknown critical chunks.
     */
    png_set_keep_unknown_chunks(png_ptr, PNG_HANDLE_CHUNK_NEVER,
                                (png_const_bytep)discard_ancillary,
                                (int)(sizeof(discard_ancillary) /
                                      sizeof(discard_ancillary[0])));
    png_set_read_user_chunk_fn(png_ptr, w, user_chunk_cb);

    png_read_info(png_ptr, info_ptr);

    width = png_get_image_width(png_ptr, info_ptr);
    height = png_get_image_height(png_ptr, info_ptr);
    bit_depth = png_get_bit_depth(png_ptr, info_ptr);
    color_type = png_get_color_type(png_ptr, info_ptr);
    interlace_type = png_get_interlace_type(png_ptr, info_ptr);
    compression_type = png_get_compression_type(png_ptr, info_ptr);
    filter_type = png_get_filter_type(png_ptr, info_ptr);

    if (width == 0 || height == 0 ||
        width > PNR_MAX_DIM || height > PNR_MAX_DIM) {
        worker_set_error(w, PNR_ERR_FORMAT,
                         "image dimensions out of supported range");
        png_error(png_ptr, "image dimensions out of supported range");
    }
    if (compression_type != PNG_COMPRESSION_TYPE_BASE ||
        filter_type != PNG_FILTER_TYPE_BASE) {
        worker_set_error(w, PNR_ERR_FORMAT,
                         "unsupported compression or filter method");
        png_error(png_ptr, "unsupported compression or filter method");
    }
    if (interlace_type != PNG_INTERLACE_NONE &&
        interlace_type != PNG_INTERLACE_ADAM7) {
        worker_set_error(w, PNR_ERR_FORMAT, "unsupported interlace method");
        png_error(png_ptr, "unsupported interlace method");
    }
    if (color_type == PNG_COLOR_TYPE_RGB_ALPHA) {
        if (bit_depth != 8) {
            worker_set_error(w, PNR_ERR_FORMAT,
                             "only 8-bit RGBA images are supported");
            png_error(png_ptr, "only 8-bit RGBA images are supported");
        }
    } else if (color_type == PNG_COLOR_TYPE_PALETTE) {
        if (bit_depth != 1 && bit_depth != 2 &&
            bit_depth != 4 && bit_depth != 8) {
            worker_set_error(w, PNR_ERR_FORMAT, "invalid palette bit depth");
            png_error(png_ptr, "invalid palette bit depth");
        }
        png_set_palette_to_rgb(png_ptr);
        if (png_get_valid(png_ptr, info_ptr, PNG_INFO_tRNS))
            png_set_tRNS_to_alpha(png_ptr);
        else
            png_set_filler(png_ptr, 0xff, PNG_FILLER_AFTER);
    } else {
        worker_set_error(w, PNR_ERR_FORMAT,
                         "only RGBA8 and indexed-color PNGs are supported");
        png_error(png_ptr, "only RGBA8 and indexed-color PNGs are supported");
    }
    /* Palette sub-byte indices must be expanded to whole bytes. */
    if (color_type == PNG_COLOR_TYPE_PALETTE && bit_depth < 8)
        png_set_packing(png_ptr);

    st = validate_rects(width, height, rects, num_rects);
    if (st != PNR_OK) {
        worker_set_error(w, st, "rectangle outside image bounds");
        png_error(png_ptr, "rectangle outside image bounds");
    }

    png_read_update_info(png_ptr, info_ptr);

    if (png_get_channels(png_ptr, info_ptr) != 4 ||
        png_get_bit_depth(png_ptr, info_ptr) != 8) {
        worker_set_error(w, PNR_ERR_INTERNAL,
                         "failed to convert input to RGBA8");
        png_error(png_ptr, "failed to convert input to RGBA8");
    }
    rowbytes = (size_t)png_get_rowbytes(png_ptr, info_ptr);
    if (rowbytes != (size_t)width * 4u) {
        worker_set_error(w, PNR_ERR_INTERNAL, "unexpected RGBA row size");
        png_error(png_ptr, "unexpected RGBA row size");
    }

    w->width = width;
    w->height = height;
    w->interlaced = (interlace_type == PNG_INTERLACE_ADAM7);
    w->rowbytes = rowbytes;

    /* Backing file for the full assembled raster (unlinked immediately). */
    st = make_temp_file(tmp_dir, "pnr-rast-", &w->rast_fd, &w->rast_name);
    if (st != PNR_OK) {
        worker_set_error(w, st, "cannot create raster temp file");
        goto done;
    }
    unlink(w->rast_name);
    {
        uint64_t total64 = (uint64_t)rowbytes * (uint64_t)height;
        if ((off_t)total64 < 0 || total64 > PNR_MAX_RASTER) {
            worker_set_error(w, PNR_ERR_PARAM, "raster too large");
            st = PNR_ERR_PARAM;
            goto done;
        }
        w->rast_size = (size_t)total64;
        if (ftruncate(w->rast_fd, (off_t)total64) != 0) {
            worker_set_error(w, PNR_ERR_IO, "cannot size raster temp file");
            st = PNR_ERR_IO;
            goto done;
        }
    }

    w->row = (unsigned char *)malloc(rowbytes);
    if (w->row == NULL) {
        st = PNR_ERR_NOMEM;
        goto done;
    }

    if (!w->interlaced) {
        uint32_t y;
        for (y = 0; y < height; y++) {
            png_read_row(png_ptr, w->row, NULL);
            st = full_pwrite(w->rast_fd, w->row, rowbytes,
                             (off_t)y * (off_t)rowbytes);
            if (st != PNR_OK) {
                worker_set_error(w, st, "raster write failure");
                png_error(png_ptr, "raster write failure");
            }
        }
    } else {
        int pass;
        w->full_row = (unsigned char *)malloc(rowbytes);
        if (w->full_row == NULL) {
            st = PNR_ERR_NOMEM;
            goto done;
        }
        /*
         * Without png_set_interlace_handling(), libpng delivers each Adam7
         * pass as tightly packed rows of PNG_PASS_COLS width and advances
         * through passes itself, skipping empty ones.  Scatter every pass
         * pixel into its final raster position.
         */
        for (pass = 0; pass < 7; pass++) {
            uint32_t pass_cols = PNG_PASS_COLS(width, pass);
            uint32_t pass_rows = PNG_PASS_ROWS(height, pass);
            uint32_t py;

            if (pass_cols == 0 || pass_rows == 0)
                continue;
            for (py = 0; py < pass_rows; py++) {
                uint32_t y = PNG_ROW_FROM_PASS_ROW(py, pass);
                uint32_t px;
                st = full_pread(w->rast_fd, w->full_row, rowbytes,
                                (off_t)y * (off_t)rowbytes);
                if (st != PNR_OK) {
                    worker_set_error(w, st, "raster read failure");
                    png_error(png_ptr, "raster read failure");
                }
                png_read_row(png_ptr, w->row, NULL);
                for (px = 0; px < pass_cols; px++) {
                    uint32_t x = PNG_COL_FROM_PASS_COL(px, pass);
                    memcpy(w->full_row + (size_t)x * 4u,
                           w->row + (size_t)px * 4u, 4u);
                }
                st = full_pwrite(w->rast_fd, w->full_row, rowbytes,
                                 (off_t)y * (off_t)rowbytes);
                if (st != PNR_OK) {
                    worker_set_error(w, st, "raster write failure");
                    png_error(png_ptr, "raster write failure");
                }
            }
        }
    }

    png_read_end(png_ptr, info_ptr);
    w->jmp_ready = 0;

    /* The stream must contain nothing after IEND.  libpng never reads ahead. */
    {
        unsigned char one;
        int r = w->src->read_fn(w->src, &one, 1);
        if (r < 0) {
            st = PNR_ERR_IO;
            goto done;
        }
        if (r != 0) {
            worker_set_error(w, PNR_ERR_FORMAT,
                             "trailing data after IEND");
            st = PNR_ERR_FORMAT;
            goto done;
        }
        w->src_eof = 1;
    }

    w->alloc_cur = as.peak;
    st = PNR_OK;

done:
    w->jmp_ready = 0;
    free(w->row);
    w->row = NULL;
    free(w->full_row);
    w->full_row = NULL;
    if (png_ptr != NULL)
        png_destroy_read_struct(&png_ptr,
                                info_ptr != NULL ? &info_ptr : NULL, NULL);
    return st;
}

/* ------------------------------------------------------------------------- */
/* Encode + publication phase                                                */
/* ------------------------------------------------------------------------- */

static pnr_status
encode_and_publish(worker *w, const pnr_rect *rects, size_t num_rects)
{
    png_structp png_ptr = NULL;
    png_infop info_ptr = NULL;
    alloc_state as = { 0, 0 };
    pnr_status st = PNR_OK;
    uint32_t y;

    st = make_temp_file_parent(w->publish_path, "pnr-out-",
                               &w->out_fd, &w->out_name);
    if (st != PNR_OK) {
        worker_set_error(w, st, "cannot create output temp file");
        return st;
    }

    png_ptr = png_create_write_struct_2(PNG_LIBPNG_VER_STRING, w,
                                        libpng_error, libpng_warning,
                                        &as, bounded_malloc, bounded_free);
    if (png_ptr == NULL) {
        st = PNR_ERR_NOMEM;
        goto fail;
    }

    if (setjmp(w->jmp)) {
        st = (w->pending != PNR_OK) ? w->pending : PNR_ERR_FORMAT;
        goto fail;
    }
    w->jmp_ready = 1;

    info_ptr = png_create_info_struct(png_ptr);
    if (info_ptr == NULL) {
        st = PNR_ERR_NOMEM;
        goto fail;
    }

    png_set_write_fn(png_ptr, w, fd_write, noop_flush);
    png_set_IHDR(png_ptr, info_ptr, w->width, w->height, 8,
                 PNG_COLOR_TYPE_RGB_ALPHA, PNG_INTERLACE_NONE,
                 PNG_COMPRESSION_TYPE_BASE, PNG_FILTER_TYPE_BASE);
    /*
     * Never emit anything beyond IHDR/IDAT/IEND: strip every optional chunk
     * and disable any text/unknown storage.
     */
    png_set_keep_unknown_chunks(png_ptr, PNG_HANDLE_CHUNK_NEVER, NULL, 0);
    png_set_compression_level(png_ptr, 6);

    png_write_info(png_ptr, info_ptr);

    w->row = (unsigned char *)malloc(w->rowbytes);
    if (w->row == NULL) {
        st = PNR_ERR_NOMEM;
        goto fail;
    }

    for (y = 0; y < w->height; y++) {
        st = full_pread(w->rast_fd, w->row, w->rowbytes,
                        (off_t)y * (off_t)w->rowbytes);
        if (st != PNR_OK) {
            worker_set_error(w, st, "raster read failure");
            png_error(png_ptr, "raster read failure");
        }
        apply_rects(w->row, y, rects, num_rects);
        png_write_row(png_ptr, w->row);
    }

    png_write_end(png_ptr, NULL);
    w->jmp_ready = 0;

    if (lseek(w->out_fd, 0, SEEK_SET) == (off_t)-1) {
        st = PNR_ERR_IO;
        goto fail;
    }
    if (fsync(w->out_fd) != 0) {
        st = PNR_ERR_IO;
        goto fail;
    }
    if (close(w->out_fd) != 0) {
        w->out_fd = -1;
        st = PNR_ERR_IO;
        goto fail;
    }
    w->out_fd = -1;

    if (rename(w->out_name, w->publish_path) != 0) {
        st = PNR_ERR_IO;
        goto fail;
    }
    fsync_parent_dir(w->publish_path);

    free(w->row);
    w->row = NULL;
    free(w->out_name);
    w->out_name = NULL;
    png_destroy_write_struct(&png_ptr, &info_ptr);
    return PNR_OK;

fail:
    w->jmp_ready = 0;
    free(w->row);
    w->row = NULL;
    if (w->out_fd >= 0) {
        close(w->out_fd);
        w->out_fd = -1;
    }
    if (w->out_name != NULL) {
        unlink(w->out_name);
        free(w->out_name);
        w->out_name = NULL;
    }
    if (png_ptr != NULL)
        png_destroy_write_struct(&png_ptr,
                                 info_ptr != NULL ? &info_ptr : NULL);
    return st;
}

/* ------------------------------------------------------------------------- */
/* Public entry point                                                        */
/* ------------------------------------------------------------------------- */

pnr_status
pnr_redact_publish(pnr_source *src, const pnr_rect *rects, size_t num_rects,
                   const char *publish_path, const char *tmp_dir)
{
    worker w;
    pnr_status st;

    if (src == NULL || src->read_fn == NULL || publish_path == NULL)
        return PNR_ERR_PARAM;
    if (num_rects > 0 && rects == NULL)
        return PNR_ERR_PARAM;

    memset(&w, 0, sizeof(w));
    w.src = src;
    w.publish_path = publish_path;
    w.rast_fd = -1;
    w.out_fd = -1;
    w.pending = PNR_OK;

    st = decode_to_raster(&w, rects, num_rects, tmp_dir);
    if (st != PNR_OK)
        goto cleanup;

    st = encode_and_publish(&w, rects, num_rects);

cleanup:
    if (w.rast_fd >= 0)
        close(w.rast_fd);
    /* rast_name was unlinked right after creation; free only. */
    free(w.rast_name);
    if (w.out_fd >= 0)
        close(w.out_fd);
    if (w.out_name != NULL) {
        unlink(w.out_name);
        free(w.out_name);
    }
    return st;
}
