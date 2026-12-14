# Threat model

What schema-init defends, against whom, where the trust boundaries are, and what
holds them. First written against master `1431e6f` (2026-11-25); brought up to
date with master `b6d18d3` (2026-11-30): the systemctl shim's template-instance
runner, `stdout=`/`stderr=` files and `dir_owner=`, and the release artifacts.
When a boundary below changes, this file changes in the same PR (see the
checklist at the end).

schema-init is PID 1 and also replaces logind, udev and the D-Bus broker. A bug in
any of them can hand out root, a device, or the power button. Its users are
desktops and small servers; none of it is meant to face the network.

## Assets

1. **Root on the box**: code execution as uid 0, or with capabilities.
2. **Devices**: input (keyloggers), DRM/GPU, sound, cameras and USB, which logind
   and udev grant to the active session.
3. **Power and session control**: reboot, poweroff, session lock/unlock, linger,
   and hostname/time/locale setters. (There is no suspend or hibernate:
   `CanSuspend` answers `na`, by design.)
4. **Service integrity**: which services run, how, as whom and with what sandbox,
   and that a service can't be killed, frozen or impersonated by someone else.
5. **The next boot**: that what verify says about the next boot holds, and that a
   bad deploy falls back to a snapshot (the boot-success guard).
6. **Availability of PID 1**: a hung or crashed PID 1 is a hung or panicked box.

## Attackers

| | Starts with | Typical example |
|---|---|---|
| **A1** | a local unprivileged account, logged in (not necessarily at the console) | an ssh user; a second desktop user |
| **A2** | code running as a service's user, or as root with a reduced capability set | a compromised daemon; a buggy service |
| **A3** | a lingering user with no session | background jobs left behind after logout |
| **A4** | a crafted **boot entry or root filesystem** that verify is asked to inspect | a snapshot entry, or a foreign root on another disk |
| **A5** | a crafted **unit file** in any installed package | a systemd unit from a third-party RPM: when its scriptlet enables or presets it, the file trigger imports it as root with no admin step; a template unit's commands, which the systemctl shim runs as root when a scriptlet starts an instance of it |
| **A6** | physical access to the console | out of scope beyond the session rules below |
| **A7** | a **pull request**, or a compromised download path | a contributor's PR code in CI; a mirror or CDN serving other bytes for a release or the ISO's Fedora base |

Out of scope: an attacker who already has root and holds no boundary the project
claims; the network (nothing here listens, see below); bugs in the software
schema-init launches; the kernel.

## Components and trust boundaries

| Component | Runs as | Untrusted input | Channel |
|---|---|---|---|
| PID 1 (`src/init.c`, `src/engine.c`, `src/service.c`) | root | control commands (A1 in group `schema`, A2); notify messages and passed fds (any local user) | `/run/schema-init.sock`, root:schema 0660 when a `schema` group exists, else 0600; `/run/schema-init/notify` 0666 datagram, `SO_PASSCRED`; `/dev/shm/schema-init` 0644 (read-only export) |
| PID 1's `.svc` loader | root | `.svc` files and drop-ins | the filesystem: each file must be root-owned and not group/world-writable, or it is refused |
| `schema-ctl verify` → `src/verify_root.c` | root | another root filesystem (A4): the kernel mounts it; its `init=` runs; its `--check` report is parsed | mount; the #590 sandbox; the report pipe |
| `schema-logind.py` (login1, ConsoleKit, hostname1, timedate1, locale1) | root | D-Bus method calls (A1, A2, A3) | the system bus |
| `schema-systemd1.py` (org.freedesktop.systemd1 bridge) | root | D-Bus method calls (A1, A2), including `AttachProcessesToUnit` | the system bus; `/run/systemd/private` 0600 (root only, no polkit) |
| `schema-dbus` (bus broker) | root | every message from every peer (A1, A2, A3); activation requests by bus name | `/run/dbus/system_bus_socket` 0777; policy decides who may send what |
| `schema-journal-sink` | root | log lines and passed fds from any local user (A1, A2) | `/dev/log`, `/run/systemd/journal/socket` and `stdout`, all 0666 |
| `schema-recorder` | root | every process's `/proc` strings; coredump records | its socket is 0600; it publishes a 0644 shm |
| `schema-udev` | root | kernel uevents; rules files | netlink group 1, sender pid 0 only (`src/schema-udev.c:59`); rules from root-owned dirs |
| `schema-coredump` | root, as `core_pattern` pipe | a crashing process's `/proc/<pid>/comm`, `exe`, `cmdline` and `cgroup` (A1, A2); the core itself is streamed into zstd unparsed | the kernel pipe |
| `schema-user` | the user | that user's own `.svc` files | `$XDG_RUNTIME_DIR/schema-user/services` |
| systemctl shim, template-instance runner (`include/systemctl_shim.h` `inst_*`) | root: whoever runs `systemctl start/restart foo@bar` (in practice package scriptlets, e.g. `95-akmodsposttrans.install`); a non-root caller can't take the instance lock in `/run/schema-init/instances`, so nothing runs (pointing the test hooks at its own directories, it runs its own template as itself: no privilege) | the template `foo@.service` from `/etc`, `/run`, `/usr/local/lib`, `/usr/lib` `systemd/system` (A5), and the units its `Wants=` names | files on disk; state and locks in `/run/schema-init/instances` (root 0755, locks 0600) |
| `schema-import` | root: run by an admin, **and by RPM file triggers** whenever any package installs a unit (drains the enable/preset queue) or a D-Bus service file (bus overrides); once per box, `--enabled` at upgrade | systemd unit files and D-Bus `.service` files (A5) | files on disk |
| passwordless sudo grants | root | argv to `schema-flip-apply` (ISO, the login user, 20 subcommands) and `schema-migrate` (`%wheel`, 10 flags), plus the state they read | `/etc/sudoers.d/schema-flip`, `/etc/sudoers.d/schema-wizard` |
| socket activation (`listen=`) | root binds, hands off | none read by PID 1 | the admin chooses the port; the fd goes to the service unread |

**No network listeners.** PID 1, logind, udev and the broker open no INET socket
of their own: the `AF_INET` sockets in `src/ns.c` and `src/schema-udev.c` are interface
ioctl handles. `listen=` binds what the admin configured and passes it on.

## Threats and what holds them

### PID 1 control socket (A1, A2)

- **Who may connect:** root:schema 0660 when a `schema` group exists, else root
  only (0600). The uid comes from `SO_PEERCRED`, never from the message.
- **Who may change things:** root (and PID 1's own euid) run every verb; members
  of `schema` get read-only verbs only (`src/engine.c` peer check before `ctl_cmd`).
- **Freezing the supervisor:** a client that asks for output and never reads it
  used to block PID 1 on a full send buffer. Each reply is now built in a buffer
  and sent with `MSG_DONTWAIT`, with a 250 ms deadline per command line, so PID 1
  never waits on a client that doesn't read (#479).
- **Residual:** anyone in `schema` can read every service's state and command
  line. And **every** local user can read service names, states and pids from
  PID 1's `/dev/shm/schema-init` export (0644). Treat the service list as public
  on the box.

### Notify socket (any local user)

- **Impersonating a service:** the sender's pid from `SCM_CREDENTIALS` must
  resolve to a service's main pid or cgroup (`MAINPID=` checks the cgroup). A
  message without credentials is dropped.
- **Passed fds:** anyone may send fds. PID 1 never `close()`s one on its own
  thread. A FUSE fd whose release blocks would otherwise hang PID 1 forever. A
  bounded set of closer children does the close (#390, #393, #394), and reads
  pause when too many are parked.
- **FDSTORE:** only from the service itself, capped per service and in total.
- **Residual:** the socket is a cheap way to make PID 1 do a little work per
  datagram; there is no per-uid rate limit.

### `.svc` files and the loader (A2, A5)

- **Trust, per file:** a `.svc` must be a regular file owned by root (or the
  supervisor's euid) and not group- or world-writable
  (`service_open_trusted`). Otherwise `REFUSED`. A `.svc` symlink is followed
  (no `O_NOFOLLOW`), and only the target's owner and mode decide.
- **Trust, per directory:** a service directory, or a parent, that someone
  other than root could write gets a WARN and still loads; only `schema-ctl
  reload` is refused there (`src/service.c` `services_load`). `dir_trusted` is a
  different check: it governs symlinks PID 1 meets while creating state, runtime
  and listen directories for a service.
- **Sandbox loss on import:** `schema-import` maps systemd sandboxing it
  understands and **warns** about what it drops (`RemoveIPC=`,
  `RestrictAddressFamilies=` and others; the list is
  `_UNENFORCED` in `schema-import.py`). An explicit `RestrictSUIDSGID=` maps to
  `restrict_suid_sgid=1`. `CapabilityBoundingSet=` maps to `bounding_caps=`.
  `DynamicUser=` maps to `dynamic_user=1`, an allocated
  uid (#540), with a warning that the two settings it implies, RemoveIPC and
  RestrictSUIDSGID, are not added. Secrets are no longer copied 0600 → 0644 (#477).
- **`exec=`:** runs through `execv`, with no PATH search. A relative path is
  refused at load, and verify fails the next boot on it. A service already
  running with one is kept through a re-exec or reload, with a warning (#596).
- **`dir_owner=`** (#605): the `*Directory=` trees PID 1 creates and hands to
  another owner are chowned with `O_NOFOLLOW` opens and `AT_SYMLINK_NOFOLLOW`,
  never following a symlink or crossing into another mount (`chown_tree`).
- **Residual, `stdout=`/`stderr=` files** (#613): `file:`, `append:` and
  `truncate:` paths are opened in the child **as root, before the uid drop**,
  following symlinks, with `O_CREAT` and mode 0644, as systemd does. A path
  inside a directory the service's own user can write lets that user point
  root's open (and `truncate:`) at another file. Keep such paths in root-owned
  directories.
- **What the file trigger imports:** not every unit a package ships. The
  `/usr/lib/systemd/system` trigger runs `schema-import` with no arguments,
  which drains `pending.list`: the units the systemctl shim queued when a
  scriptlet ran `systemctl enable` or `preset` on them. Separately, once per box,
  `%post` runs `schema-import --enabled` to translate everything systemd had
  enabled (`enabled-units-imported` marks it done).
- **Unit trust** (#9 of the 11-30 audit): the importer reads a unit, drop-in
  or slice file only if the file it resolves to is regular and it and every
  directory above it are root-owned and writable by no one else, the same rule
  as the template runner and the `.svc` loader. It opens the file without
  following a link at the checked path and checks the fstat matches what the
  walk checked. A unit that fails, or one with a drop-in or sibling `.socket`
  that fails, is refused whole (an `error`, nothing written); a drop-in masked
  by a `/dev/null` link or an empty file is skipped, as systemd skips it. User
  mode (`--user`) reads the user's own files and is unchanged. Under
  `MIGRATE_ROOT` an absolute link still resolves against the running host, not
  the tree (as before this check).
- **Residual:** a package that ships a hostile unit and enables it gets a
  service doing what the unit says, as root, with no admin step, as it would
  under systemd. The importer is a translator, not a vetting tool.

### The systemctl shim's template-instance runner (A5)

schema-import skips templates, so `systemctl start foo@bar.service` has no `.svc`.
Package scriptlets start them anyway (akmods builds kmods for a new kernel with
`systemctl restart akmods@<kver>.service --no-block`), so the shim runs such an
instance itself, as root, as systemd's manager would (#617, #625).

- **What it trusts:** the template file from the four systemd system unit
  directories, in systemd's order. The regular file it resolves to (through any
  symlink) must be root-owned and not group- or world-writable, and so must
  every directory above it, or it is refused (#626). A masked template is
  refused as masked. A
  drop-in or a concrete `foo@bar.service` refuses the unit rather than being
  half-applied.
- **What it runs:** only `Type=oneshot` with `Description`, `Documentation`,
  `After`, `Before`, `Wants`, `Type`, `RemainAfterExit` and
  `ExecStartPre/ExecStart/ExecStartPost`. Anything else, `User=` and every
  sandboxing key included, refuses the unit. Exec lines must name an absolute
  path. `$VAR`, unknown specifiers and escapes, and the `+ ! @ :` prefixes are
  refused rather than approximated. Commands run as root with all capabilities
  (what systemd does for a unit with no `User=`), a clean environment (`PATH`,
  `LANG`), cwd `/`, stdin `/dev/null`, output to a 0640 root log.
- **`Wants=`:** starts other units as `systemctl start` would: another
  template instance by this same runner (the same checks), a unit with a `.svc`
  through PID 1's control socket, anything else not at all. Followed four deep.
- **`stop`:** signals only the process group named in the job's pid file,
  which root writes in a root-owned directory and removes **before** reaping the
  child, so the pid can't be reused under it. SIGTERM, SIGKILL after 90 s.
- **Environment:** `SCHEMA_UNIT_ROOT`, `SCHEMA_INSTANCE_RUN_DIR`,
  `SCHEMA_INSTANCE_LOG`, `SCHEMA_INSTANCE_STOP_SEC` (and `SCHEMA_CTL`, as before)
  are test hooks honoured in production: the shim trusts root's environment.
  `sudo` resets it by default.
- **Residual:** a package's template unit gets its commands run as root with no
  admin step, when a scriptlet asks. The package's scriptlets already run as
  root, so this is no new privilege, and it is what systemd does. A start has no
  timeout (a oneshot's default under systemd too): a hung job holds its instance
  until `stop` or reboot.

### `schema-ctl verify` and the boot entries it inspects (A4)

The boundary normal boot doesn't have: verify inspects entries the operator may
never boot, so their `init=` is untrusted.

- The target's root is mounted read-only in a private mount namespace. The
  target's `init=` runs **sandboxed** (#590): user, mount, pid, net, ipc, uts and
  cgroup namespaces; chroot into the read-only root; uid 1 (host 2147483646, which
  owns nothing) with only `CAP_DAC_OVERRIDE` and `CAP_DAC_READ_SEARCH`, both
  scoped to the user namespace; a private `/dev` with 5 nodes; `/proc` with
  `subset=pid`; no_new_privs; caps on file size, process count and address space.
- If the sandbox can't be built, the result is UNRESOLVED; the binary never runs
  any other way.
- A 30 s deadline kills the whole process group, which the sandbox stays in.
- Outside the sandbox, root parses the target's `--check` report, as text with
  bounded size, and `stat`s the `schema-bootok.exec=` path it names, resolved
  inside the target.
- **Residual:** the target can still read anything root can read on its own
  read-only root. That is the point of the inspection, and nothing leaves except
  the report. The kernel's filesystem code mounts a possibly crafted image,
  read-only, with log replay refused. A filesystem driver bug is the kernel's,
  but it is reachable from here.

### schema-logind (A1, A2, A3)

- **Who counts as "the user":** root; for a per-session method, that session's
  own root-written owner uid, even on a background VT, as with real logind;
  otherwise the uid of the active local session from root-written session files (the session on the foreground VT, else the
  single active local one, else nobody). A lingering user with no session (A3)
  is nobody unless the admin opts in with `/etc/schema-init/logind-run-user-authz`
  (#583).
- **State-changing methods fail closed on the same model.** The 15 methods
  gated in #470 (hostname/time/locale setters, Lock/Unlock, ReleaseDevice and
  others) call `authz_check` first. TakeDevice, TakeControl, PowerOff, Reboot
  and ConsoleKit Restart/Stop call `caller_authorized()` directly, the same rule,
  older code, and so does `Seat.SwitchTo`, which changes the active VT.
  `CreateSession` is root only (PAM's uid). `SetUserLinger` has its own
  `linger_allowed()` rule.
- **Ungated because empty today:** timedate1 `SetTime`, `SetNTP`, `SetLocalRTC`;
  `TerminateSession/User/Seat`, `ScheduleShutdown`, `SetWallMessage`, `Inhibit`,
  `Session.SetType`. They do nothing. **Giving any of them a body means adding the
  gate in the same change.**
- **Bus policy:** each extra name (hostname1, timedate1, locale1, ConsoleKit)
  has its own connection, so their blanket `send_destination` allows don't open
  login1's methods at the bus layer (#572).
- **No polkit:** schema-logind decides in the daemon, as above. Anything polkit
  would have allowed to a non-session uid is denied.
- **Residual:** the active local session's uid has what real logind gives it:
  devices and the power button. A process running as that uid has them too. A
  second user's background session can use its own session's TakeDevice,
  TakeControl and Lock without being in front, as with real logind.

### schema-systemd1 bridge (A1, A2)

- `AttachProcessesToUnit` writes pids into cgroups as root for non-root callers;
  `attach_validate` lets a caller move only processes wholly its own, into its
  own `user@` unit's slice. The 0600 private socket (`/run/systemd/private`) is
  root's by its file mode and skips polkit.
- Unit-changing methods (Start/Stop/Restart/Reload…Unit and friends) are allowed
  to root. For any other caller the bridge asks polkit's `CheckAuthorization`,
  as systemd does inside its daemon, because the stock bus policy lets anyone
  send them. Any error asking (no uid, polkit unavailable or timing out) is a
  refusal (#469). Interactive authentication only when the client asked for it.
- **Residual:** whatever the box's polkit rules allow, the bridge allows.

### schema-dbus broker (A1, A2, A3)

- **Malformed messages:** validated before forwarding, and header field types
  enforced (#179). Fuzzed in CI on every PR (#318, `tests/fuzz`).
- **Resource pinning:** pre-auth floods and match rules (#180), per-connection
  inbound buffering (#472), and 512 names per connection (ac11c28) are capped.
  A match rule is at most 1024 bytes (dbus-daemon's limit), for AddMatch and
  BecomeMonitor alike. The memory a connection's rules retain is accounted
  (raw and parsed copies plus allocation overhead) and reported by
  `org.freedesktop.DBus.Debug.Stats` (`GetStats`, `GetConnectionStats`; root or
  the bus owner only). That retained size is capped in aggregate: 16 MiB per
  uid across all its connections, and a 64 MiB ceiling shared by unprivileged
  (login and subordinate) uids. The 64 MiB is not a broker-wide bound: root is
  exempt and uncounted, and system accounts (uid < 1000) keep the per-uid cap
  but stay out of the shared total, so other uids filling it cannot starve
  polkitd, colord or avahi. AddMatch or BecomeMonitor past a cap is
  answered `LimitsExceeded` before the rules are stored (BecomeMonitor sums its
  rules' cost before building any), and the connection stays up;
  RemoveMatch and disconnect give the bytes back, and rules inherited across a
  re-exec are charged, never dropped. Sized from Debug.Stats on a KDE desktop
  (largest per-uid peak 1.25 MB over 3 days); before it one uid could pin
  ~320 MB of retained rules (256 conns × 512 rules × 1 KB).
- **Subordinate uids:** every per-uid limit (connections, match memory, pending
  replies) is per *accounting principal*. A uid in one owner's `/etc/subuid`
  range (a rootless container) is charged to that owner, so a 65536-uid range
  buys one user's allowance, not 65536. Only accounting moves: authorization,
  policy, `GetConnectionCredentials` and the root exemption keep the
  authenticated uid. A connection is in the shared total if either its
  authenticated uid or its principal is unprivileged, so a range reaching
  below uid 1000 can't take an owner's uids outside the ceiling. The
  principal is pinned when the connection is made and carried across a re-exec,
  so editing the file later never moves an existing connection's charge. A uid
  that is a real account stays its own principal even inside a range (a range
  says what newuidmap may grant, not who runs a process). Ranges owned by root,
  or by a name that doesn't resolve (podman's `containers` entry for rootful
  `--userns=auto`), aren't folded: no unprivileged user can be granted those
  uids. A uid in ranges of two different owners (root and unresolved names
  count as owners) goes to one shared "ambiguous" principal, so an unclear
  mapping only ever yields less allowance and never charges one owner for
  another's containers. Owner names are resolved at connect for the matching
  ranges only, never cached, so a user re-created with a new uid is charged to
  the new one. The file is trusted only as a regular file owned by root and
  not group/other-writable. The mapping keeps the last known good one, with
  a conservative fallback (not fail-closed in every case; see the gaps
  below): only a file that is genuinely absent (ENOENT) drops it. A stat, open or read that fails (fds,
  memory) keeps the last good mapping and is retried on the next connect
  (not logged: it would be per connect). An untrusted replacement keeps the
  last good mapping and is logged once per change. With no good mapping to
  keep (first load, or after a re-exec, which doesn't carry the table), an
  untrusted file's ranges are still used, but every uid in them goes to the
  ambiguous principal, so pressure on the broker or a bad edit never gives
  subordinate uids budgets of their own. The file is never opened unless it
  is a regular file, and is opened non-blocking, so a FIFO can't hang the
  broker. A trusted file truncated and rewritten in place is read as it
  stands at that moment; shadow's tools replace it by rename. Across a downgrade (new broker →
  pre-principal broker → new broker) the older broker drops the snapshot
  trailer, so the returning broker resolves each connection afresh against
  the file as it is then: a charge moves only if the file was edited in
  between. `Debug.Stats` `GetStats` reports `Users`
  by principal, so a refused subordinate uid's usage shows under its owner.
  Known gaps: only
  `/etc/subuid` is read, so subid ranges served by NSS (sssd) still count
  separately. With no good mapping to keep, a file that can't be read at all
  (an open or read failure, or not a regular file) gives no ranges, so until a
  read succeeds each subordinate uid is its own principal; a connection made
  in that window keeps that charge for its life. It is still inside the
  shared unprivileged ceiling. A tool that rewrites the file in place, not by
  rename, can be read part-written: the partial file is trusted, and
  connections made before the finished write is picked up (its size or mtime
  changes it on the next connect) keep the charge it gave them. Within one principal the quota is shared by its connections, so
  one leaking process can starve its siblings of the same uid; that uid already
  controls them, so it is not a boundary. Pending replies are capped at 512 per connection and
  8192 per uid; a call over the cap is answered `LimitsExceeded` and not
  delivered (root has no per-uid cap, since the callee decides when a call
  ends). Calls held while a service starts are capped at 512 / 16 MB per
  connection. Unanswered calls are also reaped after 120 s. The reply table holds
  only live entries, so its scans cost what is pending, not what ever was.
- **Policy:** the dbus-daemon policy files decide who may send what. CI checks
  the broker's matcher against a synthetic policy with verdicts from an
  independent oracle (`tests/fixtures/dbus`). The real-corpus comparison, `make
  verify-dbus-conformance`, runs locally only.
- **Activation:** any peer the policy lets send to an activatable name makes
  the broker (or PID 1) start that service. That is D-Bus semantics; the input
  is the bus name.
- **Passed fds:** received close-on-exec, and both of the broker's exec paths
  (activated services, the policy-reload helper) close everything but stdio, so
  no client's fds reach another process except as message payload. A call held
  while its service starts keeps its own duplicates of its fds (#627). A
  connection that sends more fds than the broker can account for is dropped. Bodies of fd
  messages stay opaque to the broker; their header signature is validated.
- **Residual:** a policy file that allows too much is honoured as written.

### schema-udev (A1, A2)

- Only kernel uevents (netlink group 1, sender pid 0). Group 2 (libudev
  broadcasts, which any root process can send) is never read.
- Rules come from fixed paths in `/etc` and `/usr`. `RUN` actions run as root,
  as with systemd-udevd. **There is no owner/mode check on rules files** like
  the `.svc` loader's; it holds because those directories are root-owned.
- Device ACLs (`uaccess`) go only to the active uid on seat0, as schema-logind
  records it (`uaccess_active_uid`), and are cleared when that changes.

### schema-coredump (A1, A2)

- The core image is streamed into zstd unparsed, into a 0700 root directory,
  with stale temporary files swept.
- As root it reads the crashing process's `/proc/<pid>/comm`, `exe`, `cmdline`
  and `cgroup`, all strings the crasher controls. They are cleaned and written
  to the `.meta` file, syslog and the recorder socket.
- **Residual:** attacker-controlled strings travel through root into three
  sinks. Greg's 11-04 audit left coredump unaudited, so it's on the external
  audit list.

### schema-journal-sink (A1, A2)

- It owns `/dev/log`, `/run/systemd/journal/socket` and `stdout`, all 0666, so
  any local user can send it log lines and fds. Passed fds are read only when
  they are sealed memfds or on tmpfs, then closed through the detached closer.
- **Residual:** log forging and disk fill by any local user, as with journald.
  There is no per-uid rate limit.

### schema-recorder (everyone, read side)

- It runs as root and reads every process's `/proc` strings. Its control socket
  is 0600, but its shm summary is 0644, readable by every local user, like
  `/proc` itself.

### Passwordless sudo grants (A1 in the granted group)

- The ISO's `schema-flip` grant (the login user, `schema-flip-apply`, 20 fixed
  subcommands) and the wizard's `schema-wizard` grant (`%wheel`, `schema-migrate`,
  10 fixed flags) name exact commands, not wildcards (#478).
- **Residual:** each listed subcommand is a root action anyone in that group can
  trigger without a password. A bug in how those programs read their argv or
  state is root for that group.

### Release artifacts (A7)

- **What a release carries and how it is checked:** `docs/verifying-releases.md`.
  The source tarball and `SHA256SUMS` are attested by `release.yml`, the debs by
  `deb.yml`, and from v0.4.38 the ISO by `iso.yml`, all in GitHub's transparency
  log under this repository's workflow identity. RPMs are signed by COPR.
- **PR code in CI** (#623, #624): every PR builds the ISO in a privileged
  container, so that job holds no `id-token` or `attestations` permission. The
  attestation is a job of its own that runs only for a `v*` tag, on the bytes
  the build kept. A fork's PR gets a read-only token and no OIDC token anyway.
- **Download paths:** the ISO's Fedora netinst base is pinned by SHA-256 in
  `iso.yml`; a mirror serving other bytes fails the build. `release.yml`
  attaches the ISO the release test installed: one already attached wins, else
  the tag's only green `iso.yml` run whose build job ran once (a re-run would
  be other bytes).
- **Residual:** anyone with write access to the repository can change the
  workflows, and an attestation then vouches for the changed workflow. RPMs,
  the armhf deb and the ISO aren't checked for reproducibility. A `--source-ref`
  is needed to tie an attestation to a tag.

### PID 1 availability (everyone)

- PID 1's umask is forced to 022, because an initrd's systemd hands over umask 0,
  which would leave `/run/schema-init`, `/run/udev` and logs world-writable (#204).
- Re-exec on upgrade validates the new image first and rolls back if it fails
  (`reexec_validate`). CI now proves services survive it (#592).
- A wedged shutdown: console writes no longer block PID 1, and the SIGKILL
  broadcast and remount sweep are ordered so the shutdown log survives.

### The next boot (A4, operator error)

- verify (above) judges the next boot, the normal default and the guard
  fallback before re-exec and `schema-snapshot arm`, which both refuse on
  failure. `reboot`/`poweroff` are gated only from a terminal, and they go ahead
  when the verifier is unavailable, so a box that must go down is never stranded
  (`docs/operations.md`). The desktop's Restart/Shut Down (login1 `Reboot`/`PowerOff`)
  is deliberately ungated: Plasma has ended the session before it calls them. A
  verify FAIL reaches the desktop instead as a schema-doctor notification, from the
  status file every real verify run writes (`schema-doctor-verify.svc`).
- The boot-success guard: real GRUB is tested in CI (#593). `boot_counter=N`
  gives the new entry N−1 boots, and `arm` refuses N below 2 (#594).

## Fixed vulnerabilities and their regression tests

Every boundary fix needs a test that fails without the fix.

| Fix | Boundary | Regression test |
|---|---|---|
| #179 broker validates messages | D-Bus | `tests/test_sdbus_forward.c`, fuzz harnesses |
| #180 broker pre-auth flood, BEGIN without AUTH, match limit | D-Bus | `tests/test_sdbus_auth.c`, `tests/test_sdbus_driver.c` |
| #472 per-connection inbound cap | D-Bus | `tests/test_sdbus_conn.c` |
| #204 PID 1 umask 0 from initrd | PID 1 | `tests/qemu-ci/pid1-boot.sh`: boots through an `rdinit` that sets umask 000 and execs PID 1; a service's new file must be 0644 |
| #390, #393, #394 fd close off PID 1's thread | notify socket | `tests/test_fdclose.c` |
| #469 systemd1 bridge auth (polkit, fail-closed) | D-Bus / systemd1 | `tests/test_systemd1_authz.py` |
| #470 logind setter / lock auth | logind | `tests/test_logind_authz.py` |
| #477 import sandbox loss, secret modes | import | `tests/test_import_units.py` |
| #479 control socket stuck reader, line deadline | control socket | `tests/test_ctl_socket.py` |
| read-only verbs for group `schema` (7ceeaad) | control socket | `tests/test_ctl_gate.c` (the verb allowlist, anchored); `tests/qemu-ci/pid1-boot.sh`: the socket is 0660 root:schema, a uid-1000 member of `schema` runs `status` and is refused `stop` |
| broker per-uid connection cap | D-Bus | `tests/test_dbus_conn_cap.py`: the live broker keeps 256 connections from one uid, closes the 257th, frees a slot on close; as root (a CI step), the same for an ordinary uid, then 256 distinct subordinate uids of one owner are kept, the next one and the owner itself are closed, an unmapped uid is kept |
| subordinate uids charged to their owner (accounting principal) | schema-dbus | `tests/test_sdbus_conn.c` `test_subuid_principal` (ranges, boundaries, multiple ranges, overlap → ambiguous incl. root or unresolved names, unresolved owner and root's range not folded, a name and its own number, real account, malformed lines, untrusted or unreadable file keeps the last good mapping, untrusted with none goes ambiguous, FIFO never opened, ENOTDIR keeps it, absent file drops it, a failed first read retried, pinned across a file edit), `Debug.Stats` Users by principal, `tests/test_sdbus_driver.c` `test_match_quota` (subuids share the owner's match allowance, owner refused too, shared total when either identity is unprivileged, ambiguous shared, root exempt), `tests/test_sdbus_route.c` (pending-reply cap by principal, root exempt), `tests/test_sdbus_state.c` (principals carried across a restart, replies re-keyed, trailer-less snapshot resolved afresh, truncated trailer rejected); each check fails with its fix reverted |
| #572 logind extra-name bus policy | logind / D-Bus | `tests/test_logind_authz.py` |
| #583 lingering-user authz opt-in | logind | `tests/test_logind_authz.py` (`linger_case`) |
| #590 verify sandbox | verify | `sudo make verify-sandbox-live` (18 hostile probes and an unbuildable-sandbox case), CI job `verify-sandbox` |
| #625 template runner: `stop` ends a running job (SIGTERM/SIGKILL its group, no re-mark active), Ctrl-C doesn't leave it running unlocked, a stale stop mark can't wedge the instance | systemctl shim | `tests/test_systemctl_shim.c` `test_instance_wants_stop`; each case checked to fail with its fix reverted |
| #626 template (resolved through symlinks) and every directory above it must be root-owned and not writable by others | systemctl shim | `tests/test_systemctl_shim.c` `test_instance_wants_stop`: a 0666 template, a 0777 directory, and a symlink into a 0777 directory are refused |
| #627 a call held for activation keeps its own fds (it kept numbers the broker had closed, so the service could get another client's socket and the broker closed that client's connection); client fds are CLOEXEC and never reach an activated service; fds the broker cannot account for drop the connection; fd messages' signatures are validated, monitors included | schema-dbus | `tests/test_dbus_activation_fds.py` (live broker), `tests/test_sdbus_activate.c` `test_hold_fds`, `tests/test_sdbus_forward.c`; each fix checked to fail with it reverted (receive CLOEXEC and the exec-side close cover each other) |
| pending-reply cap (512/conn, 8192/uid, root exempt from per-uid), held-activation cap (512 / 16 MB per conn), 1024-byte match rules and the match-memory quota (16 MiB/uid, 64 MiB non-root total) (Charles deep pass #2, #3) | schema-dbus | `tests/test_dbus_limits.py` (live broker: call 513 with 512 unanswered gets LimitsExceeded, a reply frees a slot, held call 513 and StartServiceByName refused, AddMatch / BecomeMonitor refuse a 1025-byte rule; one uid's 14 connections stop at the quota, a new same-uid connection and BecomeMonitor are refused and stay connected, RemoveMatch / disconnect refund), `tests/test_dbus_fdstore_restart.py` `test_restart_keeps_match_quota` (inherited rules charged after a re-exec), `tests/test_sdbus_driver.c` `test_match_quota` (per-uid and broker-wide ceilings, root exempt, system uids outside the total, malformed rule reported before quota, refused add leaves accounting unchanged, duplicates, overflow, restored set over the cap), `tests/test_sdbus_reply.c` (caps, root exemption, compaction), `tests/test_sdbus_activate.c` `test_hold_cap`, `tests/test_sdbus_route.c`, `tests/test_sdbus_driver.c`; each check fails with its fix reverted |
| #624 ISO attestation outside the privileged PR build | CI | none automated; checked by dispatch run 46483046804 (`gh attestation verify` passes, a fake ISO fails) |

The three added in #600 were each checked to fail with their fix removed. `test_ctl_gate.c`
covers only the allowlist; the engine calling it is covered by the QEMU boot, so a run without
KVM doesn't see that half. `test_dbus_conn_cap.py` skips as root (root is exempt from the cap);
CI runs it as an unprivileged user.

## Checklist for a change to privileged code

For any change to PID 1, schema-logind, schema-systemd1, schema-dbus,
schema-udev, schema-coredump, verify, the systemctl shim, the release workflows,
or anything else running as root on another party's input:

1. **Name the boundary.** Which row of the components table does this touch?
   Who is on the other side (A1–A7)?
2. **Identity from the kernel only:** `SO_PEERCRED`, `SCM_CREDENTIALS`, D-Bus
   `GetConnectionUnixUser`, cgroups. Never a uid, pid or name from the message.
3. **Fail closed.** An error or an unknown caller is a denial, and an unknown
   input is a refusal or UNRESOLVED, never a fallback to the unprotected path.
4. **No blocking on the other side.** PID 1 never does a blocking read, write or
   `close()` on an fd an unprivileged party controls. Bounded buffers, timeouts,
   `MSG_DONTWAIT`.
5. **Bounded resources per peer:** memory, fds, names, children.
6. **Files:** created with explicit modes, never through a symlink in a
   directory someone else can write, and read only if root-owned and not
   group/world-writable where trust depends on it.
7. **Test the attack, not only the feature:** a regression test that fails
   without the fix, added to the table above.
8. **Update this file** in the same PR when a boundary, an attacker or a
   residual changes.
9. **Keep exploit detail out of public PR text** until the fix is released
   (see SECURITY.md).

## For the external audit

When it happens, start with the components that are most exposed and least
covered by tests:

1. schema-dbus broker: message parsing, policy matching, resource limits.
2. schema-logind: the authz model and the session-file trust.
3. The notify socket and fd handling in PID 1.
4. `src/verify_root.c`: mount handling and the sandbox.
5. schema-coredump and schema-journal-sink: root reading strings and fds that
   any local user controls.
6. Privileged exec paths: service spawn (user/caps/namespaces/seccomp/Landlock
   setup in `src/service.c`, `src/caps.c`, `src/ns.c`, `src/seccomp.c`, `src/landlock.c`).
7. The passwordless sudo targets (`schema-flip-apply`, `schema-migrate`) and
   schema-import as run by RPM file triggers.
8. The systemctl shim's template-instance runner: Exec-line parsing
   (`inst_parse_exec`), its locks, pid and stop files, and `Wants=` recursion.
