# Build the bench readiness probe (docs/benchmarks.md):
#   make -f tests/livetest/bench-ready.mk
# Needs wayland-devel and wayland-protocols-devel on the build host.
D := $(dir $(lastword $(MAKEFILE_LIST)))
P := $(shell pkg-config --variable=pkgdatadir wayland-protocols)
XDG := $(P)/stable/xdg-shell/xdg-shell.xml
PRES := $(P)/stable/presentation-time/presentation-time.xml
GEN := $(D)xdg-shell-client-protocol.h $(D)presentation-time-client-protocol.h

$(D)bench-ready: $(D)bench-ready.c $(D)xdg-shell-protocol.c $(D)presentation-time-protocol.c $(GEN)
	$(CC) -O2 -Wall -Wextra -o $@ $(D)bench-ready.c $(D)xdg-shell-protocol.c $(D)presentation-time-protocol.c $$(pkg-config --cflags --libs wayland-client)

$(D)xdg-shell-protocol.c: ; wayland-scanner private-code $(XDG) $@
$(D)xdg-shell-client-protocol.h: ; wayland-scanner client-header $(XDG) $@
$(D)presentation-time-protocol.c: ; wayland-scanner private-code $(PRES) $@
$(D)presentation-time-client-protocol.h: ; wayland-scanner client-header $(PRES) $@
