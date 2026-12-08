CC      ?= gcc
CFLAGS  ?= -O2 -Wall -Wextra -D_FORTIFY_SOURCE=2 -fstack-protector-strong
LDFLAGS ?= -lm
PREFIX  ?= $(HOME)/.local

.PHONY: all build test install clean

all: build

build: accel-proxy

accel-proxy: accel-proxy.c
	$(CC) $(CFLAGS) -o $@ $< $(LDFLAGS)

test:
	python3 -m unittest discover -s tests -p 'test_*.py' -v

install: accel-proxy
	install -Dm755 accel-proxy "$(PREFIX)/share/finals-mouse-accel/accel-proxy"
	install -Dm755 finals-accel "$(PREFIX)/bin/finals-accel"
	install -Dm755 cursor-guard.py "$(PREFIX)/bin/finals-cursor-guard"
	install -Dm755 game-sens "$(PREFIX)/bin/game-sens"

clean:
	rm -f accel-proxy *.o
