#!/usr/bin/env bash
# Put the host's own tools beside boardctrld: a host-tools/ directory lists them in host-tools.json as
# `[{arch, name, sha256}]`, each file is `<arch>/<name>`, and this installs the ones for this machine's architecture
# (uname -m, or --arch) into a tools directory — the one boardctrld's PATH starts with ($PREFIX/tools). Every tool is
# checked against host-tools.json before it is copied and again where it landed, and installed 0755.
#
#   deploy/host-tools.sh --from <host-tools dir> --to <tools dir> [--arch <uname -m>] [--quiet]
#
# A directory with no host-tools.json has no tools for this machine: nothing to do, exit 0.
set -euo pipefail
FROM="" TO="" ARCH="" QUIET=""
while [[ $# -gt 0 ]]; do
  case $1 in
    --from) FROM=$2; shift 2 ;; --to) TO=$2; shift 2 ;; --arch) ARCH=$2; shift 2 ;; --quiet) QUIET=1; shift ;;
    *) echo "host-tools: unknown option $1" >&2; exit 2 ;;
  esac
done
[[ -n $FROM && -n $TO ]] || { echo "usage: deploy/host-tools.sh --from <host-tools dir> --to <tools dir> [--arch <machine>]" >&2; exit 2; }
[[ -f $FROM/host-tools.json ]] || exit 0
[[ -n $ARCH ]] || ARCH=$(uname -m)
command -v python3 >/dev/null || { echo "host-tools: python3 is required to read host-tools.json" >&2; exit 1; }
# The tools for this architecture as `name<TAB>sha256<TAB>arch`, from the manifest (validated here, never trusted).
entries=$(python3 - "$FROM/host-tools.json" "$ARCH" <<'EOF'
import json, re, sys
path, machine = sys.argv[1], sys.argv[2].strip()
if machine in ("x86_64", "amd64"):
    arch = "amd64"
elif machine in ("aarch64", "arm64"):
    arch = "arm64"
elif machine in ("i386", "i686"):
    arch = "386"
elif machine.startswith("armv7") or machine == "armhf":
    arch = "arm"
else:
    arch = machine
try:
    items = json.load(open(path, encoding="utf-8"))
except (OSError, ValueError) as e:
    sys.exit(f"host-tools: cannot read {path}: {e}")
if not isinstance(items, list):
    sys.exit(f"host-tools: {path} must be a list of {{arch, name, sha256}}")
safe = re.compile(r"^[A-Za-z0-9_.+-]+$")
for item in items:
    if (not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("arch", "name", "sha256"))
            or not safe.match(item["arch"]) or not safe.match(item["name"])
            or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])):
        sys.exit(f"host-tools: invalid entry {item!r} in {path}")
    if item["arch"] == arch:
        print(f"{item['name']}\t{item['sha256']}\t{arch}")
EOF
)
[[ -n $entries ]] || exit 0
while IFS=$'\t' read -r name sha arch; do
  src=$FROM/$arch/$name
  [[ -f $src ]] || { echo "host-tools: $arch/$name is in host-tools.json but $src is missing" >&2; exit 1; }
  got=$(sha256sum "$src" | cut -d' ' -f1)
  [[ $got == "$sha" ]] || { echo "host-tools: $arch/$name has sha256 $got, host-tools.json says $sha" >&2; exit 1; }
  mkdir -p "$TO"
  install -m 755 "$src" "$TO/$name"
  got=$(sha256sum "$TO/$name" | cut -d' ' -f1)
  [[ $got == "$sha" ]] || { echo "host-tools: $TO/$name has sha256 $got after install, expected $sha" >&2; exit 1; }
  [[ -n $QUIET ]] || echo "--> host tool $name ($arch, $sha)"
done <<< "$entries"
