CC      ?= gcc
CFLAGS  ?= -O2 -Wall -Wextra -D_FORTIFY_SOURCE=2 -fstack-protector-strong
LDFLAGS ?= -lm
PREFIX  ?= $(HOME)/.local
DATADIR ?= $(PREFIX)/share/wayland-raw-accel

.PHONY: all build test test-c install clean

all: build

build: accel-proxy

accel-proxy: accel-proxy.c
	$(CC) $(CFLAGS) -o $@ $< $(LDFLAGS)

test-c: tests/test_replay.c accel-proxy.c
	$(CC) $(CFLAGS) -Wno-unused-function -o tests/test_replay tests/test_replay.c $(LDFLAGS)
	./tests/test_replay
	rm -f tests/test_replay

test: test-c
	python3 -B -m unittest discover -s tests -p 'test_*.py' -v

install: accel-proxy
	install -Dm755 accel-proxy "$(PREFIX)/share/finals-mouse-accel/accel-proxy"
	install -Dm755 finals-accel "$(PREFIX)/bin/finals-accel"
	install -Dm755 cursor-guard.py "$(PREFIX)/bin/finals-cursor-guard"
	install -Dm755 game-sens "$(PREFIX)/bin/game-sens"
	install -Dm644 accel-proxy.c "$(DATADIR)/accel-proxy.c"
	install -Dm644 config.default "$(DATADIR)/config.default"
	install -Dm644 tracktest.html "$(DATADIR)/tracktest.html"
	install -Dm644 tracktest-path.js "$(DATADIR)/tracktest-path.js"
	install -Dm755 atk-readout.py "$(DATADIR)/atk-readout.py"
	install -Dm755 aimmodel.py "$(DATADIR)/aimmodel.py"
	install -Dm755 cursor-guard.py "$(DATADIR)/cursor-guard.py"
	install -Dm644 systemd/finals-mouse-accel.service "$(DATADIR)/systemd/finals-mouse-accel.service"
	install -Dm644 systemd/finals-cursor-guard.service "$(DATADIR)/systemd/finals-cursor-guard.service"
	install -Dm644 udev/72-wayland-raw-accel.rules.example "$(DATADIR)/udev/72-wayland-raw-accel.rules.example"

clean:
	rm -f accel-proxy tests/test_replay *.o
