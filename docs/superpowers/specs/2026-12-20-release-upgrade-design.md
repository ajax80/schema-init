# `schema-upgrade release N`: the whole upgrade (#701)

## Intent

On 2026-12-16 a Fedora 44 to 45 upgrade ran out of disk space halfway. It left a
half-installed root and an empty grubenv, and the way back was a live USB. One
command should take a schema-init box from Fedora N-1 to N, refuse when the box
isn't ready, and leave a way back that works without a USB stick.

The read-only preflight is merged (#716). This covers everything after it.
Designed by Claire and Troy; Jonathan chose the resumable command (approach A).

## Goals

- `schema-upgrade release N` runs the upgrade. It saves its place, asks before
  each reboot, and continues when run again.
- The user sees removals and downgrades before agreeing to them, and is asked
  again if they change.
- A boot counts as good only when the desktop is up and the upgrade is recorded
  as complete.
- Any other outcome is explained on screen, with two commands that settle it.

## Non-goals

- Distros other than Fedora, skipping a release, or a GUI.
- Root filesystems other than btrfs. Without a snapshot there is no way back, so
  the command refuses and the steps by hand stay in `docs/release-upgrade.md`.
- Automatic balance, automatic `verify --accept`, or backups to other disks. The
  command names the step; the user runs it.
- Refreshing old service imports in general. The preflight already fails on
  akmods and warns about the rest.
- Rebuilding Python environments.

## Anti-goals: failures even if it technically works

- A half-finished upgrade is marked good because Plasma happened to start.
- The box goes back to an older `/home` without the user having been warned.
- After a rollback, the next reboot returns to the broken root.
- The command deletes a snapshot, or cleans up an offline update, that isn't its own.
- It says a kernel module works when it only compiled.

## Facts this rests on

Checked on 2026-12-20 on blakbox (F45, `/boot` inside the root subvolume), unless
noted.

- GRUB's variables live in two places when grubenv has `env_block=`:

  | Where | Variables | Shared with a snapshot |
  |---|---|---|
  | raw disk block (`512+1`) | `boot_counter`, `boot_success`, `boot_indeterminate`, `next_entry` | yes, always |
  | grubenv file | `saved_entry`, `schema_fallback_id`, `blsdir`, `env_block` | only with a separate `/boot` |

- The ESP's grub.cfg names the original root's `/boot/grub2` by path. With `/boot`
  inside the root, booting a snapshot doesn't change which grubenv file GRUB
  reads, but the snapshot's `/boot/grub2/grubenv` is a different file.
- So what happens after a fallback depends on the layout. Seen under real GRUB
  (`tests/qemu-ci/grub-layouts.sh`):

  | Layout | The snapshot runs `schema-bootok` as today | It writes nothing |
  |---|---|---|
  | separate `/boot` | next reboot: the broken root | stays on the snapshot |
  | `/boot` in root, with `env_block` | next reboot: the broken root | stays on the snapshot |
  | `/boot` in root, no `env_block` | no fallback at all | no fallback at all |

- In the last layout GRUB can't save to the file ("sparse file not allowed"), so the
  counter never moves and the guard never fires. The current `grub2-editenv` adds the
  block at its first write, so arming converts such a box. An older one doesn't:
  `arm --id` then disarms and refuses.
- With the counter used up, `09_schema_fallback` picks the snapshot even when
  `next_entry` names another entry.
- The package ships `schema-bootok` but not its service, so a box set up from COPR
  can't arm a guard (Eli, 2026-12-20). There `schema-verify-baseline.svc` writes the
  baseline instead.
- `schema-bootok` looks only for a login user's session holding the GPU.
- `schema-system-update` removes `/system-update` and reboots after a failed
  transaction too. The exit code only reaches the log.
- `schema-snapshot create` prunes to the newest 3. `arm` takes the newest
  snapshot, and the armed fallback is the only one safe from pruning.
- `arm 3` leaves one boot for the installer and one for the first boot of Fedora
  N. If that one isn't marked good, the following boot is the snapshot.

## Approaches

| | Trade-off |
|---|---|
| **A. One resumable command (chosen)** | the user comes back to it once or twice; every reboot and every removal is agreed to |
| B. Hands-off through all reboots | least effort, but problems happen with nobody watching |
| C. Separate `prepare`, `stage`, `status` commands | simplest to build, but the user has to keep the order right |

## Commands

```
schema-upgrade release N [--dry-run] [--yes] [--enablerepo ID]
schema-upgrade status
schema-upgrade release --keep       accept this system although the upgrade is unconfirmed
schema-upgrade release --rollback   boot the snapshot from now on, until you decide
             --rollback --for-good  make the snapshot the system
schema-upgrade release --retry      from the snapshot: boot the upgraded system once more
schema-upgrade release --finish     delete this upgrade's snapshot
schema-upgrade release --cancel     before the install only: drop what this run staged
```

`--yes` accepts removals, as it does now. It never accepts a reboot or a rollback.

## The run

A run has an ID and a state file, `/var/lib/schema-upgrade/run`, written to a
temporary file, fsynced and renamed. It holds `key=value` lines, not JSON: the
installer step reads it in plain sh, while the upgrade is replacing Python. It records the phase, the target release, the
flags, the boot ID, the original root's subvolume UUID, the transaction manifest
and its hash, the target kernel, and the snapshot's name and both UUIDs. Every
action is recorded as intended before it happens. On resume the command compares
that with the box and does only what is missing. A lock allows one run at a time.

It resumes only when the mounted root's subvolume UUID is the recorded original
and the target and flags match. On any other root it prints the recovery text and
stops.

1. **Check.** The preflight as it is today, with two changes: a staged offline
   update that belongs to this run is not a failure, and schema-init's own
   repository not loading for Fedora N is a FAIL instead of a warning. If the box has
   no guard service, the command offers to install it, and stops if that's declined.
2. **Update N-1.** `dnf upgrade --refresh`, shown and confirmed. If the kernel or
   schema-init changed, ask for a reboot, and require a new boot ID on resume.
   Then repeat step 1 even if no reboot was needed.
3. **Download.** `dnf system-upgrade download` with the flags of the check. The
   stored transaction becomes the manifest. If its removals or downgrades differ
   from what was agreed, ask again.
4. **Test the kernel modules** (below).
5. **Snapshot.** Recheck the space: 2x the download + 25 GB, as the packages are
   already on disk. Create the snapshot without pruning, pin it, and delete the
   downloaded packages and stored transaction from the snapshot's copy, so it can
   neither run them nor hold on to their space.
6. **Arm and install.** Refuse if another guard is armed. Verify that the snapshot's
   boot entry selects the snapshot's root. Copy grubenv to the ESP. Show the warning
   about `/home`, ask, `arm` that snapshot by name with 3, then `dnf5 offline reboot`.

The warning, before the last question:

```
The next boot installs Fedora 46. Don't power off.
If the upgrade can't be confirmed, a later restart, even one nobody asked for,
boots the snapshot from 21:14. It has your files as they were at 21:14.
Anything saved after that is still on the disk, but not in that system.
```

## Recording the result

`schema-system-update` gets a small hook for a pending run:

- Just before `_execute` it compares the stored transaction with the manifest. If
  they differ it doesn't install, records `refused`, removes the link and reboots.
- It records `started` with the run ID and manifest hash, fsynced, before `_execute`.
- It records `ok` or `failed` with the exit code before it removes the link.
- If it finds `started` already recorded for this run, the install was cut off (a
  power cut, say). It never runs the transaction again: it records `interrupted`,
  removes the link and boots on, with the guard still armed.

Updates that aren't part of a run go through as they do today. So does any other
transaction once the run has its result, a repair for instance.

## When a boot counts as good

`schema-bootok` keeps its desktop check. With a run pending, it also asks:

| Root | Recorded result | What bootok does |
|---|---|---|
| any | no run pending | as today |
| original | `refused`, or the phase shows the install boot was never reached | as today: nothing was installed |
| original | `ok`, os-release is N, target kernel running | mark good |
| original | `started`, `interrupted`, `failed`, or `ok` with the wrong release or kernel | leave guard and baseline, report |
| original | missing, unreadable, or another run's ID or hash, once the install could have started | leave guard and baseline, report |
| neither the original nor the snapshot | any | leave guard and baseline, report |
| snapshot | any | write nothing: no guard change, no new baseline |

A snapshot knows what it is because the run was recorded before the snapshot was
taken and its own root UUID isn't the original's. "Never reached" needs proof: the
phase is before arming, or it is armed, no result was recorded, and dnf's own state
still says `download-complete` or `ready`. The installer step records `started`
before it runs dnf, and doesn't run it if it can't.

Failed kernel modules, services that hit a start limit, and `verify` findings are
reported but don't hold the boot back. They must not roll back a complete upgrade.

`status` checks again and prints what it finds. It can't turn an unconfirmed
install into a confirmed one.

## Settling an unconfirmed upgrade

A notice stays on tty1 and on the desktop until it's settled. It says what's known,
which system the next restart boots if that can be determined, and the two commands.

- **`--keep`** runs only on the original root. It clears this run's guard and keeps
  the snapshot pinned. The record still says unconfirmed.
- **`--rollback`** leaves the guard armed and uses up its counter, so every restart
  boots the snapshot until the user decides. A one-boot visit isn't offered:
  `09_schema_fallback` overrides `next_entry` once the counter is used up, so it
  couldn't be promised.
- **`--retry`**, from the snapshot, gives the upgraded system one more boot. The
  guard stays armed behind it.
- **`--rollback --for-good`** finds the grubenv GRUB reads, writes the snapshot as the
  default there, reads it back, and only then clears the guard. It then records the
  run as rolled back in the snapshot's own state, which ends the pending run:
  `schema-bootok` works as today from the next boot. The snapshot's root, home and
  boot files stay protected from prune and delete. The upgraded root stays on disk,
  and the command prints how to delete it.
- All of these refuse a `next_entry` that somebody else set. If they can't tell which
  grubenv GRUB reads, they change nothing and print the steps by hand.

The snapshot's own run file is older than the snapshot's UUIDs and the result. From
the snapshot, the command mounts the top of the btrfs volume, finds the original root
by its recorded UUID, and reads the run file there. The run ID, target and original
UUID must match the snapshot's copy, and the snapshot's UUID must match the mounted
root. If any of that fails, it changes nothing and prints the steps by hand.

`--finish` runs only after a confirmed or kept upgrade, on the original root. It
checks both UUIDs against the record, clears the guard if it names that snapshot,
reads it back, and only then deletes the pair.

## Testing the kernel modules

For each installed `akmod-*`, a disposable `dnf --installroot` tree gets the exact
staged packages plus Fedora N's build tools. The module is built there as an
unprivileged user for the target kernel, and the result's vermagic is checked. The
host's signing keys aren't copied in and nothing is written to the host's modules.

A failed build stops the run before the snapshot. A pass is reported as "compiles
for <kernel>; loading and signing not tested". The tree is deleted either way.

The tree's packages come from the same signed repositories as the upgrade. A chroot
isn't a sandbox for hostile input, and this doesn't claim to be one.

## Changes to `schema-snapshot`

- `create --no-prune --pin --json` prints the name and both subvolume UUIDs.
- `arm --id NAME [N]` arms that snapshot. It refuses if another guard is armed, or if
  GRUB couldn't save the counter.
- Pinned snapshots survive `prune`, and `delete` refuses them until unpinned.
- Pins live at the top of the btrfs volume, so every root sees the same list.
- `delete --uuid ROOT HOME` deletes only when both match. Cut off halfway, the same
  command finishes it.
- `prune` and `delete` never touch the running root or home.
- One lock covers every command that changes something.

Without the new flags nothing else changes, except that a label can no longer hold
characters outside `[A-Za-z0-9._-]` or end in `-home`.

## Build order

The upgrading path refuses to run until PR 5; tests enable it with an environment
variable. `--dry-run` keeps working throughout.

1. **Snapshot identity and boot facts.** The `schema-snapshot` changes, and QEMU runs
   with real GRUB for all three layouts: fallback, then two more reboots, with boots
   left on the counter and with none, and with `next_entry` set.
2. **State and verdict.** The run file, the `schema-system-update` hook, and
   `schema-bootok` reading it. They ship together.
3. **Kernel module test build.**
4. **Check to install:** steps 1 to 6, resume and `--cancel`.
5. **Recovery:** `status`, the notices, `--keep`, `--rollback`, `--finish`, docs. This
   PR turns the command on, after the VM runs below pass.

PR 1's runs matched what the recovery section assumes, so it stands.

## Tests

- **Per PR:** the fake-root tests the preflight already uses, with a kill at every
  point between recording an intent and finishing it, including between the grubenv
  writes and between arming and the reboot.
- **VM, F44 to F45, before the command is turned on:** a successful upgrade; a disk
  too small; an akmod that doesn't build; power cut during the install; a first boot
  with no desktop; fallback followed by two reboots with no choice made; `--rollback`,
  `--retry` and `--rollback --for-good`, the last also interrupted halfway. Separate `/boot` and `/boot` inside the root.
- **Loading a module** is tested in a VM on its own. Signed modules under Secure Boot
  are not covered, and the docs say so.

## Calls made here, open to change

- btrfs only.
- A transaction that dnf reports as failed counts as unconfirmed even if nothing was
  changed, since telling the two apart reliably is harder than running `--keep`.
- The snapshot is taken after the download, for the newest possible `/home`.
- Notices use the session's normal desktop notification plus tty1, with no new daemon.
- The target kernel is the `kernel-core` in the manifest, or the running one if the
  upgrade brings no kernel.
