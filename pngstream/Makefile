CC      ?= gcc
CFLAGS  ?= -O2 -g -Wall -Wextra -Wpedantic -std=c11 -D_POSIX_C_SOURCE=200809L
CPPFLAGS := -Iinclude -Itools
LDLIBS  := -lz
PNG_LIBS := -lpng

BUILD := build

all: $(BUILD)/test_pngstream $(BUILD)/gen_big $(BUILD)/consume_big \
     $(BUILD)/verify_libpng $(BUILD)/pause_test

$(BUILD):
	mkdir -p $@

$(BUILD)/pngstream.o: src/pngstream.c include/pngstream.h | $(BUILD)
	$(CC) $(CFLAGS) $(CPPFLAGS) -c $< -o $@

$(BUILD)/test_pngstream: tests/test_pngstream.c $(BUILD)/pngstream.o tools/pnggen.h | $(BUILD)
	$(CC) $(CFLAGS) $(CPPFLAGS) $< $(BUILD)/pngstream.o -o $@ $(LDLIBS)

$(BUILD)/gen_big: tools/gen_big.c | $(BUILD)
	$(CC) $(CFLAGS) $(CPPFLAGS) $< -o $@ $(LDLIBS)

$(BUILD)/consume_big: tools/consume_big.c $(BUILD)/pngstream.o include/pngstream.h | $(BUILD)
	$(CC) $(CFLAGS) $(CPPFLAGS) $< $(BUILD)/pngstream.o -o $@ $(LDLIBS)

$(BUILD)/pause_test: tools/pause_test.c $(BUILD)/pngstream.o include/pngstream.h | $(BUILD)
	$(CC) $(CFLAGS) $(CPPFLAGS) $< $(BUILD)/pngstream.o -o $@ $(LDLIBS)

$(BUILD)/verify_libpng: tools/verify_libpng.c | $(BUILD)
	$(CC) $(CFLAGS) $< -o $@ $(PNG_LIBS)

test: $(BUILD)/test_pngstream
	$(BUILD)/test_pngstream

asan: $(BUILD)
	$(CC) -O1 -g -fsanitize=address,undefined -std=c11 \
		-D_POSIX_C_SOURCE=200809L $(CPPFLAGS) \
		tests/test_pngstream.c src/pngstream.c -o $(BUILD)/test_asan $(LDLIBS)

clean:
	rm -rf $(BUILD)

.PHONY: all test asan clean
