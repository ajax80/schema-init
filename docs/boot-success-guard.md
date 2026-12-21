# Boot-success guard & btrfs rollback

Turns a boot-breaking schema-init deploy into a one-reboot recovery instead of
an all-night debugging session. For btrfs roots that boot schema-init as PID 1
(with or without an initramfs).

## The problem

A deploy can leave PID 1 healthy but the desktop dead (a logind/seat/display
regression). The boot "succeeds" while the screen stays black, and there is no
known-good state to fall back to. Recovery then means live debugging on the
hardware.

## The pieces

- **`schema-snapshot`** — before a risky deploy, make a writable btrfs snapshot
  of `/` and `/home` as sibling subvols, each with a self-contained BLS boot
  entry (kernel and args derived from the current default entry, `rootflags`
  repointed at the snapshot, fstab rewritten to the frozen subvols). Booting the
  entry gives a real read-write desktop — no initramfs overlay needed.
  - `schema-snapshot create [label]` — snapshot + BLS entry, auto-prune to
    `SCHEMA_SNAP_KEEP` (default 3). The snapshot that grubenv's
    `schema_fallback_id` names is never pruned or deleted (`delete` refuses
    until `disarm`); if it is older than the newest `SCHEMA_SNAP_KEEP` it is
    kept on top of them.
    `--no-prune` skips the pruning, `--json` prints the snapshot's name and both
    subvolume UUIDs, and `--pin` keeps `prune` and `delete` off it until
    `schema-snapshot unpin <name>`.
  - `schema-snapshot list | delete <name> | prune`
  - `schema-snapshot delete --uuid <root> <home> <name>` — deletes only if both
    subvolumes have those UUIDs.
  - `schema-snapshot arm [--force] [N] | disarm` — see below. `arm` runs
    `schema-ctl verify --quiet` first and arms nothing unless it exits 0
    (`--force` skips it): an armed guard bets the next boot on coming back.
    `--id <name>` arms that snapshot instead of the newest, and refuses if a guard
    is already armed.

- **`schema-bootok`** — a root oneshot run late in the rail. Waits up to
  `SCHEMA_BOOTOK_TIMEOUT` (default 90s) for a login user's live session:
  their `kwin_wayland`, `gnome-shell` or Wayland `cinnamon` holding a
  `/dev/dri/card*` (or `/dev/nvidia*`) fd, or an X server holding one beside
  their `cinnamon`/`gnome-shell`/`kwin_x11`/`plasmashell`. A greeter's system
  uid never counts. It then sets `boot_success=1` and clears
  `boot_counter`. On timeout it leaves `boot_success=0`, so the fallback stays
  armed. Success means *desktop reached*, not *init finished*.

- **`09_schema_fallback`** — a grub.d hook that runs after stock
  `08_fallback_counting`. When the boot counter is exhausted and the last boot
  did not confirm success, it boots the snapshot BLS id in `schema_fallback_id`
  instead of stock numeric `default=1` (BLS-safe).

## How it fits together

GRUB already ships `08_fallback_counting` and `10_reset_boot_success`:
`boot_success` is reset to 0 every boot, `boot_counter` is decremented each boot
it stays 0, and when the counter is exhausted GRUB picks the fallback. This
guard just supplies the missing halves — a *real* success signal (desktop up)
and a *real* fallback target (the snapshot).

## Deploy flow

    make safe-install        # snapshot pre-deploy + install new binary/rail
    schema-snapshot arm      # verify, then point schema_fallback_id at that snapshot, set boot_counter
    reboot

If the new boot reaches the desktop, `schema-bootok` marks it good and disarms.
If it does not, the counter runs down and GRUB boots the pre-deploy snapshot.

## Activation (one-time, reboot-gated)

    make install-bootguard                 # confirmer + grub.d hook + svc
    ln -s schema-bootok.svc <rail>         # add to the boot rail (dep=display-manager)
    grub2-mkconfig -o /boot/grub2/grub.cfg # pick up 09_schema_fallback

`grub2-mkconfig` is safe to run on Fedora: its `10_linux` rewrites the options
line of every BLS entry to `GRUB_CMDLINE_LINUX`, which would drop `init=` and a
snapshot entry's `rootflags=subvol=`, so the package ships `09_schema_bls_save` /
`11_schema_bls_restore` around it to put the schema-init entries back. Without
the package (hand install), check `grep options /boot/loader/entries/schema-*`
after every mkconfig.

Validate the counting logic under vmtest (boot, withhold `boot_success`, reboot,
assert the fallback id is chosen) before trusting it on hardware.

## After a fallback

The snapshot's own `schema-bootok` marks that boot good and clears the counter, so the
next reboot goes back to the default entry, broken or not. To stay on the snapshot,
pick its entry again. `tests/qemu-ci/grub-layouts.sh` shows this under real GRUB.

With `/boot` on btrfs, GRUB can only count in grubenv's `env_block`, which
`grub2-editenv` adds at its first write on Fedora 44 and later. Without it
(`grub2-editenv list | grep env_block`) the guard never fires.

## While a release upgrade is pending

A half-installed release can still show a desktop. So while `/var/lib/schema-upgrade/run`
describes an open upgrade, `schema-bootok` also asks `schema-upgrade-verdict`. The boot
is marked good only if the install is recorded as finished and the new release and
kernel are running. Otherwise it writes nothing, the fallback stays armed, and the
reason is in `/run/schema-upgrade-unconfirmed`. `schema-verify-baseline.svc` holds back
its baseline the same way. Without a pending upgrade nothing changes.

## Tunables / defaults

- `boot_counter` (arm's `N`): **2**. The new entry gets **N−1** boots: GRUB's stock
  `08_fallback_counting` counts down before `09_schema_fallback` looks, and falls
  back once the count reaches 0. The default gives the new entry one boot; one that
  doesn't confirm success sends the next boot to the snapshot. `N=3` allows one flaky
  boot, two in a row fall back. `arm` refuses N below 2, which would boot the snapshot
  without ever trying the new entry. Tested under real GRUB in `tests/qemu-ci/grub-fallback.sh`.
- auto-reboot-on-hang: **off** — on timeout the guard only logs; pick the
  fallback entry manually (the box stays reachable over SSH).
- `SCHEMA_BOOTOK_TIMEOUT`: **90s** — clears a healthy cold boot with margin,
  well under a multi-minute stall.
- `SCHEMA_SNAP_KEEP`: **3** snapshots retained.

## Manual rollback

At power-on, reveal the GRUB menu (Esc / hold Shift) and pick a
`schema-init snapshot …` or `schema-init fallback …` entry. It is one-shot; a
normal reboot returns to the default. Work done inside a snapshot session writes
to that snapshot subvol and its frozen `/home`, not the live system — it is a
recovery boot, not a work session.
