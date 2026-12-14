CC     = gcc
CFLAGS = -std=c99 -Wall -O2 $(shell pkg-config --cflags sdl2 SDL2_ttf)
LIBS   = $(shell pkg-config --libs sdl2 SDL2_ttf) -lrt

schema-desktop: schema-desktop.c ../src/schema.c ../include/schema_shm.h ../include/schema.h
	$(CC) $(CFLAGS) -iquote ../include -o $@ schema-desktop.c ../src/schema.c $(LIBS)

clean:
	rm -f schema-desktop

.PHONY: clean
