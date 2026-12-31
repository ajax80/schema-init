# Fedora release upgrades

`schema-upgrade release N --dry-run` checks whether this box can go to Fedora N
and changes nothing (dnf refreshes its metadata cache). Run it as root. It ends
with exit 0 if nothing stands in the way, 1 otherwise.

| Check | Stops the upgrade when |
|---|---|
| System | not on Fedora N-1, PID 1 isn't schema-init, or `schema-ctl verify` isn't clean |
| Offline updates | another one is staged or stored |
| Repository | DNF cannot load the schema-init repository for Fedora N |
| Transaction | dnf finds no solution, or it removes packages (`--yes` accepts that) |
| Space | less than 3× the download + 25 GB on `/`, under 4 GB unallocated on btrfs, or a full or unmounted `/boot` or ESP |
| akmods | `akmods.svc` has no `start_timeout_sec=`, so the module build would be killed after 90 s |
| Offline reboot | `org.freedesktop.systemd1` (`schema-systemd1.svc`) does not answer: dnf asks it for the reboot that starts the installation |
| GRUB | `grubenv` is damaged or has no `saved_entry` |
| Firmware | the machine starts in BIOS mode (even with an ESP mounted), or the ESP isn't mounted at `/boot/efi` |

The oldest kernel going, as in any kernel update, is not counted as a removal.

It also warns about anything `verify` can't resolve, repos switched off by an override (`--enablerepo ID` turns
one on for the check), repos dnf can't load for Fedora N, packages that would
go to an older version, snapshots that hold on to old files, kernel modules to
rebuild, and a new Python version. It does not test that the modules build.

On a root that isn't btrfs `schema-upgrade release N` refuses: without a
snapshot there is no way back. It also refuses in BIOS mode, because its
recovery commands find GRUB through the ESP. The steps by hand (not yet tested
in BIOS mode):

1. `dnf upgrade --refresh`, then reboot once on the old release.
2. `schema-upgrade release N --dry-run`
3. `dnf system-upgrade download --releasever=N`, with the same `--enablerepo`
   and `--allowerasing` if the check needed them.
4. On btrfs only: `schema-snapshot create pre-fN`, then `schema-snapshot arm 3`.
   Not the default 2: the boot that installs the packages uses one up without
   reaching the desktop, and the first boot of Fedora N would fall back to the
   snapshot.
5. `dnf5 offline reboot`

`schema-upgrade grub-check` finds out whether GRUB really uses
`/boot/grub2/grubenv`. The fallback depends on it, and in BIOS mode no file
says so. It sets up a one-shot boot of the same system; restart, then run it
again for the answer. It passes only if GRUB both read the file and wrote to
it, and it removes its temporary entry either way. `--cancel` drops it. It
does not unlock BIOS upgrades yet.

## Upgrading

The commands below run as root. They can change what boots and delete
snapshots. Keep an independent backup and a rescue boot available.

Run `schema-upgrade release N` with the same repository and removal options as
the dry run. It checks the system, offers to install the boot confirmation
service if needed, updates the current release and may ask for a restart. Repeat
the same command after that restart or an interruption in preparation. It
downloads the transaction, checks module builds, pins a snapshot of the root and
home, then asks before arming the fallback and rebooting. A successful module
build checks compilation and vermagic only. Loading, signing and signed modules
under Secure Boot are outside this test.

Before installation, `schema-upgrade release --cancel` removes the matching
staged transaction and snapshot. Use it if the installer refused a changed
transaction or a restart spent a boot without installing. A replacement
transaction stays on disk. If the offline state file is empty, check
`dnf5 offline status` and restore the state before retrying.

## After a restart

Run `schema-upgrade status` to check the evidence again. It also lists services
that failed on this boot and what `schema-ctl verify` finds. Neither affects the
confirmation, so look even if the desktop came up. The command cannot confirm
the upgrade. Automatic confirmation requires the expected transaction, release,
kernel and a working desktop. Check tty1 or the desktop notice if confirmation
fails. If the desktop times out, the notice is repeated on a fresh text console,
once per boot. It is not switched to while a session that died, with no display
server left, holds the screen in graphics mode: that screen can't be switched away from. The notice is
removed if the desktop comes up later and the boot is confirmed.
After a successful install the updater selects the recorded kernel, even if an
older release has a higher kernel version. It clears a matching kernel hold
only after verifying the saved boot entry.
If power cuts before the install used up the fallback counter, it is set back so
the upgraded system still gets one boot before the snapshot.

An upgrade that confirmed itself, or that you accepted with `--keep`, can still
be rolled back until `--finish` deletes the snapshot. `--rollback` arms the
fallback again; `--keep` undoes that before the restart. The snapshot is as old
as the upgrade: its packages, settings and /home are from that day.

On the fallback snapshot, /home shows the earlier files. Newer files
remain on the original home subvolume. Save changes from both before deleting
either copy.

| Where you are | Command | Effect |
|---|---|---|
| Original root | `schema-upgrade release --keep` | Accept an unconfirmed system, or cancel a chosen rollback. Keep the snapshot pinned. |
| Original root | `schema-upgrade release --rollback` | Use the snapshot on every restart until you decide. |
| Snapshot | `schema-upgrade release --retry` | Return to the upgraded system for one boot with the fallback armed. A system that was confirmed or kept stays once its desktop is up. |
| Snapshot | `schema-upgrade release --rollback --for-good` | Save the snapshot as the default and keep its root, home and boot files pinned. |
| Confirmed or kept original root | `schema-upgrade release --finish` | Delete this run's snapshot and its home. |

Restart manually after choosing the next boot. Repeat an interrupted decision
on the same root. A pending one-shot boot blocks recovery. If GRUB's active
environment is unclear, leave both systems intact. Check `btrfs subvolume list -u /`,
the ESP's Fedora grub.cfg and its prefix. Inspect that prefix's grubenv with
`grub2-editenv PATH list`. With /boot inside the root, GRUB may still use the
original root's copy while the snapshot is running. Keep that root until GRUB
and its boot entries have been moved and tested independently.

With a separate `/boot`, `--rollback --for-good` also points
`/etc/kernel/cmdline` and the boot entries of the kernels the snapshot has at the
snapshot, so later kernel updates stay on it, and drops the schema-init entries of
kernels only the old root has. It ends with the commands that remove those kernels
and the old root. Run them after a restart; the same command shows them again.
Subvolumes inside the old root, such as `/var/lib/machines`, are not part of the
snapshot: it has empty directories there. The commands delete them, so save their
contents first. If one of them is `/home` or is mounted by an fstab, no delete
command is given. A separate old `/home` is left alone.
