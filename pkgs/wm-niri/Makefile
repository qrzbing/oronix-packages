CC      ?= cc
CFLAGS  ?= -std=c99 -O2 -Wall -Wextra -Werror
LDFLAGS ?=
LDLIBS  ?= -lm
PREFIX  ?= /usr/local

PROTO_UPSTREAM := ../../app/jni/wayland/oronix_wm_proto.h

.PHONY: all check-proto test install clean

all: check-proto oronix-wm-niri

check-proto:
	@if [ -f "$(PROTO_UPSTREAM)" ]; then \
		cmp -s "$(PROTO_UPSTREAM)" oronix_wm_proto.h || { \
			echo "ERROR: oronix_wm_proto.h differs from $(PROTO_UPSTREAM)"; \
			exit 1; \
		}; \
	fi

oronix-wm-niri: oronix_wm_niri.c oronix_wm_proto.h
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ oronix_wm_niri.c $(LDLIBS)

test_niri: test_niri.c oronix_wm_proto.h
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ test_niri.c $(LDLIBS)

test: check-proto oronix-wm-niri test_niri
	./test_niri

install: oronix-wm-niri
	install -Dm755 oronix-wm-niri "$(DESTDIR)$(PREFIX)/bin/oronix-wm-niri"
	install -Dm644 oronix-wm-niri.desktop "$(DESTDIR)$(PREFIX)/share/applications/oronix-wm-niri.desktop"
	install -Dm644 oronix-wm-niri.svg "$(DESTDIR)$(PREFIX)/share/icons/hicolor/scalable/apps/oronix-wm-niri.svg"

clean:
	rm -f oronix-wm-niri test_niri
