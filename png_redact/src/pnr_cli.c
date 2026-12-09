/*
 * pnr_cli.c - command line / test driver for the redaction service.
 *
 * Usage:
 *   pnr [--stream N] [--tmp DIR] --in FILE --out FILE \
 *       [--rect X,Y,W,H]... [--peakrss]
 *
 * --stream N feeds the input through the abstract source in N-byte chunks
 * (default: a memory source).  --peakrss prints the process peak RSS in MiB
 * after publication.  The exit status is the pnr_status code (0 on success).
 */

#include "png_redact.h"

#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <unistd.h>

/*
 * Real streaming source over a file descriptor: never holds more than one
 * in-flight read, so the measured RSS reflects only the service, not the
 * input image.  Mirrors a network byte source.
 */
typedef struct {
    pnr_source base;
    int fd;
} fd_source;

static int
fd_read(pnr_source *src, void *buf, size_t len)
{
    fd_source *fs = (fd_source *)src;
    unsigned char *p = (unsigned char *)buf;
    size_t off = 0;

    while (off < len) {
        ssize_t n = read(fs->fd, p + off, len - off);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return -1;
        }
        if (n == 0)
            break;
        off += (size_t)n;
    }
    return off == 0 ? 0 : 1;
}

/* A source that only ever hands up to chunk bytes to the library at a time,
 * exercising the non-seekable streaming path with tiny requests. */
typedef struct {
    pnr_source base;
    const unsigned char *data;
    size_t len;
    size_t pos;
    size_t chunk;
} chunked_source;

static int
chunked_read(pnr_source *src, void *buf, size_t len)
{
    chunked_source *cs = (chunked_source *)src;
    unsigned char *p = (unsigned char *)buf;
    size_t off = 0;

    /* Honor the libpng callback contract: fill len bytes or signal EOF,
     * while internally limiting each underlying move to cs->chunk bytes.
     * Reaching the end of an in-memory buffer is EOF (a truncated source),
     * not a transport error. */
    while (off < len) {
        size_t avail, take;
        if (cs->pos >= cs->len)
            return 0;
        avail = cs->len - cs->pos;
        take = len - off;
        if (take > cs->chunk)
            take = cs->chunk;
        if (take > avail)
            take = avail;
        memcpy(p + off, cs->data + cs->pos, take);
        cs->pos += take;
        off += take;
    }
    return 1;
}

static int
parse_rect(const char *s, pnr_rect *r)
{
    unsigned long x, y, w, h;
    char c;

    if (sscanf(s, "%lu,%lu,%lu,%lu%c", &x, &y, &w, &h, &c) != 4)
        return -1;
    if (x > 0xffffffffu || y > 0xffffffffu ||
        w > 0xffffffffu || h > 0xffffffffu || w == 0 || h == 0)
        return -1;
    r->x = (uint32_t)x;
    r->y = (uint32_t)y;
    r->w = (uint32_t)w;
    r->h = (uint32_t)h;
    return 0;
}

static unsigned char *
slurp(const char *path, size_t *len_out)
{
    FILE *f = fopen(path, "rb");
    struct stat st;
    unsigned char *buf;
    size_t got;

    if (f == NULL)
        return NULL;
    if (fstat(fileno(f), &st) != 0 || st.st_size < 0) {
        fclose(f);
        return NULL;
    }
    buf = (unsigned char *)malloc((size_t)st.st_size + 1);
    if (buf == NULL) {
        fclose(f);
        return NULL;
    }
    got = fread(buf, 1, (size_t)st.st_size, f);
    fclose(f);
    if (got != (size_t)st.st_size) {
        free(buf);
        return NULL;
    }
    *len_out = got;
    return buf;
}

int
main(int argc, char **argv)
{
    const char *in_path = NULL, *out_path = NULL, *tmp_dir = NULL;
    size_t stream_chunk = 0;
    int use_fd = 0, want_peak = 0;
    pnr_rect rects[1024];
    size_t nrect = 0;
    int i;
    pnr_status st;

    for (i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--in") == 0 && i + 1 < argc)
            in_path = argv[++i];
        else if (strcmp(argv[i], "--out") == 0 && i + 1 < argc)
            out_path = argv[++i];
        else if (strcmp(argv[i], "--tmp") == 0 && i + 1 < argc)
            tmp_dir = argv[++i];
        else if (strcmp(argv[i], "--fdstream") == 0)
            use_fd = 1;
        else if (strcmp(argv[i], "--stream") == 0 && i + 1 < argc)
            stream_chunk = (size_t)strtoul(argv[++i], NULL, 10);
        else if (strcmp(argv[i], "--peakrss") == 0)
            want_peak = 1;
        else if (strcmp(argv[i], "--rect") == 0 && i + 1 < argc) {
            if (nrect >= sizeof(rects) / sizeof(rects[0]) ||
                parse_rect(argv[++i], &rects[nrect]) != 0) {
                fprintf(stderr, "bad --rect\n");
                return PNR_ERR_PARAM;
            }
            nrect++;
        } else {
            fprintf(stderr, "unknown or incomplete argument: %s\n", argv[i]);
            return PNR_ERR_PARAM;
        }
    }

    if (in_path == NULL || out_path == NULL) {
        fprintf(stderr, "usage: pnr --in FILE --out FILE "
                "[--fdstream] [--stream N] [--rect X,Y,W,H]... "
                "[--peakrss]\n");
        return PNR_ERR_PARAM;
    }

    if (use_fd) {
        int fd = open(in_path, O_RDONLY);
        fd_source fs;
        if (fd < 0) {
            perror("open");
            return PNR_ERR_IO;
        }
        fs.base.read_fn = fd_read;
        fs.base.ctx = &fs;
        fs.fd = fd;
        st = pnr_redact_publish(&fs.base, rects, nrect, out_path, tmp_dir);
        close(fd);
    } else if (stream_chunk > 0) {
        size_t len;
        unsigned char *data = slurp(in_path, &len);
        chunked_source cs;
        if (data == NULL) {
            perror("slurp");
            return PNR_ERR_IO;
        }
        cs.base.read_fn = chunked_read;
        cs.base.ctx = &cs;
        cs.data = data;
        cs.len = len;
        cs.pos = 0;
        cs.chunk = stream_chunk;
        st = pnr_redact_publish(&cs.base, rects, nrect, out_path, tmp_dir);
        free(data);
    } else {
        size_t len;
        unsigned char *data = slurp(in_path, &len);
        pnr_source *ms;
        if (data == NULL) {
            perror("slurp");
            return PNR_ERR_IO;
        }
        ms = pnr_source_from_memory(data, len);
        if (ms == NULL)
            return PNR_ERR_NOMEM;
        st = pnr_redact_publish(ms, rects, nrect, out_path, tmp_dir);
        free(ms);
        free(data);
    }

    if (st != PNR_OK)
        fprintf(stderr, "pnr: %s\n", pnr_strerror(st));
    if (want_peak) {
        struct rusage ru;
        getrusage(RUSAGE_SELF, &ru);
        fprintf(stderr, "peakrss_kib=%ld\n", ru.ru_maxrss);
    }
    return (int)st;
}
