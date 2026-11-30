# Verifying a release

schema-init runs as PID 1, so it's worth checking that what you install is what was built from this repository. This page covers each way a release reaches you and what proves it.

| You got it from | What proves it | Who holds the key |
|---|---|---|
| The GitHub release: source tarball, debs | A build attestation: GitHub signs "this file was built from commit X by workflow Y" | GitHub Actions, for this repository (no personal key) |
| The GitHub release: the ISO | Its line in `SHA256SUMS`, and `SHA256SUMS` carries a build attestation | The same. See [the ISO](#the-iso) for what that does and doesn't prove |
| `dnf` (COPR) | COPR's signature on every RPM, checked by `dnf` | Fedora COPR |
| `apt` (Raspberry Pi repo) | The repository's signed `InRelease`, checked by `apt` | The project's apt signing key |

You need the [GitHub CLI](https://cli.github.com/) (`gh`) for the attestation checks. It fetches GitHub's signing certificates and the public transparency log entry, and checks both.

## Source tarball and debs

Each release from v0.4.38 on carries `schema-init-<version>.tar.gz`, the three debs (`amd64`, `arm64`, `armhf`), an SBOM and a `.buildinfo` for each deb, and `SHA256SUMS` over every file on the release.

```sh
gh release download v0.4.38 -R ajax80/schema-init
sha256sum -c SHA256SUMS                       # every file matches the list
gh attestation verify schema-init-0.4.38.tar.gz -R ajax80/schema-init
gh attestation verify schema-init_0.4.38-1_arm64.deb -R ajax80/schema-init
```

A passing `gh attestation verify` means the file was built by a workflow in `ajax80/schema-init`. Add `--source-ref refs/tags/v0.4.38` to also require that it was built from that tag. Its output names the workflow (`deb.yml` for the debs, `release.yml` for the tarball and `SHA256SUMS`) and the commit.

- **The tarball** is `git archive` of the tag, gzipped with `gzip -n`, so you can rebuild it from a clone and compare: `git archive --format=tar --prefix=schema-init-0.4.38/ v0.4.38 | gzip -n -9 | sha256sum`. A different `gzip` version can compress differently. If the hash differs, compare the uncompressed tar instead: `gunzip -c schema-init-0.4.38.tar.gz | sha256sum`.
- **The debs** are the ones `deb.yml` built and tested at the tag, the same bytes the stable apt channel serves. They aren't rebuilt for the release.

## The SBOM

`schema-init_<version>_<arch>.spdx.json` (SPDX 2.3) lists what each deb contains and depends on:

- **Inside the binary:** PID 1 is statically linked, so glibc's `libc.a` and GCC's `libgcc` are part of it. The SBOM names the packages those archives came from, at the exact versions the build used (`STATIC_LINK`).
- **Installed alongside it:** the deb's runtime `Depends` (`DEPENDS_ON`), with the version range apt enforces. The exact version you get is whatever your distribution ships.

Each SBOM is also attested against its deb, so you can check that it describes that file:

```sh
gh attestation verify schema-init_0.4.38-1_arm64.deb -R ajax80/schema-init \
    --predicate-type https://spdx.dev/Document/v2.3
```

There's no SBOM for the RPMs or the ISO yet.

## The ISO

The installer ISO is built on the maintainer's own machine, not in CI, so nothing can attest how it was built. What the release does prove:

- `SHA256SUMS` is written by `release.yml` at the moment the release is published. It reads the ISO from the release and hashes it.
- `SHA256SUMS` carries a build attestation from that workflow, naming the tag and its commit.
- The workflow can be run again for a release (to redo a failed run), but a redo refuses to go on if any file already listed in `SHA256SUMS` has changed. So a swapped ISO can't be re-pinned that way.

So `sha256sum -c SHA256SUMS` plus `gh attestation verify SHA256SUMS -R ajax80/schema-init --source-ref refs/tags/<tag>` prove the ISO is the one that was there when the release was published. Someone with write access to the repository could still change the workflow itself, and the attestation would show that changed workflow. They don't prove what went into the ISO. For that, build your own from the tag with [`distros/fedora-installer/build-iso.sh`](../distros/fedora-installer/README.md) and compare what it installs.

## RPMs (dnf, COPR)

COPR signs every RPM it builds, and `dnf copr enable` turns on signature checking for the repository. Two projects, two keys:

| Project | For | Key fingerprint |
|---|---|---|
| `ajax80/schema-init` | releases (stable) | `F880 06BE 0A05 7F55 6DB3  4334 BFDF 218C 2E7D B3F0` |
| `ajax80/schema-init-dev` | every master commit | `532B 649C C79D 9DF4 D239  9AF4 9F5C 938C 681A F0F5` |

```sh
curl -fsS https://download.copr.fedorainfracloud.org/results/ajax80/schema-init/pubkey.gpg | gpg --show-keys
rpm -q --qf '%{NAME}-%{VERSION}-%{RELEASE} %{RSAHEADER:pgpsig}\n' schema-init
```

The key ID that `rpm` prints is the last 16 hex digits of the fingerprint. COPR builds from the spec and source in this repository at the tag, on Fedora's build infrastructure.

## Debs from the apt repository

`apt` checks the repository's signature on every `apt update`. The key is at `https://ajax80.github.io/schema-init-apt/schema-init-archive-keyring.gpg` and its fingerprint is `3ABC 17E5 9514 3A99 E5F2  4246 62CB 71B0 B40C 9EF8`. Check it with `gpg --show-keys` before you trust it; the [Raspberry Pi install steps](../distros/raspberry-pi/README.md#install) do exactly that.

The stable channel serves the same deb files that are attached to the GitHub release, so you can check an installed version against its attestation too:

```sh
apt-get download schema-init
gh attestation verify schema-init_*.deb -R ajax80/schema-init
```

## Not yet

- **Reproducible builds, beyond the debs.** Every amd64 and arm64 deb is built twice in CI, at two different paths, and the run fails unless the bytes match. Each deb's `.buildinfo` records the exact version of every package in the build environment (compiler, binutils, dpkg, debhelper, the `-dev` libraries). With those versions installed in `debian:trixie` (for example from snapshot.debian.org), building the tag yourself with `sh tools/deb-changelog.sh stable && dpkg-buildpackage -b -us -uc` should give the same deb. That hasn't been checked on another machine yet. The RPMs, the armhf deb and the ISO haven't been checked for reproducibility at all.
- **Releases before v0.4.38** have only the ISO. Their debs and RPMs are signed by apt and COPR as above.
