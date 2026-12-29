"""deploy/host-tools.sh in a chroot-shaped root filesystem: the tools for the machine's architecture land in the
install's tools directory (the one boardctrld's unit puts first on PATH), checked against host-tools.json, and a tool
that is not what the manifest says is refused.

The root filesystem is a temporary directory entered with bubblewrap (a mount namespace whose root is that directory);
as root without bubblewrap the same directory is entered with `chroot`. Nothing outside the temporary directory is
written, and no board is touched.
"""
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "host-tools.sh"
REPO_HOST_TOOLS = Path(os.environ.get("BOARDLAB_HOST_TOOLS", ""))

ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine(), platform.machine())
OTHER = "amd64" if ARCH != "amd64" else "riscv64"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sandbox_prefix(root: Path):
    """argv prefix that runs a command with `root` as `/`, or None when this machine can neither bwrap nor chroot."""
    bwrap = shutil.which("bwrap")
    if bwrap:
        argv = [bwrap, "--bind", str(root), "/", "--ro-bind", "/usr", "/usr"]
        for d in ("/bin", "/lib", "/lib64", "/sbin"):
            if Path(d).exists() or Path(d).is_symlink():
                argv += ["--ro-bind-try", d, d]
        argv += ["--proc", "/proc", "--dev", "/dev", "--"]
        if subprocess.run(argv + ["/bin/sh", "-c", "true"], capture_output=True).returncode == 0:
            return argv
    if os.geteuid() == 0 and shutil.which("chroot") and shutil.which("unshare"):
        # The system's directories borrowed read-only into the temporary root: /usr and the coreutils, and /dev for
        # /dev/null (the shell scripts ask `command -v python3`).
        borrowed = [d for d in ("usr", "bin", "lib", "lib64", "sbin", "dev") if Path("/" + d).exists()]
        for d in borrowed:
            (root / d).mkdir(exist_ok=True)
        mounts = "; ".join(f'mount --bind /{d} "$0/{d}"' for d in borrowed)
        return ["unshare", "-m", "sh", "-c", f'{mounts}; exec chroot "$0" "$@"', str(root)]
    return None


def _run(root: Path, argv, env=None, input=None):
    prefix = _sandbox_prefix(root)
    if prefix is None:
        pytest.skip("needs bubblewrap or root with chroot to simulate a host root filesystem")
    base = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}
    merged = {**base, **(env or {})}
    # bubblewrap gives the sandbox its own PATH: set the environment from inside it.
    wrapped = ["/usr/bin/env", *[f"{k}={v}" for k, v in merged.items()], *argv]
    return subprocess.run(prefix + wrapped, input=input, capture_output=True, text=True, timeout=120)


def _rootfs(tmp_path: Path) -> Path:
    root = tmp_path / "host-root"
    (root / "deploy").mkdir(parents=True)
    shutil.copy2(SCRIPT, root / "deploy" / "host-tools.sh")
    (root / "tmp").mkdir()
    return root


def _fixture_tools(root: Path) -> dict:
    """A host-tools/ directory in the root with one shell-script tool per architecture, registered in host-tools.json."""
    tools = root / "opt" / "host-tools"
    entries, binaries = [], {}
    for arch in ("amd64", "riscv64"):
        data = f"#!/bin/sh\necho {arch} flasher\n".encode()
        (tools / arch).mkdir(parents=True)
        (tools / arch / "flasher").write_bytes(data)
        binaries[arch] = data
        entries.append({"arch": arch, "name": "flasher", "sha256": _sha(data)})
    (tools / "host-tools.json").write_text(json.dumps(entries))
    return {"dir": tools, "binaries": binaries, "entries": entries}


def _installed(root: Path, name="flasher"):
    return root / "opt" / "boardctrl" / "tools" / name


def test_the_tools_for_the_hosts_architecture_land_in_the_installs_tools_dir(tmp_path):
    root = _rootfs(tmp_path)
    tools = _fixture_tools(root)
    r = _run(root, ["bash", "/deploy/host-tools.sh", "--from", "/opt/host-tools", "--to", "/opt/boardctrl/tools",
                    "--arch", "riscv64"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "flasher (riscv64" in r.stdout
    installed = _installed(root)
    assert installed.read_bytes() == tools["binaries"]["riscv64"]
    assert _sha(installed.read_bytes()) == next(e["sha256"] for e in tools["entries"] if e["arch"] == "riscv64")
    assert stat.S_IMODE(installed.stat().st_mode) == 0o755
    assert sorted(p.name for p in installed.parent.iterdir()) == ["flasher"]   # nothing else was put there


def test_without_arch_the_hosts_uname_decides(tmp_path):
    """The installer asks the host which machine it is (uname -m), as the host's own shell would."""
    root = _rootfs(tmp_path)
    tools = _fixture_tools(root)
    fake = root / "fakebin"
    fake.mkdir()
    (fake / "uname").write_text("#!/bin/sh\n[ \"$1\" = -m ] && { echo riscv64; exit 0; }\nexec /usr/bin/uname \"$@\"\n")
    (fake / "uname").chmod(0o755)
    r = _run(root, ["bash", "/deploy/host-tools.sh", "--from", "/opt/host-tools", "--to", "/opt/boardctrl/tools"],
             env={"PATH": f"/fakebin:/usr/bin:/bin"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert _installed(root).read_bytes() == tools["binaries"]["riscv64"]


def test_a_tool_that_is_not_what_host_tools_json_says_does_not_go(tmp_path):
    root = _rootfs(tmp_path)
    tools = _fixture_tools(root)
    (tools["dir"] / "riscv64" / "flasher").write_bytes(b"something else")
    r = _run(root, ["bash", "/deploy/host-tools.sh", "--from", "/opt/host-tools", "--to", "/opt/boardctrl/tools",
                    "--arch", "riscv64"])
    assert r.returncode != 0
    assert "sha256" in r.stderr
    assert not _installed(root).exists()


def test_no_tools_for_this_architecture_is_no_error_and_installs_nothing(tmp_path):
    root = _rootfs(tmp_path)
    tools = _fixture_tools(root)
    (tools["dir"] / "host-tools.json").write_text(json.dumps([e for e in tools["entries"] if e["arch"] == "amd64"]))
    r = _run(root, ["bash", "/deploy/host-tools.sh", "--from", "/opt/host-tools", "--to", "/opt/boardctrl/tools",
                    "--arch", "riscv64"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert not _installed(root).exists()


def test_the_unit_puts_the_tools_dir_first_on_path_and_hands_it_to_hooks():
    unit = (ROOT / "deploy" / "systemd" / "boardctrld.service").read_text()
    assert "Environment=PATH=@INSTALL_DIR@/tools:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" in unit
    assert "Environment=BOARDCTRL_TOOLS=@INSTALL_DIR@/tools" in unit
    installer = (ROOT / "deploy" / "install.sh").read_text()
    assert "Environment=PATH=$PREFIX/tools:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" in installer
    assert "Environment=BOARDCTRL_TOOLS=$PREFIX/tools" in installer
    assert "--host-tools)" in installer and "deploy/host-tools.sh" in installer
    remote = (ROOT / "deploy" / "remote-install.sh").read_text()
    assert "app/host-tools/host-tools.json" in remote and "app/deploy/host-tools.sh" in remote


@pytest.mark.skipif(not (REPO_HOST_TOOLS / "host-tools.json").is_file(),
                    reason="set BOARDLAB_HOST_TOOLS to a host-tools/ directory with a riscv64 goflash")
def test_the_vendor_riscv64_goflash_installs_verified_and_executable(tmp_path):
    """The real vendor goflash for riscv64: into a riscv64 host's tools dir, sha256 as host-tools.json says, 0755."""
    manifest = json.loads((REPO_HOST_TOOLS / "host-tools.json").read_text())
    expected = next((e for e in manifest if e["arch"] == "riscv64" and e["name"] == "goflash"), None)
    if expected is None:
        pytest.skip("vendor host-tools has no riscv64 goflash")
    root = _rootfs(tmp_path)
    tools = root / "opt" / "host-tools"
    (tools / "riscv64").mkdir(parents=True)
    shutil.copy2(REPO_HOST_TOOLS / "riscv64" / "goflash", tools / "riscv64" / "goflash")
    (tools / "host-tools.json").write_text(json.dumps([expected]))
    r = _run(root, ["bash", "/deploy/host-tools.sh", "--from", "/opt/host-tools", "--to", "/opt/boardctrl/tools",
                    "--arch", "riscv64"])
    assert r.returncode == 0, r.stdout + r.stderr
    installed = _installed(root, "goflash")
    assert _sha(installed.read_bytes()) == expected["sha256"]
    assert stat.S_IMODE(installed.stat().st_mode) == 0o755
