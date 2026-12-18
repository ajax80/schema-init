# Live ISO that already runs schema-init (#680 phase 2)

## Intent

Strangers should be able to try schema-init with no install and no wizard. They
burn the ISO to a stick, boot it, and land on a KDE desktop where schema-init is
PID 1, with both flips (schema-udev and schema-dbus) already done. If they click
Install, the installed system boots schema-init too, from its first boot.

This replaces the phase 2 idea from issue #680, a "Try with schema-init" line in
the boot menu. A non-default menu entry hides schema-init from most of the
people we want to reach.

## Goals

- The default boot entry of the live ISO boots schema-init as PID 1. The service
  rail is generated at build time. schema-udev owns /dev and schema-dbus runs
  both buses, so it is the same end state as a box the wizard finished (R3_DONE).
- The live session works the way Fedora's does: `liveuser` exists, the desktop
  logs in by itself, networking and audio work, and the Install launcher is
  there.
- An install from that session boots schema-init on its first boot and stays on
  schema-init through kernel updates. It takes updates from COPR.
- A "Fedora (stock systemd)" entry in the boot menu boots the same image under
  systemd, as a fallback for hardware that trips on something.
- One ISO per Fedora release (44 and 45), hosted where it is now (archive.org,
  with SourceForge as a mirror).

## Non-goals

- The netinst/kickstart ISO (`distros/fedora-installer/build-iso.sh`) does not
  change.
- No new ISO flavors. A second "stock" download is out.
- No change to what the COPR wizard does on an existing Fedora box.
- No SELinux policy work. The current posture stays, and the builder records
  what it is.

## Anti-goals: failures even if it technically boots

- The stranger hits a black screen, a hang, or a login prompt instead of a
  desktop on hardware where stock Fedora live works. The stock entry has to be
  easy to find, and the schema-init entry must not be fragile in ways stock
  isn't.
- The wizard pops up, in the live session or on the installed system. Its job is
  already done.
- The installed system quietly boots systemd. That's what this design exists to
  prevent.
- The ISO's rail comes from a separate, hand-maintained path that drifts from
  what COPR users get.
- A live boot writes to or migrates anything on the stranger's disks.

## Constraints and facts

- `distros/fedora-live/build-live.sh` builds RPMs from HEAD in a
  `fedora:$REL` container. It then runs `kiwi-ng` against Fedora's own
  `fedora-kiwi-descriptions` (pinned per release: F44 `dfc49a5`, F45
  `daf3593`), profile `KDE-Desktop-Live`. It adds `schema-init-wizard` and
  `schema-init-session` and deletes `kaccounts-fedora`.
- Fedora's `config.sh` (in the descriptions) runs in the image chroot at the end
  of kiwi's prepare step. It writes `/etc/sysconfig/livesys` for the live
  session. Anything we add has to run after the packages are installed, in that
  chroot, with no systemd running.
- The live boot menu comes from `grub-x86.cfg.iso-template` in the descriptions.
  It has the entries "Start", "Test this media & start", and a Troubleshooting
  submenu with basic graphics. `set default="1"` (the media-check entry).
  Kernel args come from `${boot_options}` (`root=live:CDLABEL=... rd.live.image
  ...`).
- `schema-migrate.py` already supports an offline target: `MIGRATE_ROOT`
  prefixes every path, and `do_deploy` skips `armed_boot` when the target
  isn't `/`. Parts of the deploy read the running system and would be wrong or
  empty in a chroot:
  - `running_services()` (`systemctl list-units --state=running`)
  - `build_profile()` (running kernel: `os.uname().release`, the kernel being
    in `/boot/loader/entries`)
  - `take_snapshot()` (btrfs)
  - `reboot_pending()` (grubby, `/proc/stat`)
  - the flip helper `schema-flip-apply arm`, which backs up the running udev
    and records boot-count state for the seatbelt
- Stages: `INSTALLED → R1_PENDING → R1_HEAL → (R2_PENDING →) DONE → R3_PENDING →
  R3_DONE`. R3_DONE is final, and the wizard stays silent there.
- Boot entries on an installed system come from the kernel-install hook
  `/usr/lib/kernel/install.d/99-schema-init.install`. It clones every stock BLS
  entry into a `schema-<ver>.conf` entry with `init=/usr/bin/schema-init`, and
  makes it the default, but only when `/etc/schema-init/boot-default` exists.
- The wizard already refuses to run when the cmdline has `rd.live.image`.
- Build gotchas (from the phase 1 work): build in a real clone, not a worktree.
  The ISO name carries the HEAD short sha, so commit before building.
  `build-live.sh` wipes `WORK/out`, so use a fresh workdir per build.

## Approaches considered

**A. Run our migrator against the image root during the kiwi build (chosen).**
Add an image-build mode to `schema-migrate` that runs the full deploy plus both
flips against an offline root, using installed facts instead of running ones.
Call it from the image chroot at the end of the kiwi build. The ISO's rail
comes from the same code COPR users run, so a fix in one fixes both. The cost:
the live-system readers listed above need image-mode answers.

**B. Reuse the netinst `%post` path** (`schema-flip-apply.sh` plus copying
`rail/` wholesale). This needs no migrator change. But it's the older path, it
leaves udev disarmed by design, and it has drifted from the wizard. Rejected:
strangers would get the less-proven route.

**C. Flip on the stranger's machine during the live boot.** Every boot pays
for it, and failures land on exactly the person we're trying to win over.
Rejected.

Jonathan picked A, and picked "installed system is schema-init from first boot"
over "stock systemd, wizard at first login".

## Design

### 1. `schema-migrate --image` (new mode)

Run inside the image chroot (`ROOT=/`, but not a running system). The flag puts
the migrator in "this is an image, not a live box" mode:

- **Kernel:** the single kernel installed in the image (from
  `/lib/modules/*` with a `vmlinuz`, or `rpm -q kernel-core`), not
  `os.uname()`. If there is anything other than exactly one, refuse.
- **Services:** take the enabled units from the installed unit files (what
  `schema-import --enabled` already reads), not `systemctl list-units
  --state=running`. The profile records these as "enabled in image".
- **Skip** the snapshot, `reboot_pending`, `armed_boot`, the grub menu
  visibility tweak, and boot-entry seeding. The image has no BLS entries, and
  the live ISO boots from kiwi's grub config. The installed system gets its
  entries later from the kernel-install hook (section 4).
- **Still do** everything that lays down the rail: the prevent set, host
  units, module-load, udev units, NM config, user groups, unit helpers,
  session support, the enabled-unit import, the recovery card, and
  `/etc/schema-init/boot-default` plus the kernel-install hook.
- **Flips:** udev and dbus go straight to their final, armed-and-confirmed
  state, with no seatbelt pending. The seatbelt healthcheck stays installed
  and dormant, as on a finished box. The image's own shipped binaries are the
  rollback baseline. That is what `arm` does today, minus the running-system
  backup and the boot counter.
- **Stage:** write `R3_DONE` directly, with `extra={"image": true}`. That is a
  new legal path for image mode only: `INSTALLED → R3_DONE`. The wizard
  autostart stays off.
- Writes no manifest for uninstall beyond what deploy writes today. Uninstall
  from a box installed off this ISO is the same as from a wizard box. The
  builder confirms that `--uninstall` works on a box with `image: true` (it may
  need the missing snapshot handled).

The unit tests run `--image` against a temp tree (`MIGRATE_ROOT`), as the
existing tests do.

### 2. `build-live.sh`

- After it checks out the descriptions, it appends one guarded call to the
  descriptions' `config.sh` (Live profiles only): `schema-migrate --image`,
  logging to `/var/log/schema-init/image-build.log` in the image. Any failure
  fails the build. A copied hook script is equally fine, as long as it runs
  after package install and before kiwi packs the image.
- `schema-init` (the PID 1 package) has to be in the image, not just
  wizard+session. Check that the current package set pulls it in; add
  `--add-package` for whatever the deploy needs (e.g. `dbus-daemon` on F45,
  as `schema.ks` already notes).
- It patches the descriptions' `grub-x86.cfg.iso-template` (see section 3) and
  the BIOS/isolinux config, if kiwi uses a separate one for BIOS boot.

### 3. Live boot menu

- **"Start Fedora KDE with schema-init"**, the default: `${boot_options}
  init=/usr/bin/schema-init`.
- "Test this media & start" (schema-init) is kept with `rd.live.check`.
- **"Start Fedora KDE (stock systemd)"**: `${boot_options}` unchanged. It's a
  top-level entry, not buried in Troubleshooting, so a stranger whose boot
  fails can find it.
- Troubleshooting → basic graphics is kept, under schema-init.
- `set default` points at the schema-init Start entry. Fedora's default is the
  media check, so this is our call: a stranger's first boot should not sit
  through a media check before seeing anything.

### 4. Live session under schema-init

The import from section 1 has to carry Fedora's live plumbing. The builder
verifies each item in a VM and fixes it in the importer or the prevent set,
not with a live-only hand-written rail:

- `livesys.service` / `livesys-late.service` (create `liveuser`, autologin,
  session tweaks). These must keep their condition on `rd.live.image`, so the
  installed system doesn't run them.
- The display manager autologin into Plasma via schema-logind.
- The dmsquash-live overlay root, already mounted by the initrd before PID 1.
  Check that the rail's `mount-fstab` doesn't fight it.
- Anaconda (`liveinst`) launches and completes an install while PID 1 is
  schema-init. It brings its own D-Bus and may call `systemctl`. The
  `schema-systemctl` shim has to cover it, or this becomes a known
  limitation, decided with Jonathan before release.

### 5. The installed system

Anaconda copies the image root, so the rail, R3_DONE, `boot-default` and the
kernel-install hook come along. When Anaconda installs the kernel and runs
kernel-install, the hook writes a `schema-<ver>.conf` entry and makes it the
default. On first boot it boots schema-init, with the stock entry still in the
menu. The builder checks two things:

- Anaconda's live payload cleanup (removing liveuser and live-only config) does
  not remove our files.
- The hook does run during Anaconda's bootloader step. If it doesn't, the
  builder adds a small Anaconda post-install step to the image, not a wizard
  step.

### 6. Verification (the gate before upload)

In a UEFI VM and a BIOS VM, for both F44 and F45:

1. The default entry boots to the Plasma desktop as liveuser.
   `/proc/1/exe` is schema-init. `schema-ctl verify` reports no failures.
   Network, audio and Dolphin all work. No wizard appears.
2. The stock entry boots to the same desktop under systemd.
3. Install from the schema-init session to a blank disk. Then reboot: it boots
   schema-init with no wizard. The stock entry is in the menu. A `dnf upgrade`
   that brings a kernel keeps the default on a schema-init entry.

Then one real-hardware boot from a USB stick, on Jonathan's hardware, before
the release notes link it.

## Left to the builder

- The exact image-mode plumbing in `schema-migrate.py` (one flag threaded
  through, or an `Image` profile source). Keep the running-box path unchanged
  and fully covered by its existing tests.
- Whether the config.sh hook is appended inline or copied as a script.
- The BIOS boot menu mechanics under kiwi (isolinux template vs grub for both).
- Fixes for whatever live plumbing doesn't import cleanly, in the importer or
  prevent set.
- Updating the README "Try it" text and the release-notes template to say the
  ISO boots schema-init and the stock entry is the fallback.
