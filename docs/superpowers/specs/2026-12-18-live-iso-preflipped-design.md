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
- No SELinux policy work. `schema-image-finish` undoes the SELinux-off that Anaconda
  copies from the live session. Otherwise the current posture stays, and the builder records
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
  chroot, with no systemd running. **It ends in `exit 0`**, so a line appended
  to the file never runs (Troy, confirmed at `daf3593`).
- `components/liveinstall.xml` declares `firmware="uefi"`, `bootloader
  name="grub2"` with the x86 template. Whether the finished ISO also boots
  legacy BIOS, and from which config, is to be read off the built ISO's El
  Torito catalog, not assumed.
- `schema-import.py` already maps `ConditionKernelCommandLine` to
  `kernel_cmdline` (~L1187), and `service.c` honours it (~L1340).
  `ExecCondition=` is warned about and dropped (~L1707).
- `--uninstall` already copes with a missing snapshot (~L598). Its real
  dependencies are the manifest's grub state (`saved_entry_was`), links and
  packages, which a chroot-built image has no honest values for.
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

Reviewed as a cold builder by Troy (Heads Up thread a6bc77fdb77d4031). His
findings are folded in above.

Jonathan picked A, and picked "installed system is schema-init from first boot"
over "stock systemd, wizard at first login".

## Design

### 1. `schema-migrate --image` (new mode)

Run inside the image chroot (`ROOT=/`, but not a running system). The flag puts
the migrator in "this is an image, not a live box" mode. `ROOT=/` means every
existing "is this an offline target" guard reads as "live host", so image mode
is an explicit context of its own, not inferred from `ROOT`:

- **Refuse on a real root.** `--image` refuses unless it sees evidence it is in
  an image build: no PID 1 that is an init (in a kiwi chroot `/proc/1` is the
  host's or absent), plus an explicit marker the build passes in (an env var
  set only by `build-live.sh`). Run by accident on a real box, it exits
  non-zero having changed nothing.
- **No host side effects.** Tests prove that image mode calls none of: grubby,
  `grub2-*`, btrfs snapshot, reboot, `systemctl` against a live manager, any
  D-Bus bus, device probing (udevadm, blkid on host devices), or host
  `/proc`/`/sys` facts (`os.uname`, boot_id, btime).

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
- **Nothing from the build host or the image's build-time state that the target
  won't share:**
  - **Mounts:** no per-entry `mount-*.svc` from the image's fstab. Anaconda
    writes the installed system's fstab after the image is built. Image mode
    lays down the ISO rail's runtime `mount-fstab.svc`
    (`/usr/libexec/schema-init/schema-mount-fstab`, which reads `/etc/fstab`
    at every boot). The existing barrier logic already keeps it.
  - **Modules:** no module list read from `/proc/modules` (that would be the
    builder's hardware). The `coldplug-modules` unit is still written, so
    `network-manager`'s dep holds, but it loads nothing. Modalias loading is
    the udev owner's job.
  - **Users:** none exist at build time: livesys creates `liveuser` at boot,
    and Anaconda creates the installed account. A boot-time oneshot,
    `desktop-groups`, adds each human account (uid 1000–64999) to the
    `DESKTOP_GROUPS` that exist. It does at every boot what
    `ensure_user_groups` does once at deploy, and `plasma-autologin` depends on
    it.
  - **Packages:** no `dnf install` from inside the chroot. `build-live.sh`
    adds what the rail needs with `--add-package`.
- **Still do** everything that lays down the rail: the prevent set, host
  units, module-load, udev units, NM config, user groups, unit helpers,
  session support, the enabled-unit import, the recovery card, and
  `/etc/schema-init/boot-default` plus the kernel-install hook.
- **Flips:** udev and dbus go straight to their final, armed-and-confirmed
  state, with no seatbelt pending. The seatbelt healthcheck stays installed
  and dormant, as on a finished box. The image's own shipped binaries are the
  rollback baseline. That is what `arm` does today, minus the running-system
  backup and the boot counter.
- **Stage:** the wizard's transition graph in `stage.py` does not change. Image
  mode has its own finaliser that writes `R3_DONE` (with
  `extra={"image": true}`) as its very last step, only after it has checked
  that both flips and their rollback artifacts are in place. Any failure
  before that leaves the stage unwritten and fails the build.
- **Uninstall:** the image writes a manifest marked as an image manifest, with
  no `saved_entry_was` and no package list. Until the installed system has a
  real stock fallback entry on disk, `--uninstall` on an image-born box refuses
  and says why. Once it has one, uninstall works from the installed system's
  real state. Tested: install from the ISO → kernel update → uninstall →
  boots stock.

The unit tests run `--image` against a temp tree (`MIGRATE_ROOT`), as the
existing tests do.

### 2. `build-live.sh`

- After it checks out the descriptions, it inserts one call to
  `schema-migrate --image` into the descriptions' `config.sh`, inside the Live
  branch and **before the final `exit 0`** (and before Fedora's last-step
  cleanup that removes `/usr/bin/rm`). The insertion is anchored on a
  specific, checked line for each kiwi pin. The build fails if the anchor is
  missing or appears twice, or if the hook exits non-zero. Logs go to
  `/var/log/schema-init/image-build.log` in the image.
- Before kiwi packs the image, `build-live.sh` checks the result **from outside
  the chroot**:
  - the rail directory is populated;
  - the stage reads `R3_DONE` with `image: true`;
  - `boot-default` and the kernel-install hook are present;
  - the flip state files say done;
  - the livesys `.svc` files carry their `kernel_cmdline` condition.

  Any miss fails the build.
- `schema-init` (the PID 1 package) has to be in the image, not just
  wizard+session. Check that the current package set pulls it in; add
  `--add-package` for whatever the deploy needs (e.g. `dbus-daemon` on F45,
  as `schema.ks` already notes).
- It patches the descriptions' `grub-x86.cfg.iso-template` (see section 3).
  BIOS handling gets touched only if the built ISO turns out to boot legacy
  BIOS from a different config. The El Torito catalog and a SeaBIOS boot
  settle that first.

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
  session tweaks). Read their real F44 and F45 unit files: conditions, which
  target or generator pulls them in, desktop-specific helpers, and ordering
  before the display manager. They must keep their `rd.live.image` condition.
  Any `ExecCondition=` they use is dropped by the importer today, so it needs
  handling. Test both ways: they run on the live boot, and they don't run on
  the installed boot.
- The display manager autologin into Plasma via schema-logind.
- The dmsquash-live overlay root, already mounted by the initrd before PID 1.
  Check that the rail's `mount-fstab` doesn't fight it.
- Anaconda (`liveinst`) launches and completes an install while PID 1 is
  schema-init. This covers its D-Bus activation, storage enumeration, its
  `systemctl` calls (through the `schema-systemctl` shim), and completion,
  including with no network. F44 and F45 are traced separately.
  **If it can't be made to work, it does not block the release (Jonathan,
  12-18).** The ISO ships with a note on the desktop's Install launcher, in the
  README and in the release notes: "to install, reboot and pick the stock
  entry". Installing from the stock entry still gives a schema-init system,
  because both entries boot the same image. The builder files an issue with
  the trace of what broke, so it can be fixed later and the note removed.

Login is schema-init's own: `plasma-autologin` logs the first human account
straight into Plasma, with no display manager, as on every wizard-migrated box.
On the live boot that account is `liveuser`, so `plasma-autologin` (and
`desktop-groups`) must run after livesys has created it. Fedora's display
manager unit (`sddm` or `plasmalogin`) must not be imported into the rail.

### 5. The installed system

The installed system is a second environment, tested on its own. Nothing
carries over from the live session except what is in the image itself. Don't
rely on liveuser's UID, writes to the live overlay, the ISO's kernel args,
machine-id, or any state of the builder's boot.

Expected path: Anaconda copies the image root, so the rail, R3_DONE,
`boot-default` and the kernel-install hook come along. When Anaconda installs
the kernel and runs kernel-install, the hook writes a `schema-<ver>.conf` entry
and makes it the default.

That path is unproven, and running the hook proves little. The hook exits 0
with no entries dir, and its set-default step returns quietly without the
marker or `grub2-editenv` and ignores write errors. So the check reads the
**final target on disk after Anaconda's cleanup and its last GRUB writes**:

- real BLS twins exist: a stock entry and a `schema-<ver>.conf` for the same
  kernel;
- the effective default is the schema entry (read from grubenv/grub.cfg, not
  from the hook's output);
- the schema entry has exactly one `init=`, and no entry carries `rd.live.*`
  or a `root=live:` arg;
- our files survived the live payload cleanup.

Then an unattended cold boot, with checks on the booted system:

- it boots schema-init;
- it logs straight into the account created in the installer (schema-init's
  normal login), which is in the desktop groups;
- no `liveuser` account exists.

Then the stock entry, checked the same way:

- it boots systemd with stock udev and both stock buses.

If the hook path fails, add one idempotent target finaliser that runs after
Anaconda has written the stock entries, with the target `/boot` mounted, and
does what the hook should have. Use it only once a trace of a real F44 and F45
install shows where it has to hook in. Don't promise a particular Anaconda hook
ahead of that.

Install from either boot entry gives the same schema-first target, since both
boot the same image (this is our call).

### 5a. First account, default entry, graphical installer

Added 2026-12-18 after the F45 VM run. Jonathan chose running Fedora's account
setup under schema-init over a first boot on systemd. Feasibility was reviewed
by Troy (thread 52e838ab0cc94e2d), then spiked by hand in a VM: Plasma Setup
created an account under schema-init and the next cold boot logged into it.

**Why.** On F45 KDE the installer creates no account. `plasma-setup` does, on
first boot: its boot utility tells the display manager to log in the
`plasma-setup` system user, and the wizard runs from that user's autostart. The
user has no password, and a shipped polkit rule lets it create administrators.
Its login is therefore a privileged operation.

**The ticket.** "No accounts found" never opens setup. A one-time ticket does,
written only by the installer's post-install script on the target. Both files are
root-owned, mode 0600. `/boot/schema-init` is 0700; `/var/lib/schema-init` keeps its
0755, because the new user's wizard launcher reads its stage file there:

- `/boot/schema-init/first-account`: a random nonce and the **state**. This is the
  only authority on what may still happen.
- `/var/lib/schema-init/first-account`: the same nonce and the root filesystem
  UUID. It ties the root to the ticket and never carries state.

`/boot` sits outside a root snapshot, so restoring root at any point cannot bring
back a spent step. **Boundary:** nothing on the disk can defeat a clone or
rollback of the whole disk, or of `/boot` itself, and we don't claim it does.
`check-image.sh` refuses an image that carries either file.

**One helper, `schema-first-account`, owns every transition** and takes a lock. It
refuses symlinks. Each state change is a new file, fsynced, renamed over the old
one, then a directory fsync, and it is durable *before* the step it allows runs.
States only move down this table:

| `/boot` state | schema-init boot | stock boot |
|---|---|---|
| `issued` | write `claimed`, run setup | write `stock-used`, run setup |
| `claimed` | interrupted, see below | refuse |
| `stock-ready` | stop with a message | write `stock-used`, run setup |
| `stock-used` | stop with a message | refuse |
| file absent | never setup | refuse |

**Verified success is checked first**, in every state and on both entries. It
deletes the `/boot` file, then the root file, and login goes on as normal.

Running setup also needs a matching nonce and UUID, no account with uid
1000-64999, no `/etc/plasma-setup-done`, no `user.conf`, and no `rd.live.image`.
Anything else is a refusal, logged with its reason. While either file exists, the
launcher's fallbacks (`user.conf`, first uid, the `user` default) are off. With
neither file, the launcher logs in without calling the helper, so no ordinary box
depends on it. A root
file alone, without success, stops with a message.

**Stock side.** Two things could let the setup user in: Fedora's
`plasma-setup.service`, and the autologin file its boot utility leaves in
`/etc/plasmalogin.conf.d` or `/etc/sddm.conf.d` (`99-plasma-setup.conf`). Each
needs its own single-use pass, and using a pass destroys it, so restarting either
service in the same boot is refused.

- `schema-first-account-gate.service` runs on every stock boot, after `/boot` is
  mounted and before both. It applies the table. When setup may run, it writes the
  new state first, then creates `setup` and `login` in `/run/schema-init/first-account/`
  (root 0700).
- `plasma-setup.service` gets a drop-in, `ExecCondition=/usr/bin/rm <setup pass>`.
  Without `-f`, a missing pass fails, and the unit is skipped.
- The display manager gets a drop-in, `ExecStartPre=schema-first-account stock-dm`.
  It consumes the `login` pass and leaves the autologin files alone. With no pass,
  it deletes them. If it can do neither, the display manager does not start. With the
  package removed, the drop-in deletes them itself and the display manager starts.

Nothing here depends on the gate succeeding: no gate means no passes. After a
finished setup, a display manager restart shows the login screen. Root can undo
any of this by hand; that is not a boundary we defend. Only image installs get
these units.

**If no ticket can be issued** (for instance `/boot` is not its own filesystem),
the post-install script removes the gate and leaves the stock entry as default.
That is plain Fedora, with Fedora's own setup, and schema-init one menu line away.

**Success** needs all of: a regular root-owned done flag; the first account with
uid 1000-64999 (the one the autologin picks) has a home, a valid shell, wheel
membership and an unlocked non-empty password. Others may follow it: a finished
stock setup is only seen on the next boot. After the setup session the launcher kills everything left
under the setup user and confirms it is gone, then records completion and reboots
once. If success is first seen on a later boot, it cleans up and logs in.
Credentials are never logged.

**Interrupted setup** on a schema-init boot. The launcher records its boot ID in
`/run`, so a service restart is not mistaken for a power cut.

- *No account and no done flag:* it sets `next_entry` to the stock entry, reads it
  back, writes `stock-ready` and reboots. If a different `next_entry` is already
  set, it stops instead.
- *SELinux relabels first.* Every schema-init boot marks the disk, so the stock boot
  relabels and reboots before the gate runs, and `next_entry` is already used up. A
  drop-in on `selinux-autorelabel.service` runs `stock-relabel`, which sets
  `next_entry` again while the state is `stock-ready`. It spends nothing.
  `/boot` counts these trips before each one and stops at three, so a mark that cannot
  be removed does not loop, and a power cut during the relabel still recovers.
- *Anything else* (a partial account, a done flag without a valid account, a
  failed write): no reboot and no login. The console explains what happened.
  Nothing personal is on the disk yet, so reinstalling is the documented way out.

**Post-install script.** `schema-image-finish`, called from a `%post` in Anaconda's
`interactive-defaults.ks`. Not `post-scripts/*.ks`: by the F44 and F45 source, those
are parsed in Anaconda's main process but never reach the module that runs scripts.
That file is deprecated upstream, so `check-image.sh` insists on our line. If the
installer itself made an account, no ticket is issued.

**Default entry.** After the ticket, it sets `saved_entry` to the twin of the entry
Anaconda has just saved: not a lexical newest, never rescue, and only if the kernel,
initramfs and a single `init=` are there. By the source, Anaconda writes grubenv
before post scripts run; confirm on the detached disk.

**Our wizard** stays quiet at `R3_DONE` with `image: true`. Its launcher decides:
the autostart file is package-owned, so deleting it would last until the next update.

**Graphical installer.** Image mode carries `webui-cockpit-ws` as a live-only,
on-demand service, and the shim gains `systemctl --user show-environment`. Values
imported into root's environment are limited to a named allowlist. The TLS proxy
is added only if a local install proves to need it. Test by clicking the desktop
icon. If it can't be made to work, the stock-entry note in section 4 applies.

**Tests.** Each refusal condition on its own; a crash between every pair of
writes; two launchers at once; a stale `user.conf`; a stock boot in every state; a
wrong UUID or nonce; `/boot` missing; a restored root snapshot; a partial
account; a second boot after success; a root snapshot taken in each state and
restored in every later one, completion included; a leftover autologin file on a
refused stock boot; a gate that fails; in one stock boot, restarting the gate,
`plasma-setup.service` and the display manager, each before and after setup ends. Then the
full path on F44 and F45: icon install, reboot, setup, reboot, desktop.

### 6. Verification (the gate before upload)

In a UEFI VM and a BIOS VM, for both F44 and F45:

0. The build's outside-the-chroot checks (section 2) pass.
1. The default entry boots to the Plasma desktop as liveuser.
   `/proc/1/exe` is schema-init. `schema-ctl verify` reports no failures.
   Network, audio and Dolphin all work. No wizard appears.
2. The stock entry boots to the same desktop under systemd.
3. Install from the schema-init session to a blank disk, once with the
   network and once without. Every installed-system check in section 5 passes.
   A `dnf upgrade` that brings a kernel keeps the default on a schema-init
   entry. Uninstall after that kernel update boots stock.

Then one real-hardware boot from a USB stick, on Jonathan's hardware, before
the release notes link it.

## Left to the builder

- The exact image-mode plumbing in `schema-migrate.py` (one flag threaded
  through, or an `Image` profile source). Keep the running-box path unchanged
  and fully covered by its existing tests.
- Whether the config.sh hook is appended inline or copied as a script.
- The BIOS boot menu mechanics, only if the built ISO shows they're needed.
- Fixes for whatever live plumbing doesn't import cleanly, in the importer or
  prevent set.
- Updating the README "Try it" text and the release-notes template to say the
  ISO boots schema-init and the stock entry is the fallback.
