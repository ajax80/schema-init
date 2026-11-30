#!/usr/bin/env python3
# sbom.py <deb> <out.spdx.json>: an SPDX 2.3 SBOM for a schema-init .deb.
# Run in the environment that built the deb: the static archives linked into
# PID 1 are resolved to the packages that own them there, at their versions.
import hashlib, json, os, re, subprocess, sys, time

deb, out = sys.argv[1], sys.argv[2]


def sh(*a):
    return subprocess.run(a, check=True, capture_output=True, text=True).stdout.strip()


def field(f):
    return sh("dpkg-deb", "-f", deb, f)


def owner(path):
    # dpkg -S lines: "pkg[:arch][, pkg2]: /path", or "diversion by X from/to: /path";
    # the path may be a symlink dpkg knows by another name
    for p in (path, os.path.realpath(path)):
        try:
            out = sh("dpkg-query", "-S", p)
        except subprocess.CalledProcessError:
            continue
        for ln in out.splitlines():
            who, sep, where = ln.partition(": ")
            if sep and where == p and not who.startswith("diversion by "):
                return who.split(", ")[0].split(":")[0]
    sys.exit("sbom: no package owns %s" % path)


def pkg_version(p):
    return sh("dpkg-query", "-W", "-f=${Version}", p)


def ref(name):
    return "SPDXRef-Package-" + re.sub(r"[^A-Za-z0-9.-]", "-", name)


name, ver, arch = field("Package"), field("Version"), field("Architecture")
sha = hashlib.sha256(open(deb, "rb").read()).hexdigest()
# the commit's time, so a rebuild of the same commit writes the same document
epoch = int(os.environ.get("SOURCE_DATE_EPOCH") or sh("git", "log", "-1", "--format=%ct"))
created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))

root = ref(name)
pkgs = [{
    "SPDXID": root, "name": name, "versionInfo": ver,
    "downloadLocation": "https://github.com/ajax80/schema-init",
    # the console font is Terminus-derived (fonts/OFL.terminus), as schema-init.spec says
    "filesAnalyzed": False, "licenseDeclared": "AGPL-3.0-or-later AND OFL-1.1",
    "licenseConcluded": "NOASSERTION", "copyrightText": "NOASSERTION",
    "checksums": [{"algorithm": "SHA256", "checksumValue": sha}],
    "externalRefs": [{"referenceCategory": "PACKAGE-MANAGER", "referenceType": "purl",
                      "referenceLocator": "pkg:deb/ajax80/%s@%s?arch=%s" % (name, ver, arch)}],
}]
rels = [{"spdxElementId": "SPDXRef-DOCUMENT", "relationshipType": "DESCRIBES", "relatedSpdxElement": root}]


# purl namespace: the distro whose archive the build packages came from (raspbian for armhf)
distro = next((ln.split("=", 1)[1].strip().strip('"') for ln in open("/etc/os-release")
               if ln.startswith("ID=")), "debian")


def add(p, version, rel, comment):
    # a range (runtime Depends) is no SPDX version or purl version: it stays in the comment
    # pinned ones carry the build's arch; a Depends may be Architecture: all, so none
    purl = "pkg:deb/%s/%s%s" % (distro, p, "@%s?arch=%s" % (version, arch) if version else "")
    pkgs.append({
        "SPDXID": ref(p), "name": p, "versionInfo": version or "NOASSERTION",
        "downloadLocation": "NOASSERTION", "filesAnalyzed": False,
        "licenseConcluded": "NOASSERTION", "copyrightText": "NOASSERTION", "comment": comment,
        "externalRefs": [{"referenceCategory": "PACKAGE-MANAGER", "referenceType": "purl",
                          "referenceLocator": purl}],
    })
    rels.append({"spdxElementId": root, "relationshipType": rel, "relatedSpdxElement": ref(p)})


# PID 1 is linked statically: these archives are inside the binary itself
cc = os.environ.get("CC", "cc")
static = {}
for a in ("libc.a", "libgcc.a", "libgcc_eh.a"):
    path = sh(cc, "-print-file-name=" + a) if a != "libgcc.a" else sh(cc, "-print-libgcc-file-name")
    if os.path.exists(path):
        static.setdefault(owner(path), []).append(a)
for p, archives in sorted(static.items()):
    add(p, pkg_version(p), "STATIC_LINK", "linked into the static PID 1: " + ", ".join(archives))

# everything else is a runtime dependency resolved by apt (a version range, not a pin)
# one entry per name (SPDXIDs must be unique), every clause and alternative in its comment
deps = {}
for dep in field("Depends").split(","):
    dep = dep.strip()
    m = re.match(r"[a-z0-9][a-z0-9+.-]*", dep)
    if m and m.group(0) not in static:
        deps.setdefault(m.group(0), []).append(dep)
for p, clauses in deps.items():
    add(p, None, "DEPENDS_ON", "runtime Depends: " + ", ".join(clauses))

doc = {
    "spdxVersion": "SPDX-2.3", "dataLicense": "CC0-1.0", "SPDXID": "SPDXRef-DOCUMENT",
    "name": "%s_%s_%s" % (name, ver, arch),
    "documentNamespace": "https://github.com/ajax80/schema-init/sbom/%s/%s/%s" % (ver, arch, sha),
    "creationInfo": {"created": created, "creators": ["Tool: schema-init tools/sbom.py"]},
    "packages": pkgs, "relationships": rels,
}
with open(out, "w") as f:
    json.dump(doc, f, indent=2, sort_keys=True)
    f.write("\n")
