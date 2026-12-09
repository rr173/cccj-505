CC      ?= gcc
CFLAGS  ?= -O2 -g -Wall -Wextra -Wpedantic -std=c11 -D_POSIX_C_SOURCE=200809L
CPPFLAGS := -Iinclude $(shell pkg-config --cflags libpng16 2>/dev/null || pkg-config --cflags libpng)
LDLIBS   := $(shell pkg-config --libs libpng16 2>/dev/null || pkg-config --libs libpng) -lz

LIB_SRCS := src/png_redact.c
LIB_OBJS := $(LIB_SRCS:.c=.o)
CLI_SRCS := src/pnr_cli.c
BATCH_SRCS := tests/pnr_batch.c

.PHONY: all clean test

all: libpngredact.a pnr pnr_batch gen_large verify_large

%.o: %.c
	$(CC) $(CFLAGS) $(CPPFLAGS) -c -o $@ $<

libpngredact.a: $(LIB_OBJS)
	ar rcs $@ $^

pnr: $(CLI_SRCS) libpngredact.a
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ $^ $(LDLIBS)

pnr_batch: $(BATCH_SRCS) libpngredact.a
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ $^ $(LDLIBS)

gen_large: tests/gen_large.c
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ $^ $(LDLIBS)

verify_large: tests/verify_large.c
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ $^ $(LDLIBS)

test: all
	python3 -I tests/test_pnr.py
	python3 -I tests/test_sequencing.py

clean:
	rm -f $(LIB_OBJS) libpngredact.a pnr pnr_batch gen_large verify_large
	rm -f tests/tmp/*
