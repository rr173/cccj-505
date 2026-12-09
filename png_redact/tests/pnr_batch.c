/*
 * pnr_batch.c - in-process test driver.
 *
 * Case file lines (one per request), blank lines and # comments ignored:
 *   ok    IN OUT [RECT x y w h]...
 *   fail  IN OUT [RECT x y w h]...
 *   failat BYTES IN OUT [RECT ...]...      source errors after BYTES bytes
 *
 * IN is read fully into memory; "failat" wraps it in a source that returns
 * -1 once BYTES bytes have been delivered.  Exit status: 0 if every case
 * behaved as declared, 1 otherwise.
 */

#include "png_redact.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>

typedef struct {
    pnr_source base;
    const unsigned char *data;
    size_t len;
    size_t pos;
    long fail_after;
} test_source;

static int
test_read(pnr_source *src, void *buf, size_t len)
{
    test_source *ts = (test_source *)src;
    unsigned char *p = (unsigned char *)buf;
    size_t off = 0;

    /* Source contract: fill the whole request, return 0 at clean EOF, or
     * -1 on the injected transport failure.  Never return a short read. */
    while (off < len) {
        size_t take;
        if (ts->pos >= ts->len)
            return 0;
        if (ts->fail_after >= 0 && (long)ts->pos >= ts->fail_after) {
            errno = EIO;
            return -1;
        }
        take = ts->len - ts->pos;
        if (take > len - off)
            take = len - off;
        if (ts->fail_after >= 0 &&
            (long)(ts->pos + take) > ts->fail_after)
            take = (size_t)(ts->fail_after - (long)ts->pos);
        memcpy(p + off, ts->data + ts->pos, take);
        ts->pos += take;
        off += take;
    }
    return 1;
}

static unsigned char *
slurp(const char *path, size_t *len_out)
{
    FILE *f = fopen(path, "rb");
    struct stat st;
    unsigned char *buf;
    if (f == NULL)
        return NULL;
    if (fstat(fileno(f), &st) != 0) {
        fclose(f);
        return NULL;
    }
    buf = (unsigned char *)malloc((size_t)st.st_size + 1);
    if (buf == NULL) {
        fclose(f);
        return NULL;
    }
    if (fread(buf, 1, (size_t)st.st_size, f) != (size_t)st.st_size) {
        free(buf);
        fclose(f);
        return NULL;
    }
    fclose(f);
    *len_out = (size_t)st.st_size;
    return buf;
}

int
main(int argc, char **argv)
{
    FILE *cf;
    char line[1 << 14];
    int lineno = 0, failures = 0, total = 0;

    if (argc != 2) {
        fprintf(stderr, "usage: pnr_batch CASEFILE\n");
        return 2;
    }
    cf = fopen(argv[1], "r");
    if (cf == NULL) {
        perror("casefile");
        return 2;
    }

    while (fgets(line, sizeof(line), cf) != NULL) {
        char *tok, *save = NULL;
        char *in_path, *out_path;
        int expect_ok;
        long fail_after = -1;
        pnr_rect rects[256];
        size_t nrect = 0;
        unsigned char *data;
        size_t dlen;
        pnr_status st;
        test_source ts;

        lineno++;
        tok = strtok_r(line, " \t\r\n", &save);
        if (tok == NULL || tok[0] == '#')
            continue;
        if (strcmp(tok, "ok") == 0)
            expect_ok = 1;
        else if (strcmp(tok, "fail") == 0)
            expect_ok = 0;
        else if (strcmp(tok, "failat") == 0) {
            expect_ok = 0;
            tok = strtok_r(NULL, " \t\r\n", &save);
            fail_after = tok == NULL ? -2 : strtol(tok, NULL, 10);
        } else {
            fprintf(stderr, "line %d: bad verb\n", lineno);
            return 2;
        }

        in_path = strtok_r(NULL, " \t\r\n", &save);
        out_path = strtok_r(NULL, " \t\r\n", &save);
        if (in_path == NULL || out_path == NULL) {
            fprintf(stderr, "line %d: missing path\n", lineno);
            return 2;
        }
        while ((tok = strtok_r(NULL, " \t\r\n", &save)) != NULL) {
            pnr_rect r;
            if (strcmp(tok, "RECT") != 0 || nrect >= 256) {
                fprintf(stderr, "line %d: bad rect token\n", lineno);
                return 2;
            }
            char *a = strtok_r(NULL, " \t\r\n", &save);
            char *b = strtok_r(NULL, " \t\r\n", &save);
            char *c = strtok_r(NULL, " \t\r\n", &save);
            char *d = strtok_r(NULL, " \t\r\n", &save);
            if (!a || !b || !c || !d)
                return 2;
            r.x = (uint32_t)strtoul(a, NULL, 10);
            r.y = (uint32_t)strtoul(b, NULL, 10);
            r.w = (uint32_t)strtoul(c, NULL, 10);
            r.h = (uint32_t)strtoul(d, NULL, 10);
            rects[nrect++] = r;
        }

        data = slurp(in_path, &dlen);
        if (data == NULL) {
            fprintf(stderr, "line %d: cannot read %s\n", lineno, in_path);
            return 2;
        }
        ts.base.read_fn = test_read;
        ts.base.ctx = &ts;
        ts.data = data;
        ts.len = dlen;
        ts.pos = 0;
        ts.fail_after = fail_after;

        st = pnr_redact_publish(&ts.base, rects, nrect, out_path, NULL);
        total++;
        if (expect_ok && st != PNR_OK) {
            fprintf(stderr, "line %d: expected success, got %d (%s)\n",
                    lineno, (int)st, pnr_strerror(st));
            failures++;
        } else if (!expect_ok && st == PNR_OK) {
            fprintf(stderr, "line %d: expected failure, got success\n",
                    lineno);
            failures++;
        } else {
            printf("case %d: %s (status=%d)\n", lineno,
                   expect_ok ? "ok" : "rejected", (int)st);
        }
        free(data);
    }

    fclose(cf);
    printf("%d cases, %d failures\n", total, failures);
    return failures == 0 ? 0 : 1;
}
