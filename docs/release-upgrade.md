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
| GRUB | `grubenv` is damaged or has no `saved_entry` |

The oldest kernel going, as in any kernel update, is not counted as a removal.

It also warns about anything `verify` can't resolve, repos switched off by an override (`--enablerepo ID` turns
one on for the check), repos dnf can't load for Fedora N, packages that would
go to an older version, snapshots that hold on to old files, kernel modules to
rebuild, and a new Python version. It does not test that the modules build.

The upgrade itself is still by hand:

1. `dnf upgrade --refresh`, then reboot once on the old release.
2. `schema-upgrade release N --dry-run`
3. `dnf system-upgrade download --releasever=N`, with the same `--enablerepo`
   and `--allowerasing` if the check needed them.
4. `schema-snapshot create pre-fN`, then `schema-snapshot arm 3`. Not the
   default 2: the boot that installs the packages uses one up without reaching
   the desktop, and the first boot of Fedora N would fall back to the snapshot.
5. `dnf5 offline reboot`
