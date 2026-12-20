# Live ISO that already runs schema-init: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The Fedora KDE live ISO boots schema-init as PID 1 by default, with
the udev and dbus flips already done. An install from it boots schema-init from
its first boot.

**Architecture:** A new `schema-migrate --image` mode runs the existing deploy
against the image root inside kiwi's `config.sh` chroot. It swaps every
host-dependent step for an image-safe one, then finalizes both flips through
the existing flip helper and writes `R3_DONE` last. `build-live.sh` inserts
that call at a checked anchor, patches the live grub template, and verifies the
result from outside the chroot.

**Tech Stack:** Python 3 stdlib (`schema-migrate.py`), POSIX sh rail scripts,
bash (`build-live.sh`), kiwi-ng with fedora-kiwi-descriptions, QEMU/OVMF for
verification.

**Spec:** `docs/superpowers/specs/2026-12-18-live-iso-preflipped-design.md`

## Global Constraints

- The running-box deploy path (`--deploy`) must not change behavior. Every
  existing `tests/test_migrate_*.py` passes untouched.
- `stage.py`'s `VALID` graph is not modified. Image mode writes `R3_DONE`
  through `stage.write_stage`, last, only after the flips verify.
- Image mode runs only when `SCHEMA_IMAGE_BUILD=1` is set and PID 1 is not an
  init. Otherwise it exits 2 and changes nothing.
- Image mode never runs: `grubby`, `grub2-*`, `btrfs`, `reboot`, `dnf`,
  `usermod`, `systemctl` against a manager, `udevadm`, `blkid`. It never reads
  `/proc/modules`, `os.uname()`, `boot_id` or `/proc/stat`.
- Kiwi pins stay as they are: F44 `dfc49a5`, F45 `daf3593`.
- The boot entry's init path is `init=/usr/bin/schema-init` (`INIT_PATH`).
- Boot-menu titles are exactly `Start Fedora KDE with schema-init` and
  `Start Fedora KDE (stock systemd)`.
- Installer note text, exactly: `To install, reboot and pick "Start Fedora KDE (stock systemd)"`.
  It ships only if Task 8 finds the installer can't run under schema-init.
- Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Build in a real clone, not a worktree. Commit before every ISO build. Use a
  fresh WORKDIR per build.

## Review Focus

1. **`--image` run on a real machine by mistake.** It must refuse with exit 2
   and touch nothing. Task 1 pins this with the env var set but PID 1 an init.
2. **An image with two kernels installed**, e.g. kernel and kernel-debug.
   Refuse, don't guess. Pinned in Task 2.
3. **The live image's fstab has entries.** No `mount-*.svc` may come from it.
   The runtime mounter handles the installed fstab. Pinned in Task 2.
4. **The flip helper fails partway**, e.g. the dbus scratch-socket check fails
   in the chroot. The stage must stay unwritten and the exit non-zero, so the
   build fails. Pinned in Task 3.
5. **`--uninstall` on an image-born box** whose manifest has no grub state. It
   must refuse with a clear message until a stock BLS entry exists on disk.
   Pinned in Task 4.

---

### Task 1: Image context and refusal

**Files:**
- Modify: `distros/fedora-installer/migrate/schema-migrate.py` (new helpers
  near `_boot_id`, ~L1061)
- Test: `tests/test_migrate_image.py` (new; same standalone `check()` style as
  `tests/test_migrate_advanced_flags.py`; picked up by `make test`'s
  `tests/test_*.py` loop)

**Interfaces:**
- Produces: `image_context(proc_root="/proc") -> bool`. True only when
  `os.environ.get("SCHEMA_IMAGE_BUILD") == "1"` and `/proc/1/comm` is missing
  or is not one of `{"systemd", "schema-init", "init"}`.
- Produces: `class ImageRefused(RuntimeError)`.

- [ ] **Step 1: Write failing tests** in `tests/test_migrate_image.py`. Use a
  fake proc tree under tempdir, passed as `proc_root`:
  - `image_context` is False with no env var, even with `1/comm` missing.
  - It is False with env=1 and `1/comm` = `systemd\n`.
  - It is False with env=1 and `1/comm` = `schema-init\n`.
  - It is True with env=1 and no `1/comm`.
  - It is True with env=1 and `1/comm` = `bash\n`.
- [ ] **Step 2: Run** `python3 tests/test_migrate_image.py`. Expected: FAIL
  (`image_context` undefined).
- [ ] **Step 3: Implement** `image_context` and `ImageRefused`.
- [ ] **Step 4: Run** the test. Expected: all PASS.
- [ ] **Step 5: Commit** `migrate: image-build context detection (#680)`.

### Task 2: Image profile and image-safe rail steps

**Files:**
- Modify: `distros/fedora-installer/migrate/schema-migrate.py`:
  `build_profile` L261, `generate_module_load` L801, `_write_mount_barrier`
  ~L690, `generate_host_units` L650
- Create: `distros/fedora-installer/rail/services/desktop-groups.svc`
- Create: `distros/fedora-installer/rail/scripts/schema-desktop-groups.sh`
- Modify: `distros/fedora-installer/migrate/prevent-set.list`: add
  `service desktop-groups` (wizard boxes get it too, which is harmless)
- Modify: `Makefile` and `schema-init.spec` where the other rail scripts
  install, so `schema-desktop-groups.sh` lands in
  `/usr/libexec/schema-init/`
- Test: `tests/test_migrate_image.py`, `tests/test_desktop_groups.sh` (new)

**Interfaces:**
- Consumes: `image_context` (Task 1).
- Produces: `image_kernel(root=ROOT) -> str`. Returns the single version that
  has both `lib/modules/<v>/` and `lib/modules/<v>/vmlinuz`. Raises
  `ImageRefused` if there is not exactly one.
- Produces: `build_image_profile() -> dict`. Same keys as `build_profile`:
  `user=None`, `uid=None`, `mounts=[]`, `bootloader="image"`,
  `kernel=image_kernel()`. `services` is classified from the
  `enabled_units()` names in `schema-import.py` (strip `.service`), not from
  `running_services`.
- Produces: `generate_module_load(manifest, dry_run=False, image=False)`. When
  `image=True` it writes `coldplug-modules.svc` and a script that is only
  `#!/bin/sh\nexit 0\n`, and it never opens `/proc/modules`.
- Produces: `install_runtime_mount_fstab(manifest)`. Copies
  `rail/services/mount-fstab.svc` into `/etc/schema-init/services/`.
  `_write_mount_barrier` already leaves a runtime one alone.
- Produces: `desktop-groups.svc`, a oneshot with `needs_root=1`, `critical=0`,
  `NO_HARDENING`, and `dep=livesys` only if `livesys.svc` exists at deploy
  time (see Task 5). Add `dep=desktop-groups` to `plasma-autologin` via
  `_add_unit_dep`.
- Produces: `schema-desktop-groups.sh`. For each `/etc/passwd` uid in
  1000–64999, it runs `usermod -aG` on the subset of `video,render,input,audio`
  present in `/etc/group`. Always exits 0. `SCHEMA_PASSWD`/`SCHEMA_GROUP`
  override the paths for the test.

- [ ] **Step 1: Write failing tests** in `tests/test_migrate_image.py`, against
  a fake image root (layout as in `fresh_root()` of
  `test_migrate_advanced_flags.py`, plus `lib/modules/6.18.0/vmlinuz`):
  - `image_kernel()` returns `"6.18.0"`.
  - Adding `lib/modules/6.18.0+debug/vmlinuz` raises `ImageRefused`.
  - Removing all of them raises `ImageRefused`.
  - `build_image_profile()["mounts"] == []` while `etc/fstab` has a `/home`
    line, and `["user"] is None`.
  - `generate_module_load(m, image=True)` writes
    `usr/local/bin/schema-coldplug-modules.sh` whose content has no
    `modprobe`. Prove it never reads `/proc/modules` by monkeypatching
    `builtins.open` to raise on that path.
  - After `install_runtime_mount_fstab`, `etc/schema-init/services/mount-fstab.svc`
    contains `exec=/usr/libexec/schema-init/schema-mount-fstab`.
- [ ] **Step 2: Write failing** `tests/test_desktop_groups.sh`. Fake passwd:
  `root:0`, `liveuser:1000`, `nobody:65534`. Fake group with
  `video,input,audio` (no `render`). Put a `usermod` stub on PATH that logs
  its argv. Assert exactly one call: `-aG video,input,audio liveuser`. Assert
  the exit is 0 even when the stub fails.
- [ ] **Step 3: Run both.** Expected: FAIL.
- [ ] **Step 4: Implement** the functions, svc and script above, and the
  Makefile/spec install lines.
- [ ] **Step 5: Run** both tests and the full `make test`. Expected: PASS, and
  every existing `test_migrate_*` still passes.
- [ ] **Step 6: Commit** `migrate: image profile, runtime mounts, boot-time desktop groups (#680)`.

### Task 3: `do_image_deploy` and flip finalization

**Files:**
- Modify: `distros/fedora-installer/migrate/schema-migrate.py`: new
  `do_image_deploy` beside `do_deploy` (~L1380), `finalize_image_flips` beside
  `confirm_dbus` (~L1122), `Manifest` (add `image` field, L518)
- Test: `tests/test_migrate_image.py`

**Interfaces:**
- Consumes: Task 1 and Task 2 functions; existing `deploy_prevent_set`,
  `generate_udev_units`, `install_flip_seatbelt`, `generate_nm_config`,
  `install_unit_helpers`, `install_session_support`, `import_enabled_units`,
  `install_kernel_hook`, `_add_unit_dep`.
- Produces: `do_image_deploy(run=subprocess.run, flip=_default_flip) -> Manifest`.
  It raises `ImageRefused` unless `image_context()`. Its order:
  1. profile and module steps (Task 2)
  2. `provision_binaries(prebuilt=True)`
  3. prevent set
  4. udev units
  5. seatbelt
  6. NM config
  7. `_add_unit_dep` calls as in `do_deploy`
  8. unit helpers
  9. session support
  10. `import_enabled_units`
  11. `install_runtime_mount_fstab`
  12. `install_kernel_hook`
  13. `boot-default` marker
  14. save the manifest with `image=True`
  15. `finalize_image_flips(flip)`

  It skips:
  - `take_snapshot`
  - `install_packages`
  - `ensure_user_groups`
  - `ensure_grub_menu_visible`
  - `seed_boot_entries`
  - `write_recovery_card` (there is no home)
  - `reboot_pending`
- Produces: `finalize_image_flips(flip=_default_flip) -> None`. It calls
  `flip("arm")`, `flip("confirm")`, `flip("dbus-arm")`, `flip("dbus-confirm")`
  in that order, and raises `RuntimeError` naming the step on the first
  non-zero. It then checks on disk that:
  - `UDEV_LIVE_FLAG` exists;
  - `var/lib/schema-init/firstboot.state` reads `done`;
  - `etc/schema-init/dbus-broker` exists;
  - `var/lib/schema-init/dbus-flip.state` reads `done`;
  - `var/lib/schema-init/dbus.svc.stock` and
    `usr/bin/schema-udev.bak-preflip` exist.

  Only then does it call
  `stage.write_stage(stage.R3_DONE, root=ROOT, extra={"image": True})`.
- `Manifest.save`/`load` round-trip the boolean `image` (default False).

- [ ] **Step 1: Write failing tests** (fake image root and a recording `run`):
  - With a fake `flip` that returns rc 0 and writes the expected files,
    `do_image_deploy()` ends with stage `R3_DONE` and
    `read_extra()["image"] is True`, and the manifest JSON has
    `"image": true`.
  - The recorded `run` calls contain none of these argv[0] values: `grubby`,
    `grub2-mkconfig`, `grub2-editenv`, `btrfs`, `dnf`, `usermod`, `reboot`,
    `systemctl`, `udevadm`, `blkid`, `findmnt`.
  - `flip` is called in the order
    `["arm","confirm","dbus-arm","dbus-confirm"]`.
  - With a fake `flip` returning rc 1 on `dbus-arm`: `RuntimeError` mentioning
    `dbus-arm`, and `read_stage()` is `INSTALLED`.
  - With all flips rc 0 but `dbus-flip.state` reading `armed`:
    `RuntimeError`, and the stage is still `INSTALLED`.
  - Without `SCHEMA_IMAGE_BUILD`: `ImageRefused`, and the root tree is
    byte-identical before and after (compare a sorted walk of paths and
    sizes).
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the test and `make test`. Expected: PASS.
- [ ] **Step 5: Commit** `migrate: image deploy with finalized flips (#680)`.

### Task 4: CLI `--image` and image-aware `--uninstall`

**Files:**
- Modify: `distros/fedora-installer/migrate/schema-migrate.py`: `main` L1500,
  `uninstall` L571
- Test: `tests/test_migrate_image.py`, plus the existing
  `tests/test_migrate_uninstall.py` (must pass unchanged)

**Interfaces:**
- Consumes: `do_image_deploy`, `ImageRefused`, `Manifest.image`,
  `stock_entries()`.
- Produces: `schema-migrate --image`. It logs to
  `/var/log/schema-init/image-build.log` and returns 0 on success, 2 on
  `ImageRefused` (with the message on stderr), and 1 on any other error.
- Produces: `uninstall()`. When `Manifest.load().image` is set and
  `stock_entries()` is empty, it raises
  `RuntimeError("this system was installed from the schema-init live ISO and has no stock boot entry yet — boot it once after a kernel install, or add one with kernel-install, then retry")`
  and removes nothing. With a stock entry present it proceeds as today.
  `restore_grub({})` must be a no-op; verify that and guard it if not.

- [ ] **Step 1: Write failing tests:**
  - `main(["--image"])` without the env var returns 2.
  - `main(["--image"])` with the env var and a fake flip returns 0, with stage
    R3_DONE.
  - On an image manifest with no stock entry, `main(["--uninstall"])` fails
    with the message above, and the rail files still exist.
  - After adding `boot/loader/entries/f-6.18.0.conf` (`version 6.18.0`),
    uninstall removes the rail files and doesn't call `grub2-editenv` with an
    empty saved entry.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the test, `tests/test_migrate_uninstall.py` and
  `tests/test_migrate_cli.py`. Expected: PASS.
- [ ] **Step 5: Commit** `migrate: --image CLI and image-aware uninstall (#680)`.

### Task 5: Live plumbing under the rail (livesys, display manager, ordering)

**Files:**
- Read first, no commit: the real `livesys.service`, `livesys-late.service`
  and their helpers from the `livesys-scripts` RPM for F44 and F45. Get them
  with `podman run --rm registry.fedoraproject.org/fedora:$REL sh -c 'dnf -q download livesys-scripts && rpm2cpio *.rpm | cpio -t'`
  then extract the units. Also check which display-manager unit the KDE live
  image enables (`sddm.service` or `plasmalogin.service`).
- Modify: `distros/fedora-installer/migrate/schema-import.py` (condition and
  `ExecCondition` handling near L1187 and L1707), or `prevent-set.list`
  `exclude` lines, per what the real units need
- Modify: `schema-migrate.py`: in image mode, `plasma-autologin` and
  `desktop-groups` get `dep=livesys` (and `livesys-late` if it creates the
  user) when the imported `.svc` exists
- Test: `tests/test_migrate_image.py`, plus fixtures under
  `tests/fixtures/livesys-f44/` and `tests/fixtures/livesys-f45/`, which are
  verbatim copies of the real unit files

**Interfaces:**
- Consumes: `import_enabled_units`, `_add_unit_dep`.
- Produces: imported `livesys.svc` and `livesys-late.svc` carrying
  `kernel_cmdline=rd.live.image` (or the units' real condition, verbatim). A
  condition-skipped oneshot must satisfy its dependents: check `service.c`
  ~L1340. If it doesn't, the fix belongs there, with its own C test.
- Produces: no `sddm.svc` or `plasmalogin.svc` in an image rail.

- [ ] **Step 1: Pull the real units** for F44 and F45 into the fixtures dir.
  Note any `ExecCondition=`, `ConditionKernelCommandLine=`, `Before=`, or
  `WantedBy=` they carry.
- [ ] **Step 2: Write failing tests.** Image deploy over a fake root carrying
  those fixtures enabled (`.wants` links as in the real RPM), plus an enabled
  display-manager unit. Assert:
  - `livesys.svc` exists with its kernel-cmdline condition;
  - `plasma-autologin.svc` lists `dep=livesys` and `dep=desktop-groups`;
  - `desktop-groups.svc` lists `dep=livesys`;
  - no display-manager `.svc` exists.
- [ ] **Step 3: Write a failing C test** only if `service.c` doesn't treat a
  condition-skipped oneshot as satisfied. Model it on the existing service
  tests that `make test` runs.
- [ ] **Step 4: Run.** Expected: FAIL.
- [ ] **Step 5: Implement** the importer, exclude and dep changes.
- [ ] **Step 6: Run** the tests and `make test`. Expected: PASS.
- [ ] **Step 7: Commit** `migrate: carry Fedora live session plumbing in image mode (#680)`.

### Task 6: `build-live.sh`: hook, menu, outside-chroot checks

**Files:**
- Modify: `distros/fedora-live/build-live.sh`
- Create: `distros/fedora-live/image-hook.sh`. This is the block inserted into
  `config.sh`: `SCHEMA_IMAGE_BUILD=1 /usr/bin/schema-migrate --image || exit 1`,
  guarded by `[[ "$kiwi_profiles" == *"Live"* ]]`.
- Create: `distros/fedora-live/check-image.sh ROOT`, the outside-chroot
  assertions
- Test: `tests/test_build_live_patch.sh` (new; runs the patch functions
  against both pinned `config.sh` and grub template copies, which are checked
  into `tests/fixtures/kiwi-f44/` and `tests/fixtures/kiwi-f45/`)

**Interfaces:**
- Produces, in `build-live.sh`:
  - `patch_config_sh FILE`. Inserts the contents of `image-hook.sh`
    immediately before the file's only top-level `^exit 0$` line (its last
    line: L543 at `daf3593`, L555 at `dfc49a5`). Don't anchor on
    `# Do this last for obvious reasons.`: that line sits inside a
    FEX-profile-only block. It exits 1 if `^exit 0$` occurs 0 or ≥2 times, or
    if the hook marker is already present.
  - `patch_grub_template FILE`. Rewrites the first `menuentry "Start ${title}"`
    title to `Start Fedora KDE with schema-init` and appends
    ` init=/usr/bin/schema-init` to its `linux` line. Does the same for the
    media-check entry. Adds a new top-level
    `menuentry "Start Fedora KDE (stock systemd)"` with unchanged
    `${boot_options}`, placed right after the first entry. Adds the init arg
    to the basic-graphics entry. Changes `set default="1"` to
    `set default="0"`. Exits 1 if any anchor is missing.
- Adds `--add-package schema-init --add-package schema-init-migrate`, plus
  `seatd egl-wayland` and `dbus-daemon` (F45) to the kiwi call. Check the real
  subpackage names in `schema-init.spec` first.
- `check-image.sh ROOT` exits non-zero, naming the first miss, unless:
  - `ROOT/etc/schema-init/services/` has ≥ 20 `.svc` files;
  - `ROOT/var/lib/schema-init/wizard-stage.json` has stage `R3_DONE` and
    `image` true;
  - `ROOT/etc/schema-init/boot-default` exists, and so does
    `ROOT/usr/lib/kernel/install.d/99-schema-init.install`;
  - both flip state files read `done`;
  - `livesys.svc` contains `kernel_cmdline`;
  - no `sddm.svc` or `plasmalogin.svc` exists.

  Run it against kiwi's prepared root (`$WORK/out-build/build/image-root`)
  between `system prepare` and `system create`. That means splitting
  `system build` into `system prepare` and `system create` with the same
  arguments. If kiwi's prepare/create split can't carry the bundle-format
  arguments, run `check-image.sh` against the root kiwi leaves in
  `out-build/build/image-root` after `system build`, and fail before
  `result bundle`.

- [ ] **Step 1: Copy** the pinned `config.sh` and `grub-x86.cfg.iso-template`
  from both kiwi pins into the fixtures.
- [ ] **Step 2: Write failing** `tests/test_build_live_patch.sh`:
  - Patching each `config.sh` puts the hook text on the lines immediately
    before the final `exit 0`, outside any `if` block. Check this with
    `bash -n` on the whole patched file. Then run **only the tail**, from the
    hook marker to EOF, with `kiwi_profiles=KDE-Desktop-Live` and a stub
    `schema-migrate` on PATH: the stub must be called, and with a stub that
    exits 1 the tail must exit 1. Never execute the whole `config.sh`, which
    runs `rm -rf` on the host.
  - Patching twice fails (duplicate hook).
  - A copy with the anchor removed fails.
  - The patched grub template has exactly 1 `init=/usr/bin/schema-init` in the
    first entry, a `Start Fedora KDE (stock systemd)` entry without `init=`,
    and `set default="0"`.
  - `check-image.sh` passes on a synthetic good root and fails, naming the
    miss, when the stage file says `R1_PENDING`.
- [ ] **Step 3: Run.** Expected: FAIL.
- [ ] **Step 4: Implement**, sourcing the patch functions from a file
  `build-live.sh` and the test can both use. Keep them in
  `distros/fedora-live/patch-desc.sh`.
- [ ] **Step 5: Run** the test and `bash -n` on every touched script.
  Expected: PASS.
- [ ] **Step 6: Commit** `live ISO: boot schema-init by default, stock entry as fallback (#680)`.

### Task 7: Build both ISOs and run the live-boot gate

**Files:** none changed unless a check fails. A failure goes back to the
owning task as a fix with a test.

- [ ] **Step 1: Build:** `distros/fedora-live/build-live.sh ~/live-680-44 44`
  and `distros/fedora-live/build-live.sh ~/live-680-45 45` (fresh dirs).
  Expected: each ends with `ls -lh` of an ISO, and `check-image.sh` passed.
- [ ] **Step 2: Read the boot catalog:** `xorriso -indev ISO -report_el_torito plain`.
  Record whether there is a BIOS boot image. If there is and it doesn't use
  the patched grub config, add BIOS menu patching to Task 6 with a test.
  Otherwise BIOS needs no change.
- [ ] **Step 3: UEFI boot** each ISO diskless in QEMU+OVMF (4 GB RAM,
  `-vga virtio`, serial log), using `scripts/vmtest-gui.sh` patterns. Check
  that:
  - the default entry reaches Plasma as liveuser;
  - `readlink /proc/1/exe` is `/usr/bin/schema-init`;
  - `schema-ctl verify` shows 0 failures;
  - `ip route` has a default route;
  - `pactl info` answers;
  - Dolphin opens;
  - no wizard window appears;
  - `/etc/schema-init/schema-udev.live` exists and `pgrep -x schema-udev`
    succeeds;
  - the bus is schema-dbus (`schema-flip-apply dbus-is-authoritative` rc 0).

  Take screenshots at 60 s and 240 s.
- [ ] **Step 4: Stock entry** boots to the same desktop with
  `/proc/1/exe` → systemd.
- [ ] **Step 5: BIOS boot** (SeaBIOS) of each ISO, if Step 2 found a BIOS
  image. Same checks as Step 3.

### Task 8: Install gate (installer under schema-init, installed system)

**Files:** possibly `distros/fedora-live/target-finalize.sh` (only if Step 3
fails; see below), README, release notes.

- [ ] **Step 1: Install from the schema-init session** with liveinst to a
  blank 30 GB virtio disk, UEFI, with network. Record whether Anaconda starts,
  enumerates storage, and completes. Repeat with `-nic none`. Do it for F44
  and F45.
- [ ] **Step 2: If Anaconda can't complete under schema-init:**
  - Capture the trace: Anaconda logs from `/tmp/anaconda.log`,
    `/tmp/dbus.log`, and the `schema-systemctl` shim log.
  - File a GitHub issue "live ISO: installer fails under schema-init PID 1"
    with the trace.
  - Add the exact installer note (Global Constraints) to three places: the
    liveinst `.desktop` `Comment=` via a patch in `build-live.sh`, the README
    Try-it section, and the release notes.
  - Repeat Step 1 from the stock entry.
- [ ] **Step 3: Inspect the installed disk offline** (mount it from the
  host). Check that:
  - `boot/loader/entries/` holds a stock entry and a
    `schema-<ver>.conf` for the same kernel;
  - `grub2-editenv <mnt>/boot/grub2/grubenv list` shows `saved_entry`
    = the schema entry id;
  - the schema entry has exactly one `init=`, and no entry contains
    `rd.live` or `root=live:`;
  - `etc/schema-init/services/` is populated, the stage is `R3_DONE`, and
    there is no `liveuser` in `etc/passwd`.

  If the entries or the default are wrong, write
  `distros/fedora-live/target-finalize.sh`. It runs kernel-install `add` for
  each installed kernel with the hook env from `seed_boot_entries`, then sets
  `saved_entry` to the newest schema entry, and is idempotent. Hook it at the
  point the F44/F45 trace shows Anaconda has written its entries. Add a test
  with a fake entries dir, then redo Steps 1–3.
- [ ] **Step 4: Cold boot** the installed disk, unattended. Check that:
  - it reaches Plasma as the installer-created user;
  - `/proc/1/exe` is schema-init and `id` shows the desktop groups;
  - `schema-ctl verify` shows 0 failures;
  - no wizard appears.

  Then pick the stock entry and confirm systemd, stock udev and the stock
  buses.
- [ ] **Step 5: Kernel update:** `dnf upgrade kernel*` (or install an older
  `kernel-core` from Koji if none is newer). Reboot. The default is still a
  schema entry.
- [ ] **Step 6: Uninstall:** run `schema-migrate --uninstall` and reboot. It
  boots stock systemd.
- [ ] **Step 7: Commit** any finaliser, note, and doc changes:
  `live ISO: installed system verified schema-first (#680)`.

### Task 9: Docs, PR, real hardware

**Files:**
- Modify: `README.md` (Try-it section: the ISO boots schema-init, and the
  stock entry is the fallback)
- Modify: `distros/fedora-live/build-live.sh` header comment (it says the live
  session runs stock systemd, which is no longer true)

- [ ] **Step 1: Update** the README and the build-live header.
- [ ] **Step 2: Run** `make test` and `/code-review`. Fix findings.
- [ ] **Step 3: Open a draft PR**, "Live ISO boots schema-init (#680 phase 2)",
  with the Task 7/8 evidence. Get Troy's non-author review over Heads Up. Mark
  it ready and merge once CI is green and the review is clean.
- [ ] **Step 4: Jonathan boots the F45 ISO from a USB stick** on his own
  hardware. That run gates the archive.org upload and the release-notes link.
