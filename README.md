<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="assets/schema-init-logo-light.svg">
    <img src="assets/schema-init-logo.svg" width="480" alt="schema-init by airzdown">
  </picture>
</p>

<h1 align="center">Own the layer that runs your machine.</h1>

<p align="center">
  A small Linux init system you can read end to end.<br>
  One static binary runs as PID 1, starts your services and watches them on a single thread.
</p>

<p align="center">
  <a href="#try-it">Try it in a VM</a> ·
  <a href="https://github.com/ajax80/schema-init/releases/latest">Latest release</a> ·
  <a href="https://cdn.jsdelivr.net/gh/ajax80/schema-init@8a875803a793cf42811e838a951389838af49ac2/assets/schema-init-trailer.mp4">30-second trailer</a> ·
  <a href="#documentation">Documentation</a>
</p>

<p align="center">
  <a href="https://github.com/ajax80/schema-init/actions/workflows/ci.yml"><img alt="ci" src="https://github.com/ajax80/schema-init/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/ajax80/schema-init/releases/latest"><img alt="release" src="https://img.shields.io/github/v/release/ajax80/schema-init"></a>
  <a href="LICENSE"><img alt="license: AGPL-3.0-or-later" src="https://img.shields.io/badge/license-AGPL--3.0--or--later-blue"></a>
</p>

You can boot with schema-init and choose which other parts of the system to replace. Device management, login sessions, D-Bus and journal collection are separate programs. Each service has a plain-text `.svc` file that describes how to start it and what to do if it fails.

> **Before you install** — Start with a VM or a personal test machine. `schema-dbus` and `schema-logind` control access to sensitive resources and have had no independent security review. Avoid deploying them on shared machines. [Known limitations](#known-limitations)

## What changed on a 2017 laptop?

On an HP laptop with a Celeron N4000, 4 GB of RAM and a 5400 rpm hard drive, we measured the same Fedora 44 KDE installation before and after migration.

| Median of three boots | Stock Fedora | schema-init | Difference |
|---|---:|---:|---:|
| Time to draw the desktop | 98.6 s | 71.1 s | **27.5 s sooner** |
| RAM in use at idle | 1,872 MB | 1,433 MB | **439 MB less** |
| Running processes | 239 | 207 | **32 fewer** |

These are whole-system results for one laptop. In separate measurements, PID 1 itself used **1.2 MB RSS** on a minimal boot and **3.3–4.0 MB** on a KDE desktop running 47 services.

[Benchmark methods and raw data](docs/benchmarks.md#fedora-44-kde-converted-in-place-stock-vs-migrated) · [PID 1 measurements](docs/benchmarks.md#pid-1-rss--every-measurement) · [Compare init systems](docs/compared.md)

## The rail

Watch the boot unfold on a text console. Each service gets a line and a colour showing its state. The finish line counts the results.

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/images/rail-vt.png">
  <img src="docs/images/rail-vt.webp" alt="Fedora 45 console recording showing schema-init starting services, then stopping them during shutdown.">
</picture>

Still seeing your distribution's splash at startup? `sudo schema-rail show` swaps it for the rail, `sudo schema-rail splash` brings it back.

[Console setup](docs/operations.md#the-rail-on-the-console) · [Watch the boot and shutdown rail](https://cdn.jsdelivr.net/gh/ajax80/schema-init@66475ecb6efe31f2d16b4cc506b0ea1b43140fbf/assets/schema-init-rail.mp4) (25 s · Fedora 45 VM · still stretches shortened)

## Try it

**Start in a virtual machine with an empty virtual disk.** Download the Fedora 44 installer ISO from the [latest release](https://github.com/ajax80/schema-init/releases/latest), [verify the download](docs/verifying-releases.md), then boot the VM from the ISO. The installer writes to the disk you select. On real hardware, your existing boot entries stay in the GRUB menu, and you can back out with one reboot at every step.

**Or try it live first.** The live ISOs boot a full desktop without touching your disk:

| Live ISO | Mirror | SHA-256 |
|---|---|---|
| [Fedora 45 KDE](https://archive.org/details/schema-init-live-fedora45-95611e7d) (3.5 GiB) | [SourceForge](https://sourceforge.net/projects/schema-init/files/Fedora-KDE-Desktop-Live-45.schema.95611e7d.x86_64.iso/download) | `4e93665799024e57035f5a87aeca99a44775e761b9396c6e97de8fce3c2b20a0` |
| [Fedora 44 KDE](https://archive.org/details/schema-init-live-fedora44-95611e7d) (3.4 GiB) | [SourceForge](https://sourceforge.net/projects/schema-init/files/Fedora-KDE-Desktop-Live-44.schema.95611e7d.x86_64.iso/download) | `e0b2a7cd258837ea68f355e1d7e5cb121471ca3ddaaf9b518d4696a8a7153659` |

The live session already runs schema-init as PID 1, and so does the system you install from it. Stock systemd stays in the boot menu as a fallback.

**Legacy BIOS machines** can boot and install these ISOs, but so far the installed system has only been started in a BIOS VM. `schema-upgrade release` [does not support BIOS yet](docs/release-upgrade.md), so it can't take such a machine to the next Fedora.

> ⚠️ **The installed desktop does not ask for a password at startup.** Under schema-init, Fedora KDE opens straight to your desktop: anyone who can turn the computer on can use it and read your files. Don't put it on a computer that other people can reach, or a laptop you carry around. [Details](docs/install.md#no-password-at-startup).

Prefer to build it yourself? [Build, test and boot from source in a VM](docs/install.md#build-from-source-any-distro).

<details>
<summary><strong>Install on hardware</strong> · Fedora, Raspberry Pi, Devuan, Void, Artix and other distributions</summary>

| You want to… | Do this | What it touches |
|---|---|---|
| Put it on a spare machine | [Install from the ISO](docs/install.md#fresh-install--the-installer-iso) | The disk you pick in the installer |
| Convert your Fedora KDE install | [COPR + `schema-migrate`](docs/install.md#convert-fedora-kde-in-place) | Adds a non-default boot entry; one command undoes it |
| Run it on Devuan (no systemd) | [`distros/devuan`](distros/devuan/README.md): `make` + `install.sh`, beside sysvinit | Adds a non-default boot entry; `install.sh --remove` undoes it |
| Run it on Void (no systemd) | [`distros/void`](distros/void/README.md): `make` + `install.sh`, beside runit | Adds a non-default boot entry; `install.sh --remove` undoes it |
| Run it on Artix (no systemd) | [`distros/artix`](distros/artix/README.md): `make` + `install.sh`, beside dinit, s6 or OpenRC | Adds a non-default boot entry; `install.sh --remove` undoes it |
| Run it on a Raspberry Pi | [`distros/raspberry-pi`](distros/raspberry-pi/README.md): apt repo (`armhf`, `arm64`), `schema-pi enable` | Edits `cmdline.txt`; `schema-pi disable` undoes it, boot fallback to systemd |
| Run it on another distro | [`setup.sh` from source](docs/install.md#build-from-source-any-distro) | Adds a non-default boot entry |

On Fedora KDE, [update and reboot before running the migration wizard](docs/install.md#convert-fedora-kde-in-place). The wizard creates a separate boot entry and offers rollback at each stage.

</details>

<details>
<summary><strong>Where it has been run</strong> · hardware, architectures and VM coverage</summary>

| Distro | Architectures | Tested on | Packaged |
|---|---|---|---|
| Fedora 44 and 45 KDE | x86_64 | real hardware: desktops and laptops, the author's daily driver (now on 45) | COPR (stable = releases, dev = master), live ISOs (44, 45), installer ISO (44) |
| Raspberry Pi OS (Debian 13) | armhf (ARMv6, every Pi), arm64 | real hardware: a Pi Zero W (armhf) and a Pi 3 Model B (arm64) | signed apt repo (stable, dev) |
| Devuan | x86_64 | UEFI VMs; LCOS 0.9.3 on a real laptop | from source, `install.sh` |
| Void (glibc, musl) | x86_64 | UEFI VMs (glibc with Xfce, musl headless) | from source, `install.sh` |
| Artix | x86_64 | UEFI VMs, Xfce | from source, `install.sh` |
| Other distributions | x86_64, aarch64 | CI builds and tests only | [Porting guide](docs/porting.md) |

</details>

## How it works

Before starting a service, PID 1 checks its executable, dependencies and available memory. Those checks feed a state machine. A service that starts still has to signal that it's ready, or stay up for 10 seconds, before the supervisor treats it as stable.

```text
NEW_PROCESS
    │  startup checks pass
    ▼
FULL_TRUST ── ready signal, or 10 s up ──► FUNDAMENTAL
    │
    └── one-shot exits successfully ──► PERFECT
```

[Follow the state transitions](docs/how-it-works.md) · [Read the service file reference](docs/svc-reference.md)

### Choose your components

| Task | Program |
|---|---|
| Manage devices and populate `/dev` | `schema-udev` |
| Manage seats, login sessions and power requests | `schema-logind` |
| Run the system and session buses | `schema-dbus` |
| Write journal messages to a plain log file | `schema-journal-sink` |
| Translate supported systemd units into `.svc` files | `schema-import` |
| Answer supported service queries from desktop tools | `schema-systemd1` |
| Supervise personal services and rootless containers | `schema-user` |

[Component guide](docs/components.md) · [Service hardening](docs/svc-reference.md#hardening) · [Rootless Podman and Quadlet](docs/svc-reference.md#rootless-podman--quadlet)

## When something goes wrong

**Before a reboot**, [`schema-ctl verify`](docs/operations.md#before-a-reboot-schema-ctl-verify) checks the boot configuration and recovery path. If the desktop stops responding, the [recovery console](docs/operations.md#recovery-console) gives you another way in.

### Limp mode

A camera stream can fail while the rest of the machine is healthy. Tell the supervisor to try a USB reset first, then fall back to a lower-resolution stream if the next attempt fails.

```ini
name=camera-stream
exec=/usr/bin/camera-stream
card=exec:/usr/bin/camera-reset --usb      # run as root before the next try
card=fallback:camera-stream-lowres         # give up for now, run the degraded service instead
```

The standby stops when the main service gets another try. After five minutes of healthy operation, the recovery sequence resets. `schema-board` shows which service is standing in and which recovery step ran.

### Flight recorder

When the desktop drops you back to a console, every service can still look healthy. The optional [flight recorder](docs/operations.md#flight-recorder) keeps a rolling history of events such as memory pressure, CPU saturation and session exits. With it enabled, run `schema-ctl trace` to see what happened.

## Known limitations

Some optional components require Python 3. The systemd interfaces cover a subset of upstream behaviour. In particular, a background session can retain a device it opened directly while it had access. Check these limits before depending on desktop isolation or importing packaged services.

[Report a vulnerability](SECURITY.md) · [Check unit compatibility](docs/components.md#running-packaged-software)

<details>
<summary><strong>Security reviews, dependencies, syscall filters and session isolation</strong></summary>

- **Internal security reviews.** `schema-dbus` and `schema-logind` sit on the system's authorization boundary — who may own a bus name, who may power off, who gets device access. Here is what has been done:
  - Every change lands test-first with a code-review pass. CI runs the C test suite, again under AddressSanitizer and UndefinedBehaviorSanitizer, and the Python integration suite, plus fuzz harnesses and CodeQL.
  - An AI-assisted security review of the D-Bus and logind daemons (Nov 2026) found and fixed missing polkit gates, unenforced D-Bus receive policy and socket-permission races.
  - A security audit of `schema-import` (Nov 2026) fixed silent sandbox loss, ignored drop-ins and secrets copied world-readable ([#477](https://github.com/ajax80/schema-init/pull/477)).
  - A read-only audit of every C source, the Python daemons' authorization paths, the shim, the importer and CI (Nov 2026; [spec](docs/superpowers/specs/2026-11-12-full-audit-spec.md)) was worked through tier by tier.
  - A second AI model (ChatGPT) reviewed master cold; each claim was checked against the code, and the seven that held up were fixed ([#565](https://github.com/ajax80/schema-init/pull/565)–[#568](https://github.com/ajax80/schema-init/pull/568)).

  That is as far as our own auditing goes. Every review above was done by the author or by AI tools he directed; none is a professional outside security review. Weigh that before running these daemons on a machine other people log into. To report a vulnerability, see [SECURITY.md](SECURITY.md).
- **Parts of it are Python.** PID 1, `schema-ctl`, `schema-udev`, `schema-dbus` and `schema-journal-sink` are C. `schema-logind` (with the `hostname1`/`timedate1`/`locale1` D-Bus surfaces), `schema-systemd1`, `schema-doctor`, `schema-import`, `schema-upgrade` and the migration wizard are Python 3; `schema-logind` and `schema-systemd1` also need dbus-python and PyGObject. If you opt into those, Python is part of your boot, with the memory and start-up cost that brings.
- **systemd compatibility is a translator, not systemd.** There is no unit-file engine. `schema-import` carries the directives listed in [Running packaged software](docs/components.md#running-packaged-software) into native `.svc` keys, and anything it can't carry faithfully is logged and skipped, never half-translated. The `systemctl` shim and the `org.freedesktop.systemd1` D-Bus surface answer the calls packages and desktops actually make; they are not the whole systemd API. Check that what a unit needs is on those lists before relying on it.
- **Syscall filtering is opt-in and new.** `syscall_filter=` and `syscall_deny=` (seccomp, Nov 2026) apply only to services that set them — the host hardening-default switch does not turn them on — and are tested natively on x86_64 and arm64 in CI, not yet on real armhf hardware. `SystemCallArchitectures=` imports as native-only: a filtered service cannot make foreign-arch syscalls, and no other architecture list is honoured.
- **`schema-logind.py` reimplements a subset of `org.freedesktop.login1`.** It models multiple concurrent sessions and seats — a session registry with one object per session, per-seat membership, and active-session tracking — which is enough for a Wayland compositor to take KMS and hand it back on a VT switch (see [Recovery console](docs/operations.md#recovery-console)) and for `uaccess` device ACLs to follow the active session. It is a targeted reimplementation, not the full daemon. It also does not set `KDSKBMODE = K_OFF`, deliberately — if the daemon died while `K_OFF` were set the console keyboard would stay dead, and `K_OFF` would also disable the kernel's `Ctrl+Alt+F<n>` VT switch that is the recovery-console escape hatch — so keystrokes still reach the tty underneath a compositor. They are neutralised rather than blocked: when the session VT is handed to the compositor, echo is turned off and pending input is flushed, and no getty runs on the session VT to read what arrives. Switching between two users' sessions on separate VTs is tested with two users: a 36-case VM suite (fake compositors, injected ioctl and `setfacl` failures, re-exec mid-switch, a switch begun during a re-exec, a VT hung up mid-switch) and a real two-user Plasma check (12 switches each way; typed input reaches only the session in front). On a VT switch the background session loses DRM master, its input fds are revoked and its `uaccess` ACLs are removed before the incoming user is granted anything. One limit: a device node the user opened on their own while they held the ACL, rather than through `TakeDevice`, stays open when they go to the background — the same limit systemd-logind has.

</details>

## Documentation

| Goal | Guides |
|---|---|
| Get started | [Why schema-init](docs/why-schema-init.md) · [Installation](docs/install.md) · [Release verification](docs/verifying-releases.md) |
| Understand the system | [Architecture](docs/how-it-works.md) · [Components](docs/components.md) · [Service files](docs/svc-reference.md) |
| Run a machine | [Operations and recovery](docs/operations.md) · [Fedora release upgrades](docs/release-upgrade.md) · [Packaged software](docs/components.md#running-packaged-software) |
| Evaluate it | [Measurements](docs/benchmarks.md) · [Comparisons](docs/compared.md) |
| Contribute | [Contributor guide](CONTRIBUTING.md) · [Porting and repository layout](docs/porting.md) · [Roadmap](docs/roadmap.md) |

## My old machine got better

I was already shopping for a replacement for my Ryzen 5 1600 desktop. It had 16 GB of RAM and a GTX 1050 Ti, but it was sluggish and kept running out of memory. It was about to become the TV computer.

In late May 2026 I tried schema-init on it. I could keep far more running at once, and the machine became useful again.

**I never bought the new machine.**

## Origin

schema-init was built by Jonathan Ayers in 2026 as the operating layer for the **Ungulate Leg** — an exoskeleton controller that needs a deterministic, schema-driven PID 1 carrying none of systemd's assumptions about what a computer is for. (A sister project, the **Samara Wing**, applies the same architecture to flight.) The reference hardware that proved it — a pawn-shop Dell Inspiron named Eli — booted to a full desktop under schema-init on May 30th, 2026. It was written alongside Claire, an AI (Claude, by Anthropic) that held continuity across the work.

---

## License

**AGPL-3.0-or-later** for open source use — full text in [LICENSE](LICENSE).  
Commercial license available for embedding in proprietary systems — open an issue or contact via GitHub.

Contributions are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). The people behind it are in [CONTRIBUTORS.md](CONTRIBUTORS.md).

---

*Built by Jonathan Ayers. The schema was written before the code.*
