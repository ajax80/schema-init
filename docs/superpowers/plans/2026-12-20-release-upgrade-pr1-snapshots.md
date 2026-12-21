# Release Upgrade PR 1: Snapshot Identity and Boot Facts

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `schema-snapshot` can create, protect, arm and delete one exact snapshot, and real GRUB shows what happens after a fallback in each disk layout.

**Architecture:** New flags on the existing bash script; without them it behaves as today, except that pins are respected. A new QEMU test boots Fedora's GRUB on disks with each layout. The guest runs the real `grub2-editenv`, so the split between the raw block and the file is tested, not modelled.

**Tech Stack:** bash, POSIX sh tests with stubbed tools, QEMU + OVMF, Fedora GRUB, `mkfs.btrfs --rootdir --subvol`.

**Spec:** `docs/superpowers/specs/2026-12-20-release-upgrade-design.md`

PRs 2 to 5 get their own plans. PR 2's waits for Task 4's results.

## Global Constraints

- Without the new flags, output and behaviour don't change, apart from pins being respected.
- Never delete or arm a snapshot the caller didn't identify.
- No test needs root or touches the host's `/boot`.
- No docstrings; comments only for a reason the code can't show.
- `schema-snapshot` stays one bash script.
- Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

- `/home` isn't a btrfs subvolume, so the second snapshot fails: exit nonzero, no JSON, no pin, and no orphan root snapshot left behind (Task 1).
- `btrfs subvolume show` prints `Parent UUID` and `Received UUID` too: only the `UUID:` line counts (Task 1).
- A finished upgrade leaves `schema_fallback_id` set with no `boot_counter`: that isn't an armed guard, and `arm --id` must work (Task 2).
- The snapshot's entry exists but its `rootflags` names another subvolume: refuse to arm (Task 2).
- `btrfs subvolume delete` fails: `delete --uuid` says so, exits nonzero and keeps the boot entry (Task 3).

---

### Task 1: Create a pinned, identified snapshot

**Files:**
- Modify: `scripts/schema-snapshot` (paths at the top, `cmd_create`, `cmd_prune`, `cmd_delete`, usage)
- Create: `tests/test_snapshot_identity.sh`
- Modify: `Makefile` (run it after `tests/test_snapshot_prune.sh`)

**Interfaces:**
- Produces: `schema-snapshot create [--no-prune] [--pin] [--json] [label]`, `schema-snapshot unpin NAME`
- Produces: JSON on stdout, one line: `{"name":"…","root_uuid":"…","home_name":"…-home","home_uuid":"…"}`. With `--json` every other line goes to stderr.
- Produces: pin file `/var/lib/schema-init/snapshot-pins`, one snapshot name per line
- Produces: shell functions `subvol_uuid PATH`, `is_pinned NAME`
- Produces: environment overrides for tests: `SCHEMA_SNAP_ENTRIES`, `SCHEMA_GRUBENV`, `SCHEMA_SNAP_PINS`

- [ ] **Step 1: Write the failing tests** in `tests/test_snapshot_identity.sh`, with stubs in the style of `tests/test_snapshot_prune.sh`. The `btrfs` stub makes directories for `snapshot`, removes them for `delete`, and for `show` prints all three UUID lines:

```
	UUID: 			aaaa-<basename>
	Parent UUID: 		pppp
	Received UUID: 		-
```

  Assertions:
  - `create --no-prune --pin --json t`: exit 0; stdout is exactly one line that `python3 -c 'import json,sys; json.load(sys.stdin)'` accepts; `root_uuid` is `aaaa-<name>` and `home_uuid` is `aaaa-<name>-home`; the pin file has `<name>`.
  - With 4 older snapshots, `--no-prune` deletes none.
  - `SCHEMA_SNAP_KEEP=1 create x` deletes the unpinned older ones and keeps the pinned one, printing `kept: <name> (pinned)`.
  - `delete <pinned>`: exit nonzero, message has `pinned`, snapshot still there. After `unpin`, `delete` works.
  - The `/home` snapshot fails: exit nonzero, empty stdout, no pin, no `schema-snap-*` directory left.
  - `create t` without flags prints the same `created:` line on stdout as before.

- [ ] **Step 2:** Run `sh tests/test_snapshot_identity.sh`. Expected: FAIL on the first `--json` case.
- [ ] **Step 3: Implement.** Write the pin only after the boot entry is written, through a temporary file and rename. Labels stay restricted to what the JSON can hold unescaped: refuse anything outside `[A-Za-z0-9._-]` when `--json` is given.
- [ ] **Step 4:** Run `sh tests/test_snapshot_identity.sh && sh tests/test_snapshot_prune.sh && sh tests/test_snapshot_arm_gate.sh`. Expected: all pass.
- [ ] **Step 5:** Commit: `schema-snapshot: create can pin a snapshot and print its identity (#701)`

### Task 2: Arm a named snapshot

**Files:**
- Modify: `scripts/schema-snapshot` (`cmd_arm`)
- Test: `tests/test_snapshot_identity.sh`

**Interfaces:**
- Produces: `schema-snapshot arm [--force] [--id NAME] [N]`

- [ ] **Step 1: Write the failing tests.** Assertions:
  - `arm --id OLD 3` with a newer snapshot present sets `schema_fallback_id=OLD`, `boot_counter=3`, `boot_success=0`.
  - `boot_counter` is written last, so a crash before it leaves the box unarmed.
  - `boot_counter=2` already set: exit nonzero, message has `already armed`, no `set` call. Same with `--force`.
  - `schema_fallback_id` set but no `boot_counter`: arms.
  - No entry for NAME, or its `options` lack `rootflags=subvol=NAME` as a whole word: exit nonzero, nothing written.
  - `--id` with no value: usage error before verify runs.
  - `arm 3` without `--id` still picks the newest.
- [ ] **Step 2:** Run `sh tests/test_snapshot_identity.sh`. Expected: FAIL, `--id` gives a usage error.
- [ ] **Step 3: Implement.** `check_armable` reads `/boot/grub2/grub.cfg`, the ESP and the rail: give those paths overrides too (`SCHEMA_GRUBCFG`, `SCHEMA_SNAP_ESP`, `SCHEMA_SNAP_RAIL`) so the test never reads the host's. The "already armed" check applies only with `--id`.
- [ ] **Step 4:** Run the three snapshot tests. Expected: all pass.
- [ ] **Step 5:** Commit: `schema-snapshot: arm --id arms one named snapshot (#701)`

### Task 3: Delete only by verified identity

**Files:**
- Modify: `scripts/schema-snapshot` (`cmd_delete`), `docs/boot-success-guard.md` (the new flags and pins)
- Test: `tests/test_snapshot_identity.sh`

**Interfaces:**
- Consumes: `subvol_uuid PATH`, `is_pinned NAME` (Task 1)
- Produces: `schema-snapshot delete --uuid ROOT_UUID HOME_UUID NAME`

- [ ] **Step 1: Write the failing tests.** Assertions:
  - Both UUIDs match: root, home, entry and `/boot/NAME` go, exit 0.
  - Either UUID differs, or either subvolume is missing: exit nonzero, nothing deleted.
  - Pinned or armed: refused, as without `--uuid`.
  - The `btrfs` stub fails on delete: exit nonzero, no `deleted:` line, boot entry still there.
- [ ] **Step 2:** Run `sh tests/test_snapshot_identity.sh`. Expected: FAIL on the first `--uuid` case.
- [ ] **Step 3: Implement.** Check both UUIDs before deleting either. Plain `delete NAME` keeps its present behaviour.
- [ ] **Step 4:** Run the three snapshot tests, then `make test`. Expected: all pass.
- [ ] **Step 5:** Commit: `schema-snapshot: delete --uuid deletes only the snapshot it names (#701)`

### Task 4: What GRUB boots after a fallback

**Files:**
- Create: `tests/qemu-ci/grub-layouts.sh`
- Modify: `.github/workflows/ci.yml` (`grub-fallback` job: run it; add `btrfs-progs`, `grub2-tools-minimal` to the packages)
- Modify: `docs/superpowers/specs/2026-12-20-release-upgrade-design.md` (the table under "Facts", with what was seen)

**Interfaces:**
- Consumes: the approach of `tests/qemu-ci/grub-fallback.sh` (tools check, static binaries, `hook`, OVMF, serial log). Copy what's needed; don't refactor that test here.
- Produces: one line per case on stdout: `LAYOUT <layout> <case>: boots=<entry>,<entry>,<entry> counter=<value>`

The disk: a FAT ESP whose grub.cfg names the original root's `/boot/grub2` by path, as Fedora's does, and:

| Layout | Root filesystem | grubenv |
|---|---|---|
| `sepboot` | btrfs, subvolumes `root` and `snap` | on a separate ext4 `/boot` |
| `inroot-block` | btrfs, `/boot` inside each subvolume | `env_block=512+1`, block in GRUB's format |
| `inroot-file` | btrfs, `/boot` inside each subvolume | no `env_block` |

The grub.cfg header is the F45 one, including its `next_entry` and `env_block` handling. The guest mounts the subvolume its `rootflags` names, and that system's `/boot`. It then runs the real `grub2-editenv` (copied in with its libraries) for the writes `schema-bootok` makes: `set boot_success=1`, `unset boot_counter`. It prints `CI-BOOTED ci_entry=<name>` and reboots; the third boot powers off.

- [ ] **Step 1: Write the test with the spec's predictions as assertions.** The guard starts exhausted by a dead `new` entry with `boot_counter=2`, and `saved_entry=new`. `new` boots normally once a marker file is set, so the later boots can be observed.

| Case | `sepboot` | `inroot-block` | `inroot-file` |
|---|---|---|---|
| `bootok`: snapshot runs bootok's writes, two more reboots | `snap,new,new` | `snap,new,new` | `snap,snap,snap` (seen: no fallback) |
| `silent`: snapshot writes nothing, two more reboots | `snap,snap,snap` | `snap,snap,snap` | `snap,snap,snap` |

  Two cases record what happens without a prediction, and only fail if no entry boots: `next-left` (`next_entry=new`, `boot_counter=3`) and `next-spent` (`next_entry=new`, `boot_counter=0`).

- [ ] **Step 2:** Run `sh tests/qemu-ci/grub-layouts.sh`. Expected: 12 `LAYOUT` lines. A mismatch with a prediction is a finding: check the disk and guest are right first, then go on to Step 4.
- [ ] **Step 3: Prove the test can fail.** Remove `scripts/09_schema_fallback` from the generated grub.cfg, run again, and expect the `bootok` and `silent` cases to fail. Put it back.
- [ ] **Step 4: Update the spec's table** with what was seen, and drop "come from reading the code". If a prediction was wrong, correct "Settling an unconfirmed upgrade" to match and show Jonathan before PR 2.
- [ ] **Step 5:** Run `sh tests/qemu-ci/grub-fallback.sh` as well. Expected: PASS, unchanged.
- [ ] **Step 6:** Commit: `tests: what GRUB boots after a fallback, in three layouts (#701)`

### Finish

- [ ] Rebase on `origin/master`, `make test`, one `/code-review` pass, fix what holds up.
- [ ] Send the diff to Troy for review.
- [ ] Open a draft PR with the spec and this plan. Mark it ready and merge once the fixes are pushed and every check is green.
