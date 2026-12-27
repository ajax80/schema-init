CROSS_COMPILE ?=
CC      = $(CROSS_COMPILE)gcc
STRIP   = $(CROSS_COMPILE)strip
# Optimisation and hardening are tunable; a packager or distro can supply its
# own CFLAGS in the environment. The flags the code actually requires to
# compile are appended, so overriding CFLAGS cannot silently drop them.
# Hardening goes in the overridable default: a distro's own CFLAGS (rpm
# %{optflags}, dpkg-buildflags) already carry its equivalent.
# -U first: some gcc builds (Ubuntu) predefine _FORTIFY_SOURCE. Fortify marks
# write()/chown() warn_unused_result; PID 1 ignores those on purpose (best-effort
# log and cgroup writes), so the warning is noise here.
HARDEN_CFLAGS = -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=3 -fstack-protector-strong -fstack-clash-protection -Wno-unused-result
ifneq ($(filter x86_64-% i386-% i486-% i586-% i686-%,$(shell $(CC) -dumpmachine)),)
HARDEN_CFLAGS += -fcf-protection
endif
CFLAGS ?= -O2 $(HARDEN_CFLAGS)
# PIE is appended, not defaulted: a packager's own flags replace the defaults,
# and on a gcc that is not default-pie (Raspbian) that silently dropped it.
CFLAGS += -std=c99 -Wall -Wextra -D_GNU_SOURCE -fPIE
SCHEMA_VERSION := $(or $(SCHEMA_VERSION),$(shell git describe --always --dirty 2>/dev/null))
ifneq ($(SCHEMA_VERSION),)
CFLAGS += -DSCHEMA_INIT_VERSION='"$(SCHEMA_VERSION)"'
endif
LDFLAGS ?= -Wl,-z,relro,-z,now
LDFLAGS += -pie
# PID 1 and schema-init-pi are static (no libc to load that early) but still
# position independent, so ASLR covers them too. A glibc without static-pie
# (Raspbian armv6: no rcrt1.o) gets plain -static. The cross targets keep -static.
# Probed by linking (with CFLAGS, so --sysroot counts), only when not given.
ifeq ($(origin STATIC_LDFLAGS),undefined)
ifeq ($(shell echo 'int main(void){return 0;}' | $(CC) $(CFLAGS) -static-pie -x c - -o /dev/null 2>/dev/null && echo y),y)
STATIC_LDFLAGS = -static-pie -Wl,-z,relro,-z,now
STATIC_PIE = 1
else
STATIC_LDFLAGS = -static -Wl,-z,relro,-z,now
STATIC_PIE = 0
endif
endif
STATIC_PIE ?= $(if $(findstring -static-pie,$(STATIC_LDFLAGS)),1,0)
TESTDIR ?= $(CURDIR)/build/test
CARGO   ?= cargo

DBUS_CFLAGS := $(shell pkg-config --cflags dbus-1)
DBUS_LIBS   := $(shell pkg-config --libs dbus-1)

RELDIR ?= release
BINS   ?= schema-init schema-user schema-ctl schema-subreaper schema-journal-sink schema-board schema-coredump schema-recorder schema-udev schema-dbus schema-systemctl schema-init-pi

PREFIX     ?= /usr
BINDIR     ?= $(PREFIX)/bin
DATADIR    ?= $(PREFIX)/share
SYSCONFDIR ?= /etc

ifneq ($(SYSROOT),)
  CFLAGS += --sysroot=$(SYSROOT)
endif

override CFLAGS += -iquote include

SRCS    = src/init.c src/check.c src/karg.c src/engine.c src/engine_conf.c src/schema.c src/service.c src/watch.c src/seccomp.c src/group.c src/caps.c src/ns.c src/landlock.c src/svc_serial.c src/sha256.c src/rail.c src/rail_console.c src/schema_font.c
OBJS    = $(notdir $(SRCS:.c=.o))
ENGINE_OBJS = engine.o engine_conf.o schema.o service.o watch.o seccomp.o group.o caps.o ns.o landlock.o svc_serial.o sha256.o
# The core objects share these headers. Without this dependency an incremental
# build after a header edit (e.g. a service_t field) rebuilds only the changed
# .c, leaving the others with a stale struct layout — the linked PID 1 then hangs
# at boot on an ABI mismatch. %.o: src/%.c alone does not capture header deps.
CORE_HDRS = include/engine.h include/schema.h include/schema_shm.h include/service.h include/watch.h include/calendar.h include/dynuser.h include/seccomp.h include/reexec_state.h include/group.h include/caps.h include/ns.h include/landlock.h include/notify.h include/coredump.h include/svc_dropins.h include/recorder.h include/svc_serial.h include/sha256.h include/rail.h include/rail_console.h include/rail_glyphs.h

all: $(BINS)

desktop:
	$(MAKE) -C desktop

schema-init: init.o check.o karg.o rail.o rail_console.o schema_font.o $(ENGINE_OBJS)
	# no CFLAGS here, as before: an rpm build's -flto would turn this into a
	# whole-program LTO link of PID 1 that CI never exercises.
	# STATIC_LDFLAGS= (the sanitizer run) links with LDFLAGS, which carry the
	# ASan/UBSan runtime the instrumented objects need
	$(CC) $(or $(STATIC_LDFLAGS),$(LDFLAGS)) -o $@ $^ -lrt

# Dynamic, unlike PID 1: it runs in a session where libc is always there.
schema-user: schema-user.o $(ENGINE_OBJS)
	$(CC) $(LDFLAGS) -o $@ $^ -lrt

schema-init-static:
	$(CC) $(CFLAGS) $(STATIC_LDFLAGS) -o schema-init-static $(SRCS)

# sources, not .o: aarch64/armhf rebuild schema-ctl in the same tree, and a
# native sha256.o left over would link into the cross binary
# verify's modules, not the service stack: src/svc_keys.c is the serializer's key table alone
SCHEMA_CTL_SRCS = src/schema-ctl.c src/verify.c src/verify_gate.c src/verify_baseline.c src/verify_boot.c src/verify_root.c src/verify_diff.c src/verify_disk.c src/svc_keys.c src/karg.c src/sha256.c src/ctl_log.c
# The guest has no libc. Use fixed static flags here because packager CFLAGS can require dynamic linking.
vm-schema-ctl:
	$(CC) -static -O2 -std=c99 -D_GNU_SOURCE -iquote include $(if $(VM_VERSION),-DSCHEMA_INIT_VERSION='"$(VM_VERSION)"') -o "$(SCTL)" $(SCHEMA_CTL_SRCS) -lrt

.PHONY: vm-schema-ctl

schema-ctl: $(SCHEMA_CTL_SRCS) include/ctl_log.h include/ctl_colour.h include/state_colors.h include/svc_dropins.h include/recorder.h include/recorder_logic.h include/verify.h include/verify_gate.h include/verify_baseline.h include/verify_boot.h include/verify_root.h include/verify_diff.h include/verify_disk.h include/svc_keys.h include/karg.h include/sha256.h
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $(SCHEMA_CTL_SRCS) -lrt

schema-systemctl: src/schema-systemctl.c include/systemctl_shim.h
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $<

schema-subreaper: src/schema-subreaper.c
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $<

schema-coredump: src/schema-coredump.c include/coredump.h include/recorder.h
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $< -lzstd

schema-recorder: src/schema-recorder.c include/recorder.h include/recorder_logic.h
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $< -lrt

schema-journal-sink: src/schema-journal-sink.c
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $<

schema-board: src/schema-board.c src/board_top.c include/board_top.h include/schema.h include/schema_shm.h include/state_colors.h include/recorder.h include/recorder_logic.h include/rail_glyphs.h
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ src/schema-board.c src/board_top.c -lrt

schema-udev: src/schema-udev.c include/schema-udev.h include/udev_db.h include/udev_rules.h include/udev_builtins.h include/hwdb.h include/uaccess.h include/disk_links.h include/fido_id.h include/udev_ruleset.h include/path_id.h include/udev_exec.h include/udev_sched.h include/udev_watch.h
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $< -lacl

parity: tools/udev-parity.c include/udev-parity.h include/udev_db.h include/udev_rules.h include/udev_builtins.h include/hwdb.h include/ata_id.h include/v4l_id.h include/cdrom_id.h include/optical_fs.h include/schema-udev.h include/fido_id.h
	$(CC) $(CFLAGS) $(LDFLAGS) -o udev-parity tools/udev-parity.c

verify-rules-live: tools/verify-rules-live.c tools/flip_classify.h include/udev_db.h include/udev_rules.h include/udev_builtins.h include/hwdb.h include/udev_ruleset.h include/path_id.h include/udev_exec.h include/fido_id.h include/ata_id.h include/v4l_id.h include/cdrom_id.h include/optical_fs.h include/dissect_image.h include/schema-udev.h
	$(CC) $(CFLAGS) $(LDFLAGS) -o verify-rules-live tools/verify-rules-live.c

verify-eprops-live: tools/verify-eprops-live.c include/udev_db.h include/udev_rules.h include/udev_builtins.h include/hwdb.h include/udev_ruleset.h include/path_id.h include/udev_exec.h include/fido_id.h include/ata_id.h include/v4l_id.h include/cdrom_id.h include/optical_fs.h include/dissect_image.h include/schema-udev.h
	$(CC) $(CFLAGS) $(LDFLAGS) -o verify-eprops-live tools/verify-eprops-live.c

schema-dbus: src/schema-dbus.c include/sdbus_wire.h include/sdbus_policy.h include/sdbus_names.h include/sdbus_match.h include/sdbus_reply.h include/sdbus_codec.h include/sdbus_auth.h include/sdbus_conn.h include/sdbus_state.h include/sdbus_route.h include/sdbus_driver.h include/sdbus_activate.h include/sdbus_reload.h
	$(CC) $(CFLAGS) $(DBUS_CFLAGS) $(LDFLAGS) src/schema-dbus.c -o $@ $(DBUS_LIBS)

$(OBJS) schema-user.o: $(CORE_HDRS)
check.o init.o: include/check.h
check.o karg.o: include/karg.h
init.o: include/etc_hostname.h include/karg.h
check.o: include/pi_target.h include/pi_bootguard.h

%.o: src/%.c
	$(CC) $(CFLAGS) -c -o $@ $<

# the Raspberry Pi kit ships in the deb (debian/schema-init.install), not the Fedora RPM
PI_KIT_EXAMPLES = $(wildcard services/pi-*.svc.example) services/udev.svc.example services/udev-trigger.svc.example \
	services/dbus.svc.example services/sysctl.svc.example

fonts/schema-10x20.psfu.gz: fonts/schema-10x20.psfu
	gzip -9n < $< > $@

install: all fonts/schema-10x20.psfu.gz
	install -D -m 0644 fonts/schema-10x20.psfu.gz $(DESTDIR)$(PREFIX)/lib/kbd/consolefonts/schema-10x20.psfu.gz
	install -d $(DESTDIR)$(BINDIR)
	install -m 0755 $(BINS) $(DESTDIR)$(BINDIR)/
	[ ! -e $(DESTDIR)$(BINDIR)/schema-board ] || ln -sf schema-board $(DESTDIR)$(BINDIR)/schema-top
	install -d $(DESTDIR)$(SYSCONFDIR)/schema-init/services
	install -d $(DESTDIR)$(DATADIR)/schema-init/services
	install -m 0644 $(filter-out $(PI_KIT_EXAMPLES),$(wildcard services/*)) $(DESTDIR)$(DATADIR)/schema-init/services/
	install -d $(DESTDIR)$(SYSCONFDIR)/logrotate.d
	install -m 0644 config/schema-init.logrotate $(DESTDIR)$(SYSCONFDIR)/logrotate.d/schema-init
	[ -n "$(DESTDIR)" ] || [ -e $(SYSCONFDIR)/schema-init/services/logrotate.svc ] || \
		install -m 0644 services/logrotate.svc $(SYSCONFDIR)/schema-init/services/logrotate.svc
	# Live on a direct install too, not only via the RPM: without it a systemd
	# boot runs on the unlabeled files schema-init left (Eli, 2026-12-07).
	# Its own condition skips it where /etc/selinux is absent.
	[ -n "$(DESTDIR)" ] || [ -e $(SYSCONFDIR)/schema-init/services/selinux-autorelabel-mark.svc ] || \
		install -m 0644 services/selinux-autorelabel-mark.svc $(SYSCONFDIR)/schema-init/services/selinux-autorelabel-mark.svc
	install -D -m 0755 scripts/schema-relabel-return $(DESTDIR)/usr/libexec/schema-init/schema-relabel-return
	install -D -m 0644 config/systemd/selinux-autorelabel.conf $(DESTDIR)/usr/lib/systemd/system/selinux-autorelabel.service.d/60-schema-init.conf
	install -m 0755 scripts/schema-snapshot $(DESTDIR)$(BINDIR)/schema-snapshot
	install -m 0755 scripts/schema-upgrade $(DESTDIR)$(BINDIR)/schema-upgrade
	install -m 0755 scripts/schema-rail $(DESTDIR)$(BINDIR)/schema-rail
	install -Dm0644 services/schema-bootok.svc.example $(DESTDIR)$(PREFIX)/share/schema-init/schema-bootok.svc.example
	install -D -m 0755 scripts/schema-upgrade-verdict $(DESTDIR)/usr/libexec/schema-init/schema-upgrade-verdict
	install -Dm0644 scripts/schema-upgrade-notice.desktop $(DESTDIR)$(SYSCONFDIR)/xdg/autostart/schema-upgrade-notice.desktop
	install -D -m 0755 scripts/schema-akmod-test $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-akmod-test
	install -D -m 0755 scripts/schema-recorder-earlyoom $(DESTDIR)/usr/local/bin/schema-recorder-earlyoom
	install -D -m 0755 scripts/schema-bus-activate $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-bus-activate
	install -D -m 0755 distros/fedora-installer/migrate/schema-import.py $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-import
	# on PATH from the base package: RPM-only boxes without -migrate still import
	ln -sf ../libexec/schema-init/schema-import $(DESTDIR)$(BINDIR)/schema-import
	install -D -m 0644 config/user-skip $(DESTDIR)$(SYSCONFDIR)/schema-init/user-skip
	install -D -m 0644 completion/schema-ctl.bash $(DESTDIR)$(DATADIR)/bash-completion/completions/schema-ctl
	install -D -m 0644 completion/_schema-ctl $(DESTDIR)$(DATADIR)/zsh/site-functions/_schema-ctl
	install -D -m 0644 config/dbus-1/system-services/org.freedesktop.PolicyKit1.service $(DESTDIR)/usr/local/share/dbus-1/system-services/org.freedesktop.PolicyKit1.service

# Boot-durable rollback for btrfs + schema-init: snapshot / and /home into
# writable sibling subvols with self-contained BLS entries before a risky
# deploy. safe-install snapshots first, then installs; roll back by picking the
# timestamped entry in the GRUB menu and rebooting.
snapshot:
	schema-snapshot create pre-deploy

safe-install: snapshot install

# Auto-rollback guard (#3): confirm the desktop actually came up before marking
# the boot good, else GRUB boots the last known-good snapshot. Installs the
# confirmer, the grub.d hook, and the service; a grub2-mkconfig + reboot are
# required to arm it (see docs/boot-success-guard.md).
install-bootguard:
	install -m 0755 scripts/schema-bootok $(DESTDIR)$(BINDIR)/schema-bootok
	install -m 0755 scripts/09_schema_fallback $(DESTDIR)$(SYSCONFDIR)/grub.d/09_schema_fallback
	install -m 0755 scripts/09_schema_bls_save $(DESTDIR)$(SYSCONFDIR)/grub.d/09_schema_bls_save
	install -m 0755 scripts/11_schema_bls_restore $(DESTDIR)$(SYSCONFDIR)/grub.d/11_schema_bls_restore
	install -d $(DESTDIR)$(SYSCONFDIR)/schema-init/services
	install -m 0644 services/schema-bootok.svc.example $(DESTDIR)$(SYSCONFDIR)/schema-init/services/schema-bootok.svc

# SP1 cutover prerequisites — deploy the broker, its boot launcher, and the
# policy dissolver to the live /usr/local layout the shims use. Does NOT flip
# dbus.svc (that is the reboot-only, Jonathan-gated Step 6): after this, copy
# services/dbus.svc.sp1 over the live services/dbus.svc when ready.
install-dbus-sp1: schema-dbus
	install -d $(DESTDIR)/usr/local/bin
	install -m 0755 schema-dbus $(DESTDIR)/usr/local/bin/schema-dbus
	install -m 0755 scripts/schema-dbus-run.sh $(DESTDIR)/usr/local/bin/schema-dbus-run.sh
	install -d $(DESTDIR)/usr/local/lib/schema-init
	install -m 0755 tools/dbus-learn/dissect_policy.py $(DESTDIR)/usr/local/lib/schema-init/dissect_policy.py
	install -d $(DESTDIR)/etc/schema-dbus
	@# seed the activation mask only if absent, so admin edits survive reinstall
	@[ -f $(DESTDIR)/etc/schema-dbus/masked ] && echo "keeping existing /etc/schema-dbus/masked" || install -m 0644 config/schema-dbus-masked $(DESTDIR)/etc/schema-dbus/masked
	@echo
	@echo "SP1 prerequisites installed. To FLIP the bus (reboot-only, gated):"
	@echo "  touch /etc/schema-init/dbus-broker  &&  cp services/dbus.svc.sp1 <live services dir>/dbus.svc  &&  reboot"

install-migrate: schema-udev schema-systemctl verify-rules-live schema-dbus
	install -d $(DESTDIR)$(BINDIR) $(DESTDIR)$(PREFIX)/libexec/schema-init
	install -m 0755 distros/fedora-installer/migrate/schema-migrate.py $(DESTDIR)$(BINDIR)/schema-migrate
	install -m 0755 scripts/schema-first-account $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-first-account
	install -m 0755 schema-udev $(DESTDIR)$(BINDIR)/schema-udev
	install -m 0755 schema-systemctl $(DESTDIR)$(BINDIR)/schema-systemctl
	install -m 0755 distros/fedora-installer/schema-flip-apply.sh $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-flip-apply
	install -m 0755 scripts/schema-udev-flip-arm.sh $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-udev-flip-arm.sh
	install -m 0755 scripts/schema-udev-flip-backup.sh $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-udev-flip-backup.sh
	install -m 0755 distros/fedora-installer/schema-udev-flip-healthcheck.sh $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-udev-flip-healthcheck.sh
	install -m 0755 verify-rules-live $(DESTDIR)$(PREFIX)/libexec/schema-init/verify-rules-live
	install -m 0755 distros/fedora-installer/rail/scripts/schema-desktop-groups.sh $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-desktop-groups.sh
	install -m 0755 scripts/schema-mount-fstab $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-mount-fstab
	install -m 0755 scripts/schema-machine-id $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-machine-id
	install -m 0755 scripts/schema-image-finish $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-image-finish
	install -m 0755 schema-dbus $(DESTDIR)$(BINDIR)/schema-dbus
	install -m 0755 scripts/schema-dbus-run.sh $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-dbus-run.sh
	install -m 0755 scripts/schema-dbus-flip.sh $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-dbus-flip.sh
	install -m 0755 scripts/schema-dbus-flip-healthcheck.sh $(DESTDIR)$(PREFIX)/libexec/schema-init/schema-dbus-flip-healthcheck.sh
	install -m 0755 tools/dbus-learn/dissect_policy.py $(DESTDIR)$(PREFIX)/libexec/schema-init/dissect_policy.py
	install -D -m 0644 config/schema-dbus-masked $(DESTDIR)$(SYSCONFDIR)/schema-dbus/masked
	install -D -m 0644 config/dracut-schema-systemctl.conf $(DESTDIR)$(PREFIX)/lib/dracut/dracut.conf.d/90-schema-systemctl.conf
	install -m 0644 distros/fedora-installer/migrate/stage.py $(DESTDIR)$(PREFIX)/libexec/schema-init/stage.py
	install -d $(DESTDIR)$(DATADIR)/schema-init/migrate
	install -m 0644 distros/fedora-installer/migrate/prevent-set.list $(DESTDIR)$(DATADIR)/schema-init/migrate/prevent-set.list
	# Rail + KDE asset sources, mirrored at the repo-relative layout so
	# `schema-migrate --deploy` resolves them via find_source() on an RPM box
	# (no MIGRATE_REPO, no repo tree). Without these the flip deploys zero
	# services. (schema-init#121)
	install -d $(DESTDIR)$(DATADIR)/schema-init/migrate/distros/fedora-installer/rail/services
	cp -a distros/fedora-installer/rail/services/. $(DESTDIR)$(DATADIR)/schema-init/migrate/distros/fedora-installer/rail/services/
	chmod -R go-w $(DESTDIR)$(DATADIR)/schema-init/migrate/distros/fedora-installer/rail/services
	install -d $(DESTDIR)$(DATADIR)/schema-init/migrate/distros/fedora-live/units
	install -m 0644 distros/fedora-live/units/* $(DESTDIR)$(DATADIR)/schema-init/migrate/distros/fedora-live/units/
	install -d $(DESTDIR)$(DATADIR)/schema-init/migrate/distros/fedora-installer/rail/scripts
	cp -a distros/fedora-installer/rail/scripts/. $(DESTDIR)$(DATADIR)/schema-init/migrate/distros/fedora-installer/rail/scripts/
	install -d $(DESTDIR)$(DATADIR)/schema-init/migrate/distros/fedora-kde/scripts
	cp -a distros/fedora-kde/scripts/. $(DESTDIR)$(DATADIR)/schema-init/migrate/distros/fedora-kde/scripts/
	install -d $(DESTDIR)$(DATADIR)/schema-init/migrate/distros/fedora-kde/services
	cp -a distros/fedora-kde/services/. $(DESTDIR)$(DATADIR)/schema-init/migrate/distros/fedora-kde/services/
	chmod -R go-w $(DESTDIR)$(DATADIR)/schema-init/migrate/distros/fedora-kde/services
	install -d $(DESTDIR)$(DATADIR)/schema-init/migrate/distros/fedora-kde/config
	cp -a distros/fedora-kde/config/. $(DESTDIR)$(DATADIR)/schema-init/migrate/distros/fedora-kde/config/
	install -d $(DESTDIR)$(DATADIR)/schema-init/migrate/scripts
	cp -a scripts/. $(DESTDIR)$(DATADIR)/schema-init/migrate/scripts/
	install -d $(DESTDIR)$(SYSCONFDIR)/sudoers.d
	install -m 0440 distros/fedora-installer/migrate/schema-wizard.sudoers $(DESTDIR)$(SYSCONFDIR)/sudoers.d/schema-wizard

install-wizard:
	install -d $(DESTDIR)$(BINDIR) $(DESTDIR)$(PREFIX)/libexec/schema-init/wizard/qml
	install -m 0755 distros/fedora-installer/wizard/schema-wizard $(DESTDIR)$(BINDIR)/schema-wizard
	install -m 0644 distros/fedora-installer/wizard/backend.py $(DESTDIR)$(PREFIX)/libexec/schema-init/wizard/backend.py
	install -m 0644 distros/fedora-installer/wizard/core.py $(DESTDIR)$(PREFIX)/libexec/schema-init/wizard/core.py
	install -m 0644 distros/fedora-installer/wizard/status.py $(DESTDIR)$(PREFIX)/libexec/schema-init/wizard/status.py
	install -m 0644 distros/fedora-installer/wizard/controller.py $(DESTDIR)$(PREFIX)/libexec/schema-init/wizard/controller.py
	install -m 0644 distros/fedora-installer/wizard/main.py $(DESTDIR)$(PREFIX)/libexec/schema-init/wizard/main.py
	install -m 0755 distros/fedora-installer/wizard/askpass.py $(DESTDIR)$(PREFIX)/libexec/schema-init/wizard/askpass.py
	install -m 0644 distros/fedora-installer/wizard/qml/Main.qml $(DESTDIR)$(PREFIX)/libexec/schema-init/wizard/qml/Main.qml
	install -d $(DESTDIR)$(SYSCONFDIR)/xdg/autostart
	install -m 0644 distros/fedora-installer/wizard/schema-wizard.desktop $(DESTDIR)$(SYSCONFDIR)/xdg/autostart/schema-wizard.desktop
	install -d $(DESTDIR)$(PREFIX)/share/applications
	install -m 0644 distros/fedora-installer/wizard/schema-wizard-launcher.desktop $(DESTDIR)$(PREFIX)/share/applications/schema-wizard.desktop

release: all
	rm -rf $(RELDIR)
	mkdir -p $(RELDIR)
	cp $(BINS) $(RELDIR)/
	$(STRIP) $(addprefix $(RELDIR)/,$(BINS))
	cd $(RELDIR) && sha256sum $(BINS) > SHA256SUMS
	@echo
	@echo "release assets in $(RELDIR)/ (stripped):"
	@cd $(RELDIR) && ls -l $(BINS) SHA256SUMS

# Build a source RPM from tracked git content only (git archive HEAD) — never
# the working tree, so a stray built binary can't poison find-debuginfo. Mirrors
# .copr/Makefile's srpm step; assumes rpm-build is already installed.
srpm:
	@V=$$(rpmspec -q --srpm --qf '%{version}\n' schema-init.spec); \
	S=$$(git describe --exact-match --tags HEAD >/dev/null 2>&1 || echo $$(git rev-list --count HEAD).$$(git log -1 --format=%cd --date=format:%Y%m%d)git$$(git rev-parse --short=7 HEAD)); \
	mkdir -p $(RELDIR); \
	git archive --format=tar.gz --prefix=schema-init-$$V/ HEAD -o /tmp/schema-init-$$V.tar.gz; \
	{ [ -n "$$S" ] && echo "%global snapshot $$S"; cat schema-init.spec; } > /tmp/schema-init.spec; \
	rpmbuild -bs --define "_sourcedir /tmp" --define "_srcrpmdir $(abspath $(RELDIR))" /tmp/schema-init.spec; \
	ls -1 $(RELDIR)/*.src.rpm

analyze:
	$(CARGO) build --release --locked --manifest-path analyze/Cargo.toml
	cp analyze/target/release/schema-analyze .

install-analyze:
	install -D -m 0755 schema-analyze $(DESTDIR)$(BINDIR)/schema-analyze
	install -D -m 0644 analyze/schema-analyze.svc.example $(DESTDIR)$(DATADIR)/schema-init/services/schema-analyze.svc.example

schema-init-pi: src/schema-init-pi.c include/pi_bootguard.h include/pi_target.h
	$(CC) $(CFLAGS) $(STATIC_LDFLAGS) -o $@ $<

# The default CFLAGS/LDFLAGS make these pass; a packager's own flags may not,
# so this is a CI step rather than part of `make test`.
check-hardening: $(BINS) $(OBJS)
	STATIC_PIE=$(STATIC_PIE) STATIC_BINS="schema-init schema-init-pi" sh tests/test_hardening_flags.sh $(BINS) -- $(OBJS)

clean:
	rm -f $(OBJS) schema-user.o schema-user schema-analyze schema-init schema-init-static schema-ctl schema-subreaper schema-journal-sink schema-board schema-coredump schema-recorder schema-udev schema-dbus schema-systemctl schema-init-pi udev-parity verify-rules-live verify-eprops-live libatomic_asneeded.a
	rm -rf $(RELDIR) build fonts/schema-10x20.psfu.gz
	$(MAKE) -C desktop clean
	rm -rf analyze/target

# no fortify: the Fedora cross sysroot's bits/stdlib.h trips "Assumed value of
# MB_LEN_MAX wrong" under it. Plain -static: no static-pie for these.
CROSS_FLAGS = HARDEN_CFLAGS="-fstack-protector-strong -fstack-clash-protection -Wno-unused-result" LDFLAGS="-L. -static" STATIC_LDFLAGS="-L. -static"

aarch64:
	@if [ ! -f libatomic_asneeded.a ]; then ar rcs libatomic_asneeded.a; fi
	$(MAKE) CROSS_COMPILE=aarch64-linux-gnu- SYSROOT=/usr/aarch64-redhat-linux/sys-root/fc44 $(CROSS_FLAGS) schema-init-static schema-ctl schema-subreaper schema-journal-sink

armhf:
	@if [ ! -f libatomic_asneeded.a ]; then ar rcs libatomic_asneeded.a; fi
	$(MAKE) CROSS_COMPILE=arm-linux-gnu- $(CROSS_FLAGS) schema-init-static schema-ctl schema-subreaper schema-journal-sink

test: schema-init schema-init-pi schema-coredump schema-recorder schema-ctl schema-board schema-user schema-systemctl $(OBJS)
	mkdir -p $(TESTDIR)
	sh tests/check_tu_statics.sh init.o check.o engine.o
	$(CC) $(CFLAGS) tests/test_recorder.c -o $(TESTDIR)/recorder && $(TESTDIR)/recorder
	$(CC) $(CFLAGS) tests/test_recorder_scenario.c -o $(TESTDIR)/recorder-scenario -lrt && $(TESTDIR)/recorder-scenario
	sh tests/test_recorder_daemon.sh
	sh tests/test_board_look.sh
	sh tests/test_board_top.sh
	sh tests/test_desktop_groups.sh
	python3 tests/test_first_account.py
	bash tests/test_first_account_launcher.sh
	sh tests/test_machine_id.sh
	sh tests/test_plasma_layout_heal.sh
	sh tests/test_plasma_xdisplay.sh
	sh tests/test_plasma_xkb.sh
	sh tests/test_bench_summary.sh
	sh tests/test_bench_metrics.sh
	bash tests/test_bench_ab.sh
	bash tests/test_vt_handoff_sudo.sh
	sh tests/test_schema_user.sh
	sh tests/test_schema_user_reexec.sh
	sh tests/test_svc_reload_live.sh
	sh tests/test_restart_policy_live.sh
	sh tests/test_ready_socket_backoff_live.sh
	sh tests/test_notify_access_live.sh
	sh tests/test_kill_signal_live.sh
	sh tests/test_exec_dirs_live.sh
	sh tests/test_watch_path_live.sh
	sh tests/test_remain_after_exit_live.sh
	sh tests/test_timer_jitter_live.sh
	sh tests/test_seccomp_live.sh
	sh tests/test_bus_activate.sh
	sh tests/test_reload_listen.sh
	$(CC) $(CFLAGS) -DCARD_TIMEOUT_SECS=2 src/schema-user.c src/engine.c src/engine_conf.c src/schema.c src/service.c src/watch.c src/seccomp.c src/group.c src/caps.c src/ns.c src/landlock.c src/svc_serial.c src/sha256.c -lrt -o $(TESTDIR)/card-user && sh tests/test_card_timeout.sh $(TESTDIR)/card-user
	$(CC) $(CFLAGS) tests/test_reclaim.c -o $(TESTDIR)/reclaim && $(TESTDIR)/reclaim
	$(CC) $(CFLAGS) tests/test_pressure_step.c -o $(TESTDIR)/pressure && $(TESTDIR)/pressure
	$(CC) $(CFLAGS) tests/test_mem_policy.c -o $(TESTDIR)/mem-policy && $(TESTDIR)/mem-policy
	$(CC) $(CFLAGS) tests/test_next_wake.c -o $(TESTDIR)/next-wake && $(TESTDIR)/next-wake
	$(CC) $(CFLAGS) tests/test_pi_bootguard.c -o $(TESTDIR)/pi-bootguard && $(TESTDIR)/pi-bootguard
	$(CC) $(CFLAGS) tests/test_svc_dir_env.c -o $(TESTDIR)/svc-dir-env && $(TESTDIR)/svc-dir-env
	sh tests/test_pi_wrapper.sh
	sh tests/test_pi_bootok.sh
	sh tests/test_pi_kit.sh
	sh tests/test_schema_pi.sh
	sh tests/test_deb_trigger.sh
	$(MAKE) test-schema-font
	$(MAKE) test-rail-render
	$(MAKE) test-rail-state
	$(MAKE) test-rail-console
	$(MAKE) test-rail-wiring
	sh tests/test_pi_halt.sh
	sh tests/test_deb_version.sh
	sh tests/test_devuan_boot.sh
	sh tests/test_autostart_runner.sh
	sh tests/test_autologin_gpu_wait.sh
	sh tests/test_wizard_launcher.sh
	sh tests/test_image_finish.sh
	sh tests/test_relabel_return.sh
	sh tests/test_plasma_watchdog.sh
	sh tests/test_bootok.sh
	$(CC) $(CFLAGS) tests/test_ready_timer.c -o $(TESTDIR)/ready-timer && $(TESTDIR)/ready-timer
	$(CC) $(CFLAGS) tests/test_runtime_copy.c -o $(TESTDIR)/runtime-copy && $(TESTDIR)/runtime-copy
	$(CC) $(CFLAGS) tests/test_reexec_state.c -o $(TESTDIR)/reexec-state && $(TESTDIR)/reexec-state
	$(CC) $(CFLAGS) tests/test_cgroup_tiering.c -o $(TESTDIR)/tiering && $(TESTDIR)/tiering
	$(CC) $(CFLAGS) tests/test_calendar.c -o $(TESTDIR)/calendar && $(TESTDIR)/calendar
	$(CC) $(CFLAGS) tests/test_seccomp_tables.c -o $(TESTDIR)/sc-tables && $(TESTDIR)/sc-tables
	$(CC) $(CFLAGS) tests/test_seccomp.c src/seccomp.c -o $(TESTDIR)/seccomp && $(TESTDIR)/seccomp
	$(CC) $(CFLAGS) tests/test_svc_seccomp.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/svc-seccomp && $(TESTDIR)/svc-seccomp
	$(CC) $(CFLAGS) tests/test_svc_timer_keys.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/timer-keys && $(TESTDIR)/timer-keys
	$(CC) $(CFLAGS) tests/test_dynuser.c -o $(TESTDIR)/dynuser && $(TESTDIR)/dynuser
	$(CC) $(CFLAGS) tests/test_dynuser_dirs.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/dynuser-dirs && $(TESTDIR)/dynuser-dirs
	$(CC) $(CFLAGS) tests/test_supp_groups.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/supp-groups && $(TESTDIR)/supp-groups
	$(CC) $(CFLAGS) tests/test_svc_dynuser.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/svc-dynuser && $(TESTDIR)/svc-dynuser
	$(CC) $(CFLAGS) tests/test_uevent_parse.c -o $(TESTDIR)/uevent && $(TESTDIR)/uevent
	$(CC) $(CFLAGS) tests/test_dev_match.c -o $(TESTDIR)/devmatch && $(TESTDIR)/devmatch
	$(CC) $(CFLAGS) tests/test_dev_load.c -o $(TESTDIR)/devload && $(TESTDIR)/devload
	$(CC) $(CFLAGS) tests/test_symlink.c -o $(TESTDIR)/symlink && $(TESTDIR)/symlink
	$(CC) $(CFLAGS) tests/test_coldplug.c -o $(TESTDIR)/coldplug && $(TESTDIR)/coldplug
	$(CC) $(CFLAGS) tests/test_libudev_frame.c -o $(TESTDIR)/libudev && $(TESTDIR)/libudev
	$(CC) $(CFLAGS) tests/test_udev_db.c -o $(TESTDIR)/udevdb && $(TESTDIR)/udevdb
	$(CC) $(CFLAGS) tests/test_udev_ruleset.c -o $(TESTDIR)/ruleset && $(TESTDIR)/ruleset
	$(CC) $(CFLAGS) tests/test_udev_sched.c -o $(TESTDIR)/udev-sched && $(TESTDIR)/udev-sched
	$(CC) $(CFLAGS) tests/test_udev_watch.c -o $(TESTDIR)/udev-watch && $(TESTDIR)/udev-watch
	$(CC) $(CFLAGS) tests/test_udev_matcher.c -o $(TESTDIR)/matcher && $(TESTDIR)/matcher
	$(CC) $(CFLAGS) tests/test_udev_executor.c -o $(TESTDIR)/executor && $(TESTDIR)/executor
	$(CC) $(CFLAGS) -DUDEV_EXEC_TIMEOUT=1 tests/test_udev_executor.c -o $(TESTDIR)/executor-t1 && $(TESTDIR)/executor-t1
	$(CC) $(CFLAGS) tests/test_udev_r4a.c -o $(TESTDIR)/r4a && $(TESTDIR)/r4a
	$(CC) $(CFLAGS) tests/test_udev_r4b.c -o $(TESTDIR)/r4b && $(TESTDIR)/r4b
	$(CC) $(CFLAGS) tests/test_parity.c -o $(TESTDIR)/parity && $(TESTDIR)/parity
	$(CC) $(CFLAGS) tests/test_path_id.c -o $(TESTDIR)/pathid && $(TESTDIR)/pathid
	$(CC) $(CFLAGS) tests/test_usb_id.c -o $(TESTDIR)/usbid && $(TESTDIR)/usbid
	$(CC) $(CFLAGS) tests/test_input_id.c -o $(TESTDIR)/inputid && $(TESTDIR)/inputid
	$(CC) $(CFLAGS) tests/test_net_id.c -o $(TESTDIR)/netid && $(TESTDIR)/netid
	$(CC) $(CFLAGS) tests/test_blkid_pt.c -o $(TESTDIR)/blkidpt && $(TESTDIR)/blkidpt
	$(CC) $(CFLAGS) tests/test_dissect_image.c -o $(TESTDIR)/dissect && $(TESTDIR)/dissect
	$(CC) $(CFLAGS) tests/test_blkid_fs.c -o $(TESTDIR)/blkidfs && $(TESTDIR)/blkidfs
	$(CC) $(CFLAGS) tests/test_hwdb.c -o $(TESTDIR)/hwdb && $(TESTDIR)/hwdb
	$(CC) $(CFLAGS) tests/test_udev_builtins.c -o $(TESTDIR)/ub && $(TESTDIR)/ub
	$(CC) $(CFLAGS) tests/test_udev_rules.c -o $(TESTDIR)/ur && $(TESTDIR)/ur
	$(CC) $(CFLAGS) tests/test_ata_id.c -o $(TESTDIR)/ataid && $(TESTDIR)/ataid
	$(CC) $(CFLAGS) tests/test_v4l_id.c -o $(TESTDIR)/v4lid && $(TESTDIR)/v4lid
	$(CC) $(CFLAGS) tests/test_cdrom_id.c -o $(TESTDIR)/cdromid && $(TESTDIR)/cdromid
	$(CC) $(CFLAGS) tests/test_cdrom_media.c -o $(TESTDIR)/cdrommedia && $(TESTDIR)/cdrommedia
	$(CC) $(CFLAGS) tests/test_disk_links.c -o $(TESTDIR)/disklinks && $(TESTDIR)/disklinks
	$(CC) $(CFLAGS) tests/test_static_nodes.c -o $(TESTDIR)/staticnodes && $(TESTDIR)/staticnodes
	$(CC) $(CFLAGS) tests/test_run_tmpfiles.c -o $(TESTDIR)/runtmpfiles && $(TESTDIR)/runtmpfiles
	$(CC) $(CFLAGS) tests/test_etc_hostname.c src/karg.c -o $(TESTDIR)/etchostname && $(TESTDIR)/etchostname
	$(CC) $(CFLAGS) tests/test_notify.c -o $(TESTDIR)/notify && $(TESTDIR)/notify
	$(CC) $(CFLAGS) tests/test_fdstore.c -o $(TESTDIR)/fdstore && $(TESTDIR)/fdstore
	$(CC) $(CFLAGS) tests/test_fdclose.c -o $(TESTDIR)/fdclose && $(TESTDIR)/fdclose
	$(CC) $(CFLAGS) tests/test_coredump.c -o $(TESTDIR)/coredump && $(TESTDIR)/coredump
	$(CC) $(CFLAGS) tests/test_uaccess.c -o $(TESTDIR)/uaccess -lacl && $(TESTDIR)/uaccess
	$(CC) $(CFLAGS) tests/test_uaccess_apply.c -o $(TESTDIR)/uaccess-apply -lacl && $(TESTDIR)/uaccess-apply
	$(CC) $(CFLAGS) tests/test_state_colors.c -o $(TESTDIR)/state-colors && $(TESTDIR)/state-colors
	$(CC) $(CFLAGS) tests/test_ctl_colour.c -o $(TESTDIR)/ctl-colour -lutil && $(TESTDIR)/ctl-colour
	$(CC) $(CFLAGS) tests/test_board_top.c src/board_top.c -o $(TESTDIR)/board-top -lrt && $(TESTDIR)/board-top
	$(CC) $(CFLAGS) tests/test_sdbus_policy.c -o $(TESTDIR)/sdbus-policy && $(TESTDIR)/sdbus-policy
	$(CC) $(CFLAGS) tests/test_sdbus_reload.c -o $(TESTDIR)/sdbus-reload && $(TESTDIR)/sdbus-reload
	$(CC) $(CFLAGS) tests/test_sdbus_conformance.c -o $(TESTDIR)/sdbus-conf && $(TESTDIR)/sdbus-conf tests/fixtures/dbus/policy-dissolved.txt tests/fixtures/dbus/policy-golden.tsv
	$(CC) $(CFLAGS) $(DBUS_CFLAGS) tests/test_sdbus_codec.c -o $(TESTDIR)/sdbus-codec $(DBUS_LIBS) && $(TESTDIR)/sdbus-codec
	$(CC) $(CFLAGS) tests/test_sdbus_names.c -o $(TESTDIR)/sdbus-names && $(TESTDIR)/sdbus-names
	$(CC) $(CFLAGS) tests/test_sdbus_match.c -o $(TESTDIR)/sdbus-match && $(TESTDIR)/sdbus-match
	$(CC) $(CFLAGS) tests/test_sdbus_reply.c -o $(TESTDIR)/sdbus-reply && $(TESTDIR)/sdbus-reply
	$(CC) $(CFLAGS) tests/test_sdbus_state.c -o $(TESTDIR)/sdbus-state && $(TESTDIR)/sdbus-state
	$(CC) $(CFLAGS) tests/test_sdbus_conn.c -o $(TESTDIR)/sdbus-conn && $(TESTDIR)/sdbus-conn
	$(CC) $(CFLAGS) tests/test_sdbus_auth.c -o $(TESTDIR)/sdbus-auth && $(TESTDIR)/sdbus-auth
	$(CC) $(CFLAGS) $(DBUS_CFLAGS) tests/test_sdbus_driver.c -o $(TESTDIR)/sdbus-driver $(DBUS_LIBS) && $(TESTDIR)/sdbus-driver
	$(CC) $(CFLAGS) $(DBUS_CFLAGS) tests/test_sdbus_route.c -o $(TESTDIR)/sdbus-route $(DBUS_LIBS) && $(TESTDIR)/sdbus-route
	$(CC) $(CFLAGS) $(DBUS_CFLAGS) tests/test_sdbus_wire.c -o $(TESTDIR)/sdbus-wire $(DBUS_LIBS) && $(TESTDIR)/sdbus-wire
	$(CC) $(CFLAGS) $(DBUS_CFLAGS) tests/test_sdbus_forward.c -o $(TESTDIR)/sdbus-forward $(DBUS_LIBS) && $(TESTDIR)/sdbus-forward
	$(CC) $(CFLAGS) tests/test_sdbus_activate.c -o $(TESTDIR)/sdbus-activate && $(TESTDIR)/sdbus-activate
	$(CC) $(CFLAGS) tests/test_systemctl_shim.c -o $(TESTDIR)/systemctl && $(TESTDIR)/systemctl
	$(CC) $(CFLAGS) tests/test_service_env.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/env && $(TESTDIR)/env
	$(CC) $(CFLAGS) tests/test_mountns_parse.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/mountns && $(TESTDIR)/mountns
	$(CC) $(CFLAGS) tests/test_mountns_rw.c src/ns.c -o $(TESTDIR)/mountns-rw && $(TESTDIR)/mountns-rw
	$(CC) $(CFLAGS) tests/test_kernel_ns.c src/ns.c src/caps.c -o $(TESTDIR)/kns && $(TESTDIR)/kns
	$(CC) $(CFLAGS) tests/test_svc_dropins.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/dropins && $(TESTDIR)/dropins
	$(CC) $(CFLAGS) tests/test_svc_rlimits.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/rlimits && $(TESTDIR)/rlimits
	$(CC) $(CFLAGS) tests/test_svc_serial.c src/svc_serial.c src/svc_keys.c src/sha256.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/svc-serial && $(TESTDIR)/svc-serial
	sh tests/test_svc_serial_keys.sh
	sh tests/test_check_mode.sh
	rm -rf $(TESTDIR)/vb-*
	$(CC) $(CFLAGS) tests/test_verify_baseline.c src/verify_baseline.c src/sha256.c -o $(TESTDIR)/verify-baseline && $(TESTDIR)/verify-baseline $(TESTDIR)
	$(CC) $(CFLAGS) tests/test_verify_boot.c src/verify_boot.c src/karg.c -o $(TESTDIR)/verify-boot && $(TESTDIR)/verify-boot $(TESTDIR)
	rm -rf $(TESTDIR)/vr-*
	$(CC) $(CFLAGS) -DSCHEMA_VERIFY_TESTHOOKS tests/test_verify_root.c src/verify_root.c src/verify_boot.c src/karg.c -o $(TESTDIR)/verify-root && $(TESTDIR)/verify-root $(TESTDIR)
	rm -rf $(TESTDIR)/vk-*
	$(CC) $(CFLAGS) -DSCHEMA_VERIFY_TESTHOOKS tests/test_verify_disk.c src/verify_disk.c src/verify_root.c src/verify_boot.c src/karg.c -o $(TESTDIR)/verify-disk && $(TESTDIR)/verify-disk $(TESTDIR)
	rm -rf $(TESTDIR)/vd-*
	$(CC) $(CFLAGS) tests/test_verify_diff.c src/verify_diff.c src/verify_baseline.c src/svc_keys.c src/sha256.c -o $(TESTDIR)/verify-diff && $(TESTDIR)/verify-diff $(TESTDIR)
	sh tests/test_shipped_svc.sh
	$(CC) $(CFLAGS) $(LDFLAGS) -DSCHEMA_VERIFY_TESTHOOKS -o $(TESTDIR)/schema-ctl-testhooks $(SCHEMA_CTL_SRCS) -lrt
	$(CC) $(CFLAGS) tests/test_verify.c $(filter-out src/schema-ctl.c,$(SCHEMA_CTL_SRCS)) -o $(TESTDIR)/verify-unit && $(TESTDIR)/verify-unit
	sh tests/test_verify_cli.sh $(TESTDIR)/schema-ctl-testhooks
	sh tests/test_ctl_log.sh $(TESTDIR)/schema-ctl-testhooks
	sh tests/test_ctl_unknown.sh $(TESTDIR)/schema-ctl-testhooks
	sh tests/test_verify_gate.sh $(TESTDIR)/schema-ctl-testhooks
	sh tests/test_gate_callers.sh
	sh tests/test_snapshot_arm_gate.sh
	sh tests/test_snapshot_prune.sh
	sh tests/test_snapshot_identity.sh
	python3 tests/test_akmod_test.py
	python3 tests/test_schema_upgrade.py
	python3 tests/test_schema_rail.py
	$(CC) $(CFLAGS) tests/test_svc_audit0.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/audit0 && $(TESTDIR)/audit0
	sh tests/test_zram_sizes.sh
	sh tests/test_binfmt_apply.sh
	sh tests/test_system_update.sh
	sh tests/test_upgrade_verdict.sh
	$(CC) $(CFLAGS) tests/test_group_key.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/groupkey && sh tests/test_group_key.sh $(TESTDIR)/groupkey
	$(CC) $(CFLAGS) tests/test_cap_parse.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/cap-parse && $(TESTDIR)/cap-parse
	$(CC) $(CFLAGS) tests/test_ambient_caps.c src/caps.c -o $(TESTDIR)/ambient-caps && $(TESTDIR)/ambient-caps
	$(CC) $(CFLAGS) tests/test_svc_stopcmds.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/stopcmds && $(TESTDIR)/stopcmds
	$(CC) $(CFLAGS) tests/test_watch.c src/watch.c -o $(TESTDIR)/watch && $(TESTDIR)/watch
	$(CC) $(CFLAGS) tests/test_svc_watch.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/svc-watch && $(TESTDIR)/svc-watch
	$(CC) $(CFLAGS) tests/test_svc_sched.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/sched && $(TESTDIR)/sched
	$(CC) $(CFLAGS) tests/test_svc_reload.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/svcreload && $(TESTDIR)/svcreload
	$(CC) $(CFLAGS) tests/test_svc_restart_policy.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/restartpol && $(TESTDIR)/restartpol
	$(CC) $(CFLAGS) tests/test_svc_kill_mode.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/killmode && $(TESTDIR)/killmode
	$(CC) $(CFLAGS) tests/test_svc_exec_dirs.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/execdirs && $(TESTDIR)/execdirs
	$(CC) $(CFLAGS) tests/test_svc_verify.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/verify && $(TESTDIR)/verify
	$(CC) $(CFLAGS) tests/test_service_cycles.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/cycles && $(TESTDIR)/cycles
	$(CC) $(CFLAGS) tests/test_service_order.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/order && $(TESTDIR)/order
	$(CC) $(CFLAGS) tests/test_ctl_gate.c -o $(TESTDIR)/ctl-gate && $(TESTDIR)/ctl-gate
	$(CC) $(CFLAGS) tests/test_cgroup_kill.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c -lrt -o $(TESTDIR)/cgkill && $(TESTDIR)/cgkill
	$(CC) $(CFLAGS) tests/test_landlock_tcp.c src/landlock.c -o $(TESTDIR)/landlock-tcp && $(TESTDIR)/landlock-tcp
	$(CC) $(CFLAGS) tests/test_engine_conf.c src/engine.c src/engine_conf.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c src/svc_serial.c src/sha256.c -lrt -o $(TESTDIR)/engine-conf && $(TESTDIR)/engine-conf
	$(CC) $(CFLAGS) tests/test_update_profile.c src/engine.c src/engine_conf.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c src/svc_serial.c src/sha256.c -lrt -o $(TESTDIR)/update-profile && $(TESTDIR)/update-profile

# libFuzzer + ASan/UBSan over schema-dbus's untrusted-input parsers (wire header
# + reforward round trip, SASL auth, match rules). Needs clang + compiler-rt.
# FUZZ_SECONDS per target; new corpus + crashes land in /tmp/schema-fuzz/.
FUZZ_SECONDS ?= 60
fuzz:
	@mkdir -p /tmp/schema-fuzz
	@for t in wire auth match; do \
		clang -D_GNU_SOURCE -g -O1 -fsanitize=fuzzer,address,undefined -fno-sanitize-recover=undefined \
			tests/fuzz/fuzz_$$t.c -o /tmp/schema-fuzz/fuzz_$$t || exit 1; \
		mkdir -p /tmp/schema-fuzz/corpus_$$t; \
		/tmp/schema-fuzz/fuzz_$$t -max_total_time=$(FUZZ_SECONDS) -rss_limit_mb=2048 \
			-artifact_prefix=/tmp/schema-fuzz/crash_$$t- \
			/tmp/schema-fuzz/corpus_$$t tests/fuzz/seeds/$$t || exit 1; \
	done

# Everything a contributor can run locally without a reboot: the C unit tests
# above plus the Python integration suite (doctor / logind / migrate / wizard).
# Each tests/test_*.py runs standalone and exits nonzero on failure. The wizard
# tests render PySide6 offscreen.
test-all: test
	@fail=0; for t in tests/test_*.py; do \
		printf '=== %s ===\n' "$$t"; \
		QT_QPA_PLATFORM=offscreen python3 "$$t" || fail=1; \
	done; \
	if [ "$$fail" != 0 ]; then echo "PYTHON SUITE FAILED"; exit 1; fi

# The 11-18 regression against the real trees (v0.4.27 -> 434dcac): builds both
# in temp worktrees, so it stays out of `make test`.
test-verify-regression:
	mkdir -p $(TESTDIR)
	$(CC) $(CFLAGS) tests/verify_regress_diff.c src/verify_diff.c src/verify_baseline.c src/svc_keys.c src/sha256.c -o $(TESTDIR)/verify-regress-diff
	sh tests/test_verify_regression.sh $(TESTDIR)/verify-regress-diff

verify-live:
	sh tests/sdbus_live_interop.sh
	sh tests/verify_disk_links_live.sh
	sh tests/verify_uaccess_live.sh
	sh tests/verify_db_live.sh

# root + loop: verify's inspection never writes to a dirty filesystem (run `make test` first, as yourself)
verify-nowrite-live:
	sh tests/verify_nowrite_live.sh

# root: a hostile fake init= under verify's sandbox (tests/test_verify_root.c)
verify-sandbox-live:
	@mkdir -p $(TESTDIR)
	rm -rf $(TESTDIR)/vr-* /tmp/vr-sandbox-*
	$(CC) $(CFLAGS) -DSCHEMA_VERIFY_TESTHOOKS tests/test_verify_root.c src/verify_root.c src/verify_boot.c src/karg.c -o $(TESTDIR)/verify-root
	$(TESTDIR)/verify-root $(TESTDIR) > $(TESTDIR)/sandbox.out; rc=$$?; cat $(TESTDIR)/sandbox.out; \
		[ $$rc = 0 ] && grep -q '^ok sandbox: hostile init contained' $(TESTDIR)/sandbox.out

# Local-only: prove the C policy engine byte-identical against the PRIVATE
# 14,979-msg SP0 corpus. Corpus + its derivatives never leave the machine
# (tests/dbus-corpus/* is gitignored), so this is not part of `make test`.
verify-dbus-conformance:
	cd tools/dbus-learn && python3 emit_conformance_golden.py \
	  ../../tests/dbus-corpus/capture-20260902.jsonl \
	  ../../tests/dbus-corpus/policy-dissolved-full.txt \
	  ../../tests/dbus-corpus/policy-golden-full.tsv
	$(CC) $(CFLAGS) tests/test_sdbus_conformance.c -o $(TESTDIR)/sdbus-conf-full
	$(TESTDIR)/sdbus-conf-full tests/dbus-corpus/policy-dissolved-full.txt tests/dbus-corpus/policy-golden-full.tsv

# Network: fetches the pinned packages in tools/compat-corpus.lock.json (cached
# by hash under COMPAT_DIR) and runs the corpus over each distro as a foreign tree.
COMPAT_DIR ?= build/compat
compat-corpus: schema-init
	tools/compat-fetch.py $(COMPAT_DIR)
	tools/compat-corpus.py --skip-systemd --label fedora-host --json $(COMPAT_DIR)/fedora-host.json /usr/lib/systemd/system
	tools/compat-corpus.py --foreign --security apparmor,audit --label debian-trixie --json $(COMPAT_DIR)/debian-trixie.json $(COMPAT_DIR)/debian-trixie
	tools/compat-corpus.py --foreign --security apparmor,audit --label ubuntu-noble --json $(COMPAT_DIR)/ubuntu-noble.json $(COMPAT_DIR)/ubuntu-noble
	tools/compat-corpus.py --foreign --label arch --json $(COMPAT_DIR)/arch.json $(COMPAT_DIR)/arch

# Network + KVM: compat-corpus's trees, each imported unit run under the real
# PID 1 in a QEMU guest with its mapped directives checked in force (stage 3)
compat-enforce: compat-corpus
	tools/compat-enforce.py --skip-systemd --label fedora-host --json $(COMPAT_DIR)/enforce-fedora-host.json /usr/lib/systemd/system
	tools/compat-enforce.py --foreign --security apparmor,audit --label debian-trixie --json $(COMPAT_DIR)/enforce-debian-trixie.json $(COMPAT_DIR)/debian-trixie
	tools/compat-enforce.py --foreign --security apparmor,audit --label ubuntu-noble --json $(COMPAT_DIR)/enforce-ubuntu-noble.json $(COMPAT_DIR)/ubuntu-noble
	tools/compat-enforce.py --foreign --label arch --json $(COMPAT_DIR)/enforce-arch.json $(COMPAT_DIR)/arch

.PHONY: all analyze install-analyze clean install install-migrate install-wizard install-dbus-sp1 snapshot safe-install release srpm aarch64 armhf desktop test test-all fuzz test-verify-regression verify-live verify-nowrite-live verify-sandbox-live verify-dbus-conformance compat-corpus compat-enforce



# The schema font is generated, then committed (fonts/schema-10x20.{bdf,psfu},
# src/schema_font.c), so building schema-init needs no python3. Regenerate after
# editing tools/mkschemafont.py; test-schema-font fails if the copies drift.
font:
	python3 -I tools/mkschemafont.py fonts/ter-u20n.bdf fonts/schema-10x20.bdf
	python3 -I tools/bdf2psf.py fonts/schema-10x20.bdf fonts/schema-10x20.psfu
	python3 -I tools/psf2c.py fonts/schema-10x20.psfu src/schema_font.c

test-schema-font:
	$(CC) $(CFLAGS) tests/test_schema_font.c src/schema_font.c -o $(TESTDIR)/schema-font && $(TESTDIR)/schema-font
	TESTDIR='$(TESTDIR)' sh tests/test_font_drift.sh

test-rail-render:
	$(CC) $(CFLAGS) tests/test_rail_render.c src/rail.c src/schema_font.c -o $(TESTDIR)/rail-render && $(TESTDIR)/rail-render

test-rail-state:
	$(CC) $(CFLAGS) tests/test_rail_state.c src/rail.c src/schema_font.c -o $(TESTDIR)/rail-state && $(TESTDIR)/rail-state
	sh tests/test_rail_events.sh

test-rail-console:
	$(CC) $(CFLAGS) tests/test_rail_console.c src/rail_console.c src/schema_font.c -o $(TESTDIR)/rail-console && $(TESTDIR)/rail-console

test-rail-wiring:
	$(CC) $(CFLAGS) tests/test_rail_wiring.c src/engine.c src/engine_conf.c src/service.c src/watch.c src/seccomp.c src/schema.c src/group.c src/caps.c src/ns.c src/landlock.c src/svc_serial.c src/sha256.c -lrt -o $(TESTDIR)/rail-wiring && $(TESTDIR)/rail-wiring
