# Running a schema-init box

## Runtime control

`schema-ctl` is a control client that communicates with the running init over a Unix domain socket at `/run/schema-init.sock`.

```sh
sudo schema-ctl status          # full state dump for all services
sudo schema-ctl status --json   # machine-parseable JSON — for supervisory loops and IEC 62304 audit
sudo schema-ctl status --kv     # flat key=value — grep-friendly
sudo schema-ctl status <name>   # one service: state, last exit, readiness, each hardening knob and its source
sudo schema-ctl timing          # per-service spawn→ready cost, boot critical path first
sudo schema-ctl analyze         # boot critical chain + waterfall; how each service proved ready (notify / bus-name / ready_path / stable timer / exit)
sudo schema-ctl analyze <name>  # the dependency chain that held <name> back
sudo schema-ctl list            # names and current states only
sudo schema-ctl cat <name>      # the .svc file and its drop-ins, in apply order
schema-ctl graph [<name>] | dot -Tsvg > deps.svg   # dependency graph (all, or <name>'s chain); missing deps in red
sudo schema-ctl start <name>    # start a stopped or EXCISED service
sudo schema-ctl stop <name>     # send SIGTERM to a running service
sudo schema-ctl restart <name>  # stop + re-queue through the state machine
sudo schema-ctl add <svc|path>  # load a new .svc at runtime (bare name = /etc/schema-init/services/<name>.svc)
sudo schema-ctl reload          # re-read the services directory (rejected if new config has a cycle)
sudo schema-ctl reload --evict  # reload + SIGTERM any running service no longer present in config
sudo schema-ctl pet <name>      # service heartbeat check-in — resets watchdog_timeout_ms window
sudo schema-ctl reset [<name>]  # reset restart/dormant counts and re-queue failed services (clears circuit_broken=1); with a <name>, also starts it if it was stopped. Bare reset leaves stopped services and finished oneshots alone
sudo schema-ctl reexec [<path>] # replace the PID 1 binary in place, services keep running; refused unless verify passes (--force skips)
sudo schema-ctl verify          # before a reboot: will the next boot come back, and will the way back work?
sudo schema-ctl reboot          # orderly shutdown sweep, then reboot (also: poweroff); from a terminal, refused on a verify FAIL/CHANGE (--force skips)
```

**`reload --evict`** sends SIGTERM to each running service that is no longer in the config, then gives it 3 seconds. Whatever is still in its cgroup after that is killed with `cgroup.kill`, including children left behind by a main process that did exit. A service that exits on SIGTERM in time is not reported as killed. Once the cgroup is empty its directory is removed. If a later `reload` or `reexec` brings the same service name back within those 3 seconds, the old instance's leftovers are killed first, so the new instance starts in a clean cgroup and is not caught by the old deadline. A task still in the cgroup 5 seconds after the kill (stuck in D state) is logged once, and the directory is removed when it finally dies. Without `--evict`, removed services keep running unmanaged until they exit on their own.

`schema-ctl` exits 1 when PID 1 refuses a command (`err:` reply), so scripts can check it. The socket is `chmod 0600` — root only. Build alongside the init binary:

```sh
make schema-ctl
sudo cp schema-ctl /usr/local/bin/schema-ctl
```

---

## The rail on the console

On a VT in text mode PID 1 draws the boot as a status display (README, "The rail"): its own `schema-10x20` font and palette, loaded at start; one line per meaningful event with a colour chip; a finish line once nothing has been starting for a second (or `rail still starting after 120s`). After that, lines use a dashed track and the wall clock; a live re-exec never redraws the banner. Shutdown draws `S C H E M A//H A L T`, one line per service that was up (`STOPPED`, `KILLED` if it needed SIGKILL, `EXITED` if it went on its own, `STUCK` if even the kill didn't take), and restores the console palette through `/dev/tty0` before the reboot.

- Plain lines whenever stdout isn't a VT in `KD_TEXT` (serial console, log file, Plymouth), and for the rest of the boot if any font or palette ioctl fails (`rail.log` says which). Shutdown decides again: after a splash boot it starts plain and turns styled once the desktop has let go of the VT. During the boot and the shutdown PID 1 also puts its font back if `systemd-vconsole-setup` (run from udev) replaces it.
- `rail.log` is unchanged: the same plain line as before, styled mode or not.
- A splash hides it at startup. `sudo schema-rail show` takes `rhgb`, `splash` and `quiet` off the schema-init boot entries (`quiet` becomes `loglevel=4`), for later kernels too; `sudo schema-rail splash` undoes it. The setting is the file `/etc/schema-init/no-splash`; stock and snapshot entries are left alone. Fedora only: elsewhere edit the kernel command line.
- Off: `schema.rail=plain` (cmdline) or `plain` in `/etc/schema-init/rail`. Font only off: `schema.rail_font=off` or `nofont`. The font also skips itself under 1024 px, while the console can't say how wide it is, or when `/etc/vconsole.conf` `FONT=` (Debian `/etc/default/console-setup` `FONTFACE=`) names another font (the stock `eurlatgr` and `Fixed` don't count).
- The pre-schema palette is kept in `/run/schema-init/console-orig` so a re-exec'd PID 1 restores the original, not its own.
- `tests/livetest/vmtest-vt.sh` boots the build on a UEFI framebuffer console in QEMU and saves screenshots.

## Before a reboot: schema-ctl verify

`schema-ctl verify` answers one question: if you reboot now, will this box come back, and if it doesn't, will the way back work? It reads, it never writes (except `--accept`, below), and it judges the configuration the **next** boot will use, not the running one. A live re-exec can leave a running PID 1 that looks fine while the next boot is broken; that is what this is for.

```sh
sudo schema-ctl verify            # the full report
sudo schema-ctl verify --quiet    # only FAIL / CHANGE / WARN / UNRESOLVED lines and the result
sudo schema-ctl verify --accept   # accept the current CHANGE set (refused while anything FAILs)
```

The report has four sections:

- **Next boot.** The entry GRUB will pick, from grubenv, the BLS entries and `grub.cfg`'s header (`next_entry`, else the header's `default=` — `saved_entry` under `GRUB_DEFAULT=saved`, a menu position in blscfg's order otherwise: file names compared as name-version-release, newest first, so with no `saved_entry` a `schema-snap-*` entry sorts above every kernel when the machine-id starts with a letter (a–f) and below every kernel when it starts with a digit; an unreadable entry or two names that compare equal (GRUB keeps only the first) make the position UNRESOLVED, and an entry named by `saved_entry`, `next_entry` or `schema_fallback_id` that ties with another may be the one GRUB dropped, so it is UNRESOLVED too — then the boot guard's fallback rule), the normal default, and the guard's fallback. `$var` in an entry's options takes its value from grubenv/env_block or from a top-level literal `set` in `grub.cfg` (00_tuned's `tuned_params`); a name both set to different values is UNRESOLVED, since which one GRUB ends with depends on the config's order. Each entry is checked: no blank line before its last key (GRUB stops there), one `root=`/`rootflags=`/`init=`, `root=` is a present device, with no `initrd` a `root=` the kernel can resolve alone (`PARTUUID=`, `PARTLABEL=`, `/dev/<name>`, `major:minor`; `UUID=`/`LABEL=` there panics), the `rootflags=subvol=` subvolume exists, the kernel and every initrd exist, and `init=` is executable inside that entry's root. The root is mounted read-only in a private namespace and unmounted again; nothing is written.
- **Services.** The next boot's `init=` binary runs `--check` on that root's `.svc` files with that entry's kernel command line, sandboxed, and the result is compared with the baseline written at the last good boot (`--write-baseline`). A service that no longer loads is a FAIL; a changed effective setting is a CHANGE, grouped by setting with the services it touches; a new service is a WARN. A setting a schema-init release changed in one of the package's own `.svc` files is a note, not a CHANGE, as long as both the old and the new value are exactly what was shipped. A `systemd` next boot is reported and not compared. The sandbox exists because verify may inspect an entry you never meant to boot: its `init=` (`--version`, then `--check`) runs chrooted in the read-only root, in its own user, mount, pid, network, IPC, UTS and cgroup namespaces, as an unprivileged uid with no capabilities and no_new_privs, seeing only `/dev/{null,zero,full,random,urandom}`, its own `/proc` (`/proc/sys` read-only) and a 64 MB `/tmp`. If the sandbox can't be built the entry is UNRESOLVED; the binary is never run any other way. `sudo make verify-sandbox-live` runs a hostile fake init against it.
- **Ways back.** The guard's fallback entry gets the same checks as the next boot, and here a problem is a FAIL: a guard that can't fire is no guard. Other `schema-snap-*` / `schema-good-*` entries are checked too, as WARNs. `/boot/grub2/grub.cfg` must carry `09_schema_fallback` as live code (not in a comment, not overridden by a later `set default=`), the ESP's `grub.cfg` must be a stub that hands over to `/boot/grub2`, and `schema-bootok` must load on the next boot with an executable `exec=`. All of that is FAIL only while the guard is **armed** (`schema_fallback_id` or `boot_counter` in grubenv) or about to be (`schema-snapshot arm` runs `verify --arming`, or `--arming=NAME` with `--id NAME`). With snapshots but nothing armed, GRUB never picks a snapshot on its own: a broken snapshot entry is a WARN (a manual way back lost) and the guard's wiring (hook, ESP stub, bootok) is a note of what `arm` would need, so a box that only takes manual snapshots isn't blocked from re-exec or reboot. A box that has never used the guard (no `schema_fallback_id`, no `boot_counter`, no snapshot entry) gets a note instead, and so does one where `grub.cfg` carries the guard but nothing has armed it yet (right after `make install-bootguard`, before the first snapshot).
- **Disks.** Every fstab entry, by class: a required local filesystem whose device is missing is a FAIL; a missing `nofail` device or swap is a WARN; network, virtual, bind, automount and layered (LUKS, mergerfs) sources are noted, not checked. I/O and filesystem errors in the kernel log since boot are WARNs naming the disk.

The last line sums it up, e.g. `Result: 0 fail, 1 change (not accepted), 2 warn`, and the exit code says the same:

| Exit | Meaning |
|---|---|
| 0 | pass (WARNs allowed) |
| 1 | a FAIL |
| 2 | no FAIL, but an unaccepted CHANGE, or a lost baseline |
| 3 | nothing worse than UNRESOLVED |
| 64 | usage error (a bad flag); no check ran |

**UNRESOLVED** means verify could not find something out: which entry boots next, a root it could not mount, a next boot whose `init=` is too old to have `--check` (the first upgrade onto this version; on a way back that is only a WARN, since it still boots). It never reports PASS for an input it did not read. Run as a normal user, every section that needs root says `[UNRESOLVED] needs root`.

**`--accept`.** An intended change (you set a new hardening default, a package changed a service) is accepted once: `--accept` records a hash of the current CHANGE set in `/var/lib/schema-init/verify/accepted`, and while the set hashes the same the lines read `[CHANGE accepted]` and exit 0. Any further edit makes a new set and blocks again. A FAIL can never be accepted, and neither can a **lost baseline**: once a baseline has existed (`/var/lib/schema-init/verify/established`), a missing or unreadable one is exit 2 until the next good boot rewrites it. Before any baseline exists, verify warns `no baseline yet` and does not block.

**The baseline** is written at a good boot by `schema-bootok` (desktop boxes) or the `schema-verify-baseline` oneshot (after 60 s in which no service restarts and every one is seen in a healthy state at each check; a move between healthy states, such as a timer going PERFECT → FULL_TRUST → PERFECT or a daemon promoting FULL_TRUST → FUNDAMENTAL, does not restart the window, and a service that crashes does through its restart count). A service that failed and stays failed only blocks this if it is `critical=1`; a non-critical one (mcelog on a CPU it doesn't support) is recorded in `/var/lib/schema-init/verify/boot-failed` and shown by verify as a `[note]`. A PID 1 too old to report `critical=` keeps the strict rule: any failed service blocks. `--write-baseline` refuses when PID 1 was live re-exec'd since it booted (`status --kv` reports the version PID 1 booted as `booted_version=` and the image it booted from as `booted_image=<dev>:<ino>`, which `/proc/1/exe` must still match, so a same-version rebuild re-exec'd in is caught too): the running binary never proved a boot, so the baseline waits for the next one. It also refuses, with its own message, when PID 1 does not answer `status --kv`. A PID 1 from before `booted_image=` is judged by the version alone.

**The gates.** `schema-ctl reexec` (with or without a path) runs `schema-ctl verify --quiet` first and refuses on exit 1 (FAIL), 2 (unaccepted CHANGE or lost baseline) or 3 (UNRESOLVED), and when verify can't run at all (missing, crashed, exit 64, or still running after 105 s: "verification unavailable"). verify always inspects the next boot, the normal default and the guard fallback (up to 30 s each); other snapshot entries are only started within 45 s, and one it has no time left for is a WARN, "not inspected". `schema-ctl reboot` and `poweroff` are gated only from a terminal (stdin and stderr both ttys, so `sudo reboot` typed in a shell, arriving through the systemctl shim, counts): exit 1 or 2 refuses with the report and `schema-ctl: reboot refused — fix the above or run 'schema-ctl verify --accept'; run 'schema-ctl reboot --force' to override` (on exit 1 without the `--accept` hint, since a FAIL can't be accepted); UNRESOLVED lines are shown as `[WARN]` and the reboot goes ahead; an unavailable verifier prints `[WARN] verification unavailable; proceeding with reboot` and goes ahead, so a box that needs to go down is never stranded. Scripts, services and scriptlets (no terminal) are never gated on reboot/poweroff. `--force` (`schema-ctl reboot --force`, `schema-ctl reexec --force [<path>]`) skips the check every time; through the systemctl shim, `reboot -f`, `poweroff --force`, `halt -f` and `systemctl reboot --force` pass it on (`shutdown -f` does not). A verifier that ignores the 105 s timeout's SIGKILL is given 2 s more, then left behind; ^C or SIGTERM during the check kills the verifier with schema-ctl. The desktop menu's Restart and Shut Down go through schema-logind and are **not gated, on purpose**: Plasma closes every app and ends the session before it calls login1 `Reboot`/`PowerOff`, so a refusal at that point would protect nothing and leave you at a login screen with no explanation, and verify is far too slow for the `CanReboot` Plasma keeps polling. The warning comes earlier instead. Every real `schema-ctl verify` run (the re-exec gate after a package upgrade, `schema-snapshot arm`, one you type) records its result in `/run/schema-init/verify-status`, and `schema-doctor-verify.svc` watches that file: within seconds of a FAIL, schema-doctor posts a desktop notification naming it ("next boot may fail: … — run schema-ctl verify"), and "all clear" once a later run passes. An unaccepted CHANGE or an UNRESOLVED shows as AMBER in `schema-doctor --status` without a popup. `notify=no` in schema-doctor's config turns the popups off; a run as a normal user never writes the file. A `.svc` edited by hand is seen at the next verify run, not before.

A package upgrade re-execs PID 1 through the same gated `schema-ctl reexec`: on a refusal the report is in the dnf/apt output, the transaction still succeeds, and PID 1 keeps its old binary until you fix or `--accept` and run `schema-ctl reexec`. When the release changed a `.svc` that PID 1 has loaded, the re-exec goes ahead and that service keeps its old settings until the next boot; the output names it. A PID 1 up to 0.4.44 can't do that: it keeps its old binary, and the output says to reboot to finish. The unattended reboots (Pi boot deadline, the D-Bus and udev flip healthchecks, the flip wizard) pass `--force`. `schema-snapshot arm` runs `schema-ctl verify --quiet` and arms nothing on any non-zero exit, unavailable included (`schema-snapshot arm --force` skips it).

On a Raspberry Pi (no GRUB) the boot-entry sections say "not applicable" and the services are checked from `cmdline.txt` with the boot wrapper's own rule. Any other bootloader (no `/boot/grub2/grubenv`, or no BLS entries directory: Debian's `/boot/grub`, systemd-boot) is not judged in v1: Next boot, Services and Ways back each say `[note] not applicable: unsupported bootloader (v1)` and never change the exit code; Disks still run. A grubenv that is a dangling symlink, or missing while fstab's `/boot` is unmounted, is UNRESOLVED, not unsupported.

## Kernel updates

`99-schema-init.install` runs last in every `kernel-install add`, and `grub.d/11_schema_bls_restore` calls it again after every `grub2-mkconfig`. Two guards apply on every box:

- **No-initramfs kernels.** A kernel whose version contains `-schema` or `.schema.` (the `kernel-cachyos-schema` rpm) is built to boot without an initramfs. Every entry that boots one loses its `initrd` line, and `root=UUID=` becomes `root=PARTUUID=` (via `blkid`). Both `kernel-install` and `10_linux` write `root=UUID=`, which only an initramfs can resolve. If no PARTUUID is found, the hook prints a warning and `schema-ctl verify` reports the entry.
- **nvidia gate.** On a box booted into schema-init with the nvidia module loaded, a new kernel that has no `nvidia.ko*` under `/lib/modules/<version>` does not become the default. The running kernel's entry stays default and the new version goes into `/var/lib/schema-init/held-kernel`. When the module's rpm is installed (akmods), an rpm file trigger runs `99-schema-init.install promote`, which makes it the default. Every later `add` and `grub2-mkconfig` runs it as well. A newer kernel that became the default meanwhile drops the hold instead. The gate never overrides a `boot-default` pin.

## Recovery console

When a Wayland compositor wedges, `ctrl-alt-F2` only gets you another login on the same broken session, and systemd's `rescue`/`emergency` targets are all-or-nothing — they tear the session down and lose your work. `schema-board` on a dedicated VT is the alternative: a surface that sits **below** the compositor and shows you what is actually wrong.

```sh
schema-board --tty /dev/tty8                    # then ctrl-alt-F8 to look at it
schema-board --tty /dev/tty8 --interactive      # ...and fix something from there
```

On a VT in text mode the board draws in the boot rail's look — `S C H E M A//B O A R D` banner, colour chips, the rail's glyphs when the console font is `schema-10x20` (ASCII otherwise) — in two columns when one would run off the screen; a list too long for both ends in `… N more`. Piped or `--once`, it prints the plain table. Tests force the look with `SCHEMA_BOARD_STYLE=font|ascii|plain`, `SCHEMA_BOARD_SIZE=<cols>x<rows>` and (with `--once`) `SCHEMA_BOARD_SEL=<n>`.

`--interactive` adds a cockpit: `↑`/`↓` (or `j`/`k`) to select a service, `enter` to raise a card,
`y` to apply, `n` to cancel. The card is chosen from the service's state — `DORMANT` gets `reset`,
`EXCISED` gets `start`, anything else gets `restart` — and the confirm panel prints the exact
command before it runs:

```
 ▸ restart frigate?
   will run: schema-ctl restart frigate
   [y] apply   [n] cancel
```

**Browsing stays read-only.** The board is a pure shared-memory reader until you press `y`, so it
needs no root to watch and keeps working when the control socket is wedged. Only applying a card
opens the socket, and that needs root. The board can only ever issue a command you could have typed
yourself. `ctrl-C` always works — `ISIG` is left on deliberately.

Note that this lets anyone at the physical console restart a service. The shipped gettys ask for a
password, so this is a new privilege for whoever can reach the keyboard — worth knowing before you
enable it on a machine other people can walk up to.

It reads the shared-memory export rather than the control socket and depends on nothing graphical, so a frozen desktop, a wedged control socket, and a saturated D-Bus all leave the **process** working. Give it a VT no getty owns — `services/` ships gettys on tty2–tty6, and tty1 is the display manager, so tty7 and up are free.

### What it survives, and what it does not

✅ **VT switching works on a graphical schema-init system.** This was broken until 2026-07-26 and is now fixed in `scripts/schema-logind.py`. Confirmed on real hardware — NVIDIA, `sddm`-started KDE Wayland session — by a human looking at the screen, which is the only evidence that settles a question about what is visible.

| | |
|---|---|
| The board keeps reading and updating while the compositor is wedged | **Yes** — `seq` advanced 228430 → 228569 across a 30 s freeze with `kwin_wayland` in state `T` |
| You can *see* it while the compositor is **healthy** | **Yes** — `ctrl-alt-F8` shows the console, `ctrl-alt-F1` returns to a repainted desktop |
| You can *see* it while the compositor is **wedged** | **Yes** — the board rendered, in colour, with `kwin_wayland` in state `T` |

**The wedged case is what the recovery console exists for, and it is the fail-safe that carries it.** With the compositor `SIGSTOP`ed it cannot answer `PauseDeviceComplete`, so every device ack goes missing. Releasing the VT anyway — rather than waiting for acks that will never arrive — is the only reason the switch completes:

```
VT release requested — pausing 10 device(s)
DROP_MASTER ok on fd=11
10 device ack(s) missing — releasing anyway
VT_RELDISP(1) — switch allowed to proceed
```

Blocking there would strand the kernel mid-switch with DRM master already dropped: a black screen with no way back. On `SIGCONT` the compositor flushes all ten acks and a late `Seat.SwitchTo` for the keypress it was frozen on, and the session recovers. Note that in the wedged case the kernel drives the handoff alone through `VT_PROCESS` — `Seat.SwitchTo` arrives *after* the release, not before it as in the healthy case. That is the difference a polling implementation cannot cover.

### How the handoff works

A graphical session needs this chain, and every link now exists:

```
ctrl-alt-F<n>
  → kernel signals schema-logind (VT_PROCESS) and WAITS   ✅ VT_SETMODE at TakeControl
  → logind sends PauseDevice to the compositor            ✅ pause, per device taken
  → logind drops DRM master                               ✅ DRM_IOCTL_DROP_MASTER
  → logind acks with VT_RELDISP, kernel completes switch   ✅
  → fbcon restores the mode with master already free      ✅ console repaints
  → on return: VT_RELDISP(VT_ACKACQ), SET_MASTER, ResumeDevice
```

**`VT_PROCESS` mediation is the load-bearing part, and a polling implementation cannot replace it.** An earlier fix watched `/sys/class/tty/tty0/active` every 250 ms and implemented `PauseDevice`/`ResumeDevice`, `VTNr`, and `Seat.SwitchTo` — all necessary, none sufficient. The kernel completes a VT switch *synchronously*, and fbcon's mode restore runs during it, while master is still held; it fails silently and is never retried. Measured: after the poll dropped master the console sat at **15** non-black pixels, and a *second* switch — master already free — painted **32,771**. The active-VT poll survives only as a fallback for when `VT_SETMODE` fails.

Two things this depends on, both worth knowing before you touch it:

- **`ReleaseControl` restores `VT_AUTO`.** KWin calls it from `~LogindSession`. Anything that takes control and exits — a display-manager greeter, for instance — tears mediation down for whoever comes next.
- **The chord arrives twice**, once from the kernel's VT handler and once from the compositor calling `Seat.SwitchTo` for the same keypress. Handling it twice overwrites and leaks the pending-ack timer.

Two earlier revisions of this section were wrong in ways worth recording. The first blamed a *stopped* compositor for being unable to release DRM master; a healthy one does not release it either, because nothing asks. The second proposed having the board take DRM master itself, which cannot work — `DRM_IOCTL_SET_MASTER` fails while another process holds master. The real cause was that `Properties.Get` for `VTNr` failed, so KWin's `LogindSession::create()` bailed and it silently fell back to `NoopSession`, whose `switchTo()` is an empty function body.

**On a machine with no graphical session** — a server, a Pi, an initramfs-less boot before the display manager starts — the recovery console works regardless, because nothing has taken KMS.

If you are stranded on an invisible VT, `sudo chvt 1` from any other shell (ssh included) puts you back.

To have PID 1 own it from boot, copy `services/schema-board.svc.example` into `/etc/schema-init/services/`:

```ini
name=schema-board
exec=/usr/bin/schema-board
args=--tty
args=/dev/tty8
needs_root=1
critical=0
```

Two things about that file are load-bearing:

- **`args=` is one argument per line.** `args=--tty /dev/tty8` on a single line passes *one* argv of `"--tty /dev/tty8"`, which `schema-board` rejects. Repeat the key.
- **`--tty` is not optional for a service.** Services are spawned with stdout redirected to `/var/log/schema-init/<name>.log`, so without `--tty` the board would faithfully paint its frames into a logfile.

On the console it takes over, the board disables screen blanking and hides the cursor, restoring the cursor when it exits.

---

## Who logind trusts at the console

schema-logind lets only the console's user take devices, power off or reboot. It decides who that is from the session files that logins register (`/run/systemd/sessions/`): the session on the front VT, else the single active one. With no session files at all (a login path that registers none) it trusts nobody: power off, reboot and `TakeDevice` requests are refused until a login registers, and logind's log says so once, naming the flag below. (The seat's uaccess ACLs are separate and still follow logind's best guess at the active user.)

To get the old behavior back on such a box, create `/etc/schema-init/logind-run-user-authz`: then, with no session files, the one user with a `/run/user/<uid>` is trusted; two or more are still nobody. The cost: a user who lingers keeps `/run/user/<uid>` with no one at the console, so their background jobs could power the box off or take its devices. The flag is ignored once any session file exists.

## Debugging

### Service state

```sh
sudo schema-ctl status          # full dump: state, pid, restart count, weight
sudo schema-ctl list            # compact: name + state only
sudo schema-ctl timing          # kernel→PID1 handoff + per-service stable timestamps
schema-top                      # live: state, PID, CPU% and memory per service (also: schema-ctl top)
```

On a terminal, `status` colours each state the way the board does (purple PERFECT, green stable, yellow failing, blue DORMANT, red EXCISED); piped, with `--json`/`--kv`, `NO_COLOR` or `TERM=dumb` it stays plain.

`schema-top` is `schema-board`'s top view: the same shared-memory table, so it needs no root and never touches the control socket, plus each service's CPU% (100% = one core) and memory from its cgroup. Sorted by CPU; `c`/`m`/`n` sort by CPU, memory or name, `r` reverses, `j`/`k` or the arrows scroll, `q` quits. `schema-top --once` prints one snapshot (CPU% over half a second), for scripts and ssh one-liners. Idle services' CPU% is dim, 50%+ yellow, a pinned core bold red.

A service stuck in `NEW_PROCESS` means its dependencies haven't stabilised. `status` shows the state of every dep — trace upward.

A service in `FRICTION` is in last-chance recovery. On the next failed F6 probe it enters `DORMANT` (exponential backoff) rather than going straight to EXCISED. Use `sudo schema-ctl start <name>` to manually re-queue it immediately instead of waiting out the backoff.

### Service logs

```sh
sudo schema-ctl log <name>        # the last 50 lines of a service's stdout/stderr
sudo schema-ctl log -n 0 <name>   # all of it
sudo schema-ctl log -f <name>     # follow; keeps going across the nightly logrotate
sudo schema-ctl log rail          # the boot rail's own log
schema-ctl --user log <name>      # a schema-user service's log
```

The files are plain text in `/var/log/schema-init/<name>.log`, or `/run/log/schema-init/` when PID 1 started a service before `/var` was writable; `log` reads whichever was written last. They are `0640 root`, hence `sudo`. If a service is failing silently, its output is here.

### D-Bus tracing

If a desktop application hangs for exactly 25–30 seconds, D-Bus auto-activation is timing out trying to reach an unregistered interface. Trace it:

```sh
dbus-monitor --system 2>&1 | grep -A4 "method call"
```

The culprit will appear as a `method call` to a `destination=org.freedesktop.SomeName` that produces no `method return` for ~25 seconds.

Fix options:
1. Register the interface — see schema-logind for the pattern
2. Mask the activation file: `sudo rm /usr/share/dbus-1/system-services/<name>.service`

### Rescue shell

**Rescue boot.** Add `schema.rescue` (or `single`, `s`, `S`, `1`, `rescue`) to
the kernel command line; on Devuan/LCOS pick the **schema-init: … (recovery
mode)** GRUB entry. PID 1 mounts `/proc`, `/sys`, `/dev`, `/run`, makes `/`
writable and runs `sulogin` on the console before any service starts: no udev,
no network, nothing from `/etc/fstab` (`mount -a`). Exit the shell and the boot
continues normally. sulogin asks for root's password; with the root account
locked (Fedora's default) it gives no shell and the boot goes on, so use
`init=/bin/sh` there.

**fsck.** `mount-fstab` checks each `/etc/fstab` filesystem with a pass number
above 0 (`fsck -a`) before mounting it; `/` is the initramfs's. Block devices are
checked in parallel, each waiting for its own device, and the results are then
taken in fstab order, so a rescue shell still comes one at a time; a spec that
is a file (a loop image) is checked when its turn comes. FAT filesystems are
skipped when the boot-sector dirty bit and the FAT[1] clean-shutdown bits say
they were unmounted cleanly, unless forced. When fsck
cannot fix one, a `nofail` entry is left unmounted and any other gets the same
sulogin shell; after it, the filesystem is mounted if fsck passes, otherwise
left out. `forcefsck` / `fsck.mode=force` on the command line or `/forcefsck`
force the check, `fastboot` / `fsck.mode=skip` or `/fastboot` skip it; both files count for one boot.

**Dependency cycle.** When the service graph has a cycle, PID 1 starts no
services and runs `/bin/sh` on tty1 without a password. Exiting it halts the
machine. Fix the `.svc` files, then reboot:

```sh
ls /etc/schema-init/services/
vi /etc/schema-init/services/broken.svc
exit
```

---

## Flight recorder

`schema-recorder` is an opt-in service that answers "what just happened" when nothing looks failed. It keeps a rolling record of service events, CPU and memory pressure (read from `/proc`), and kills reported to it, in `/var/lib/schema-init/` (root-only, `0600`). It is not started by default:

```sh
sudo cp /usr/share/schema-init/services/schema-recorder.svc.example /etc/schema-init/services/schema-recorder.svc
sudo schema-ctl add schema-recorder
```

The board shows the latest event on its arrow line. `schema-ctl trace` prints the history; `--since <epoch|HH:MM>` limits it.

Other programs report to it with `schema-recorder send src=NAME kind=KIND msg=TEXT`. For earlyoom, add `-N /usr/local/bin/schema-recorder-earlyoom` to its arguments and each kill is recorded with the pid, name and command line.

---

## Descriptor store (fdstore)

A service with `fdstore=N` in its `.svc` file (0 to 4096, default 0 = off) can hand PID 1 file descriptors to keep across its own restarts. It sends them over `NOTIFY_SOCKET` with `FDSTORE=1` and an `FDNAME=` label; PID 1 holds them and passes them back on the next start, after any `listen=` sockets, through `LISTEN_FDS` and `LISTEN_FDNAMES`. `FDSTOREREMOVE=1` with an `FDNAME=` removes them again. PID 1 never reads or polls a stored descriptor.

| Event | Stored fds |
|---|---|
| `schema-ctl restart`, crash and automatic restart | kept |
| PID 1 re-exec (`dnf upgrade`), config reload | kept |
| `schema-ctl stop`, dormant, excised, removed from config | dropped |
| System shutdown | dropped |

`schema-ctl status` shows `fds=K` for a service holding K descriptors.

**schema-dbus uses it.** On SIGTERM the broker stops taking new work, drains for up to 2000 ms, snapshots its state into a memfd, and stores its listen sockets, the snapshot, and every client connection with its pending fds. Its `dbus.svc` sets `fdstore=1024`, room for every system-bus connection plus the listen and state descriptors. The next start resumes from them, so `sudo schema-ctl restart dbus` keeps every client connected. A client that has not read for 2 s while the broker drains is dropped alone. If the snapshot is unreadable, or PID 1 refused part of the store, the broker starts fresh and clients reconnect, as before.

To update the broker live by hand, install the new package, then restart it:

```sh
sudo dnf upgrade schema-init
sudo schema-ctl restart dbus
```

The package does not restart the broker for you yet. The fallback launcher (`schema-dbus-run.sh`) clears `LISTEN_*` and `NOTIFY_SOCKET` and closes the stored descriptors before it runs stock `dbus-daemon`, which would otherwise inherit them. That needs python3 or perl; with neither, only descriptors 3 to 9 are closed.

---

## Per-user supervisor (schema-user)

`schema-user` runs the same engine as PID 1, as an ordinary user, for that user's own services. It refuses to run as root.

**Started by logind.** schema-logind starts one `schema-user` for you at your first session and stops it 30 s after your last session closes (a new session inside those 30 s, such as an autologin desktop restarting, keeps it running). Your desktop session never waits for it: if it fails to start or keeps crashing, the login goes on as before.

- **Restarts:** if it crashes, logind kills whatever services it left behind and starts it again after 1, 2, 4, 8, 16, 32, then 60 s. After 5 crashes within 5 minutes it gives up, and says so in schema-logind's log. A clean exit (you sent it SIGTERM, or the system is shutting down) is not a crash, and it stays stopped too. Either way it starts again once all your sessions have closed (and you do not linger) and you log in again, or when schema-logind restarts.
- **Linger:** `loginctl enable-linger` (as yourself, from a session, or as root for anyone) starts it at boot and keeps it running with no session; `loginctl disable-linger` undoes that. The flag is `/var/lib/systemd/linger/<user>`.
- **logind restarts:** a `kill -HUP` re-exec of schema-logind, or a stop and start, picks up the running instance instead of starting another. Your services never restart because logind did.
- **Shutdown:** PID 1 sends it SIGTERM along with the containers, so your services get their ordered stop before the final kill.
- **Kill switch:** create `/etc/schema-init/user-supervisor.disabled`, or add `schema.user=0` to the kernel command line at the boot menu, and logind starts no `schema-user` at all. An instance already running is left alone.

| What | Where |
|---|---|
| Service files | `$XDG_RUNTIME_DIR/schema-user/services/*.svc` (same syntax as PID 1's) |
| Control socket | `$XDG_RUNTIME_DIR/schema-user/ctl.sock`, mode 0600 |
| Notify socket | `$XDG_RUNTIME_DIR/schema-user/notify` |
| Service and rail logs | `$XDG_STATE_HOME/schema-user/log/` (default `~/.local/state/schema-user/log/`) |
| Persistent timer stamps | `$XDG_STATE_HOME/schema-user/timers/` |
| Cgroup (delegated to you) | `/sys/fs/cgroup/user.slice/user-<uid>.slice/user@<uid>.service/` |
| Its own output | `/var/log/schema-init/schema-user-<uid>.log` (root-readable) |

Drive it with `schema-ctl --user`, e.g. `schema-ctl --user status` or `schema-ctl --user restart <svc>`.

**Upgrades keep your services.** `schema-ctl --user reexec [<path>]` swaps the running `schema-user` onto a new binary in place, as `schema-ctl reexec` does for PID 1: same pid, and every service and container keeps running. An RPM upgrade (`dnf upgrade`) does this for every running instance; the Devuan, Void and Artix install scripts do not yet. If the new binary refuses (a broken `.svc`, a dependency cycle), the old one keeps running and the upgrade prints one line asking that user to log out and back in.

- `XDG_RUNTIME_DIR` must be set and be a directory you own, or it exits 1. A second copy for the same user exits 1 with "already running".
- Services start with `HOME`, `USER`, `LOGNAME`, `SHELL`, `PATH`, `XDG_RUNTIME_DIR` and `DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus`, plus `KEY=VALUE` lines from `*.conf` in `/usr/lib/environment.d`, `/etc/environment.d` and `$XDG_CONFIG_HOME/environment.d`, in that order (later wins). `$VAR` and `${VAR}` are expanded; nothing else is. The environment `schema-user` itself was started with is not passed on, so `WAYLAND_DISPLAY` and `DISPLAY` never leak in.
- Run by hand, it gives each service its own cgroup only if the cgroup it was started in was delegated to you (you can write its `cgroup.procs` and create directories in it). It moves itself into `init.scope` there. Otherwise it says so once and runs without per-service cgroups.
- Without a delegated cgroup, `notify=` (and so `watchdog_sec=`) and `ready_bus_name=` cannot attribute a message to a service and fall back to `ready_path`/`stable_secs`, and a `pid_file=` service is excised. Started by logind, it has the delegation unless setting it up failed (logged in schema-logind.log).
- It is a child subreaper: a service's double-forked daemon stays its child. On SIGTERM or SIGINT it stops services in reverse dependency order, kills anything still reparented to it, and exits 0.
- `wait_socket=<path>` in a `.svc` holds a service until a connection to that `AF_UNIX` socket succeeds (a socket file left by a dead listener does not count). Point session services at `$XDG_RUNTIME_DIR/bus` to start them once the session bus is up; `schema-ctl --user status` shows `waiting=<path>` meanwhile.

---

## Crashes

Fedora's initrd points `kernel.core_pattern` at `systemd-coredump`, which hands each core to a socket-activated `systemd-coredump.socket` that does not exist under schema-init, so every crash is logged as "Failed to connect to coredump service" and the core is thrown away. At boot PID 1 replaces **that** pattern, or the kernel's default `core` when the initrd sets none, with `schema-coredump` (apport, abrt or a pattern you set by hand is left alone), then raises its soft `RLIMIT_CORE` to the hard limit so services inherit a limit the helper can honour.

Each crash gets a record in `/var/lib/schema-coredump/` (root-only, `0700`): `core.<comm>.<uid>.<time>.<pid>.meta` with the pid, signal, exe, command line, cgroup and schema-init service, and beside it a zstd core unless something says not to:

| RESULT | meaning |
|---|---|
| `stored` | core kept |
| `rlimit` | the process ran with `RLIMIT_CORE` below 4 KiB; it opted out |
| `rate-limited` | the same program already left a core in the last 60 s (crash loop) |
| `no-space` | the filesystem is within 10% of full |
| `truncated` | the core hit a cap: `RLIMIT_CORE`, 2 GiB uncompressed, or the space budget |

Old cores are removed oldest-first once they total 4 GiB; 200 records are kept. One line per crash goes to syslog (`/var/log/schema-init/journal.log`).

```sh
sudo schema-coredump --list
sudo zstd -dc /var/lib/schema-coredump/core.foo.….zst > core && gdb /usr/bin/foo core
```

If something re-applies `sysctl.d` after boot (a `sysctl --system` service), it puts systemd-coredump back; run `schema-coredump --take-pattern` after it.

---

## Logs

**Init log** — schema-init writes spawn/promote/death events to stdout, which the kernel connects to the console at boot. To persist:

```sh
exec /sbin/schema-init >/var/log/schema-init.log 2>&1
```

**Per-service logs** — each service's stdout and stderr are captured automatically to:

```
/var/log/schema-init/<name>.log        # preferred (persists across boots)
/run/log/schema-init/<name>.log        # fallback when /var is not writable (tmpfs, per-boot)
```

To read them while the system is running:

```sh
tail -f /var/log/schema-init/dbus.log
tail -f /var/log/schema-init/network-manager.log
```

There is no journal daemon. Logs are plain text, always.

**Rotation** — `config/schema-init.logrotate` is installed to `/etc/logrotate.d/schema-init` (daily, or sooner at 100 MB, keeping 4 compressed generations). It covers `/var/log/schema-init/*.log` and the KDE deploy's `/var/log/sddm-schema.log`, which `sddm-logged` writes under `set -x`. It uses **`copytruncate`, and that is not optional**:

- A service's log fd is opened in the child before `exec` (`src/service.c:321`) and held for the whole life of the process. Renaming the file would leave every running service appending to the old inode — the new file would stay empty until the service restarted.
- `SIGHUP` to PID 1 means **reload configuration** (`src/init.c:1312`), not "reopen logs". A `postrotate kill -HUP 1` would silently trigger a config reload instead of rotating.
- Every writer uses `O_APPEND` (`src/service.c:321`, `src/schema-journal-sink.c:344`), which is what makes truncation safe: writes resume at offset 0 instead of leaving a sparse hole at the old offset.

**It is scheduled out of the box.** There is no cron and no `logrotate.timer` here, so rotation runs as an ordinary wall-clock timer, `logrotate.svc`:

```ini
name=logrotate
exec=/usr/sbin/logrotate
args=/etc/logrotate.conf
condition=path_exists:/usr/sbin/logrotate
needs_root=1
on_calendar=00:10
persistent=1
```

How it gets there depends on the install path:

- **ISO install, or `schema-migrate --deploy` / the wizard** — Fedora enables `logrotate.timer`, and the importer translates every enabled unit, so `/etc/schema-init/services/logrotate.svc` is written for you.
- **`make install` from a clone** — installs `services/logrotate.svc` into `/etc/schema-init/services/` unless one is already there. A staged install (`DESTDIR` set, as in the RPM build) leaves `/etc/schema-init/services/` alone.

If logrotate isn't installed, the condition skips the timer instead of failing it.

`persistent=1` matters here: a box that is powered off at 00:10 would otherwise skip that day's rotation entirely and only catch up the next night.

Remove that file (or never have one) and the config sits inert and logs grow unbounded. `maxsize 100M` is not a safety net on its own — it is only consulted when logrotate actually runs.

**`journalctl` shim (optional Track B)** — software and post-install scripts that shell out to `journalctl -u <svc>` would fail with no journald present. `scripts/journalctl` is a drop-in interceptor: install it to `/usr/local/bin/journalctl` and it serves the matching `*.log` from the directories above, swallows unknown flags, supports `-o json`, and always exits 0 so a caller piping it to `jq`/`awk` never hard-crashes. It does **not** read a binary journal — there isn't one.
