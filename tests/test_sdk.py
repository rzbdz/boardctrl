from pathlib import Path

import pytest

from core.errors import InvalidRequest, NotFound
from core.sdk.catalog import SdkCatalog, sharing

ROOT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "site" / "sdk"


@pytest.fixture(scope="module")
def cat():
    return SdkCatalog(ROOT)


def test_catalogue(cat):
    assert cat.instances.names() == ["bsp-a", "bsp-b", "upstream-a", "upstream-b"]
    boot = {i: s.summary()["boot"] for i, s in cat.instances.items()}
    assert boot["bsp-a"] == {"load": "ready", "download": "ready"}
    assert boot["upstream-a"] == {"load": "ready", "download": "todo"}
    assert boot["bsp-b"] == {"load": "todo", "download": "todo"}
    assert cat.get("bsp-b").server.ssh == "dev@192.0.2.11"


def test_build_commands(cat):
    assert cat.get("bsp-a").build_command("uboot") == "cd /home/dev/work/bsp-a && make uboot"
    assert cat.get("bsp-a").build_command("kernel", clean=True).endswith("make clean_kernel")
    b = cat.get("bsp-b").build_command("linux")
    assert b.startswith("bash -c ") and "envsetup.sh evb" in b and b.rstrip("'").endswith("build-linux")
    assert cat.get("upstream-a").build_command("kernel").endswith("./build.sh -b board-x")
    with pytest.raises(InvalidRequest) as e:
        cat.get("bsp-a").build_command("kernal")
    assert "kernel" in e.value.hint


def test_artifacts_by_role(cat):
    assert cat.get("bsp-a").artifacts()["kernel-fit"] == "/home/dev/work/bsp-a/output/Image.itb"
    assert cat.get("bsp-b").artifacts()["dtb"].endswith("out/evb/board_evb.dtb")
    assert cat.get("upstream-b").artifacts()["kernel-fit"].endswith("kernel-tree/staging-b/Image.itb")


def test_boot_plans(cat):
    full = cat.get("bsp-a").boot_plan("load")
    assert [s["do"] for s in full["steps"]][-2:] == ["continue", "wait"]
    assert full["steps"][1]["file"].endswith("/output/FSBL.bin")
    short = cat.get("bsp-a").boot_plan("load", "uboot-only")
    assert not any(s.get("artifact") == "kernel-fit" for s in short["steps"])
    flash = cat.get("bsp-a").boot_plan("download")
    assert [s["do"] for s in flash["steps"]].count("hook") == 1
    with pytest.raises(InvalidRequest) as e:
        cat.get("bsp-b").boot_plan("download")
    assert "no flash procedure" in e.value.hint                  # todo placeholder explains itself
    with pytest.raises(InvalidRequest):
        cat.get("bsp-a").boot_plan("ram")


def test_unknown_sdk_suggests(cat):
    with pytest.raises(NotFound) as e:
        cat.get("bspa")
    assert "bsp-a" in e.value.hint


def test_instance_must_declare_both_methods(tmp_path):
    import shutil

    shutil.copytree(ROOT, tmp_path / "sdk")
    p = tmp_path / "sdk" / "instances" / "bsp-a.yaml"
    p.write_text(p.read_text().split("  download:")[0])
    with pytest.raises(InvalidRequest) as e:
        SdkCatalog(tmp_path / "sdk")
    assert "download" in e.value.message


def test_workspaces_soc_and_layers(cat, tmp_path):
    a, b = cat.get("upstream-a"), cat.get("upstream-b")
    assert a.workspace is b.workspace and a.path == b.path              # one tree, one lease
    assert sharing(cat, "kernel-tree") == ["upstream-a", "upstream-b"]
    assert (a.soc, b.soc, cat.get("bsp-a").soc) == ("soc-b", "soc-a", "soc-a")
    assert a.dev_projects == ["."] and cat.get("bsp-a").workspace.id == "bsp-a"   # implicit workspace
    assert a.path_prepend == ["~/toolchains/riscv/bin"]                  # build-server env applies
    # a later layer overrides an earlier one (site over pack)
    over = tmp_path / "over" / "instances"
    over.mkdir(parents=True)
    (over / "bsp-a.yaml").write_text((ROOT / "instances" / "bsp-a.yaml").read_text().replace("soc: soc-a", "soc: soc-z"))
    assert SdkCatalog([ROOT, tmp_path / "over"]).get("bsp-a").soc == "soc-z"


def test_a_variant_swaps_steps_with_only_if_and_unless():
    from core.sdk.catalog import Instance  # noqa: F401 - the plan is built by the catalog below
    import yaml, tempfile, pathlib

    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        (root / "families").mkdir(); (root / "servers").mkdir(); (root / "instances").mkdir()
        (root / "families" / "fam.yaml").write_text(yaml.safe_dump({"id": "fam", "build": {"runner": "make", "targets": {"all": "all"}},
                                                                     "artifacts": {"dir": "out", "roles": {"fsbl": "FSBL.bin", "pkg": "p.zip"}}}))
        (root / "servers" / "srv.yaml").write_text(yaml.safe_dump({"id": "srv", "host": "build.example.test", "user": "u"}))
        (root / "instances" / "s.yaml").write_text(yaml.safe_dump({"id": "s", "family": "fam", "server": "srv", "path": "/w", "boot": {
            "load": {"status": "todo", "steps": []},
            "download": {"status": "ready", "variants": {"other-flasher": "flash with the other tool"}, "steps": [
                {"do": "enter-fdl"},
                {"do": "stage", "artifact": "fsbl", "unless": "other-flasher"},
                {"do": "hook", "kind": "flash", "name": "fastboot-way", "artifacts": ["pkg"], "unless": "other-flasher"},
                {"do": "hook", "kind": "flash", "name": "other-tool", "artifacts": ["pkg"], "only_if": "other-flasher"},
                {"do": "reset"}]}}}))
        sdk = SdkCatalog(root).get("s")
        default = [s.get("name") or s["do"] for s in sdk.boot_plan("download")["steps"]]
        other = [s.get("name") or s["do"] for s in sdk.boot_plan("download", "other-flasher")["steps"]]
        assert default == ["enter-fdl", "stage", "fastboot-way", "reset"]
        assert other == ["enter-fdl", "other-tool", "reset"]
        assert all("only_if" not in s and "unless" not in s for s in sdk.boot_plan("download", "other-flasher")["steps"])


def test_a_recipe_can_stop_at_a_break_point():
    """`breaker: NAME` on a step: `--break NAME` ends the run once that step is done, for debugging it alone."""
    import pathlib, tempfile, yaml

    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        for part in ("families", "servers", "instances"): (root / part).mkdir()
        (root / "families" / "f.yaml").write_text(yaml.safe_dump({"id": "f", "build": {"runner": "make", "targets": {"all": "all"}},
                                                                   "artifacts": {"dir": "out", "roles": {"fsbl": "FSBL.bin"}}}))
        (root / "servers" / "s.yaml").write_text(yaml.safe_dump({"id": "s", "host": "h.example.test", "user": "u"}))
        (root / "instances" / "k.yaml").write_text(yaml.safe_dump({"id": "k", "family": "f", "server": "s", "path": "/w", "boot": {
            "load": {"status": "ready", "steps": [{"do": "enter-fdl"}, {"do": "stage", "artifact": "fsbl"},
                                                   {"do": "wait", "serial": "U-Boot", "breaker": "uboot"},
                                                   {"do": "stage", "artifact": "fsbl"}, {"do": "continue"}]},
            "download": {"status": "todo", "steps": []}}}))
        sdk = SdkCatalog(root).get("k")
        assert sdk.breakers("load") == ["uboot"] and sdk.breakers("download") == []
        full = sdk.boot_plan("load")
        early = sdk.boot_plan("load", brk="uboot")
        assert len(early["steps"]) == 3 and early["steps"][-1]["do"] == "wait"
        assert len(full["steps"]) == 5                                           # the default run is unchanged
        assert all("breaker" not in s for s in full["steps"])
        with pytest.raises(InvalidRequest) as e:
            sdk.boot_plan("load", brk="kernel")
        assert "break points: uboot" in e.value.hint


def test_a_send_step_needs_one_non_empty_line_with_valid_regexes():
    import pathlib, tempfile, yaml

    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        for part in ("families", "servers", "instances"):
            (root / part).mkdir()
        (root / "families" / "f.yaml").write_text(yaml.safe_dump(
            {"id": "f", "build": {"runner": "make", "targets": {"all": "all"}},
             "artifacts": {"dir": "out", "roles": {}}}))
        (root / "servers" / "s.yaml").write_text(yaml.safe_dump(
            {"id": "s", "host": "h.example.test", "user": "u"}))

        def load(steps):
            (root / "instances" / "k.yaml").write_text(yaml.safe_dump(
                {"id": "k", "family": "f", "server": "s", "path": "/w", "boot": {
                    "load": {"status": "ready", "steps": steps},
                    "download": {"status": "todo", "steps": []}}}))
            return SdkCatalog(root).get("k")

        sdk = load([{"do": "send", "text": "reboot", "serial": "login:", "fail": "panic"}])
        assert sdk.boot_plan("load")["steps"] == [{"do": "send", "text": "reboot", "serial": "login:", "fail": "panic"}]
        for bad, hint in [([{"do": "send"}], "text"),
                          ([{"do": "send", "text": "  "}], "text"),
                          ([{"do": "send", "text": "one\ntwo"}], "one line"),
                          ([{"do": "send", "text": "x", "serial": "["}], "regex")]:
            with pytest.raises(InvalidRequest) as e:
                load(bad)
            assert hint in e.value.message


def test_where_answers_a_directory_under_an_sdk(cat):
    from core.sdk.catalog import where

    root = where(cat, "/home/dev/work/bsp-a")
    assert root["is_sdk"] and root["in_sdk"][0]["sdk"] == "bsp-a"
    assert root["in_sdk"][0]["relative"] == "" and root["in_sdk"][0]["component"] is None
    # A component's own subdirectory is still the SDK's, named as the component it builds.
    inside = where(cat, "/home/dev/work/bsp-a/uboot-2022.10/drivers/usb")
    assert inside["is_sdk"] and inside["in_sdk"][0]["sdk"] == "bsp-a"
    assert inside["in_sdk"][0]["component"] == "uboot"
    assert inside["in_sdk"][0]["relative"] == "uboot-2022.10/drivers/usb"
    # A dev repo is named by project; a component is named when the recipe links them (a `build.pre` working there).
    kernel = where(cat, "/home/dev/work/bsp-a/linux/init")
    assert kernel["in_sdk"][0]["project"] == "linux"
    # The same tree under the build server's home alias is the same tree.
    alias = where(cat, "/data/home/dev/work/bsp-a/kernel")
    assert alias["is_sdk"] and alias["in_sdk"][0]["sdk"] == "bsp-a"
    # Nothing configured holds it: the answer says so, and lists what there is.
    outside = where(cat, "/tmp/elsewhere")
    assert not outside["is_sdk"] and "bsp-a" in outside["known_sdks"]
    assert outside["in_sdk"] == []


def test_where_names_the_repo_project_a_directory_is(tmp_path, cat):
    from core.sdk.catalog import where

    # A repo-managed SDK: the project list says which project a subdirectory is checked out as.
    import shutil
    root = tmp_path / "sdk"
    shutil.copytree(ROOT, root)
    tree = tmp_path / "repo-tree"
    (tree / "uboot-2022.10" / "drivers").mkdir(parents=True)
    (tree / ".repo").mkdir()
    (tree / ".repo" / "project.list").write_text("tools\nuboot-2022.10\nlinux-6.18\n")
    (root / "instances" / "bsp-a.yaml").write_text(
        (root / "instances" / "bsp-a.yaml").read_text().replace("/home/dev/work/bsp-a", str(tree)))
    answer = where(SdkCatalog(root), str(tree / "uboot-2022.10" / "drivers"))
    assert answer["is_sdk"] and answer["in_sdk"][0]["in_repo_manifest"]["project"] == "uboot-2022.10"



def test_a_boot_step_reads_as_the_command_it_runs(cat):
    """A recipe step as a dry run shows it: the fastboot verb and artifact path, so a stage an SPL must get first (an
    `oem speed`) is seen before the run, not inferred after it fails."""
    from core.dut.manager import DutManager
    inst = cat.get("bsp-a")
    plan = inst.boot_plan("load")
    shown = [DutManager._step_readable(inst, s) for s in plan["steps"]]
    stage = next(s for s in shown if s["do"] == "stage" and s["artifact"] == "fsbl")
    assert stage["command"] == "fastboot -s <usb> stage /home/dev/work/bsp-a/output/FSBL.bin"
    cont = next(s for s in shown if s["do"] == "continue")
    assert cont["command"] == "fastboot -s <usb> continue"
    waited = next(s for s in shown if s["do"] == "wait")
    assert waited.get("product") and "command" not in waited   # a wait names a product, not a command


def test_component_dirs_map_each_component_to_its_directory(cat, tmp_path):
    from core.sdk.catalog import SdkCatalog
    # A dev repo named like the component is where it is built: `linux` for the kernel; its own name otherwise.
    dirs = cat.get("bsp-a").component_dirs()
    assert dirs["kernel"]["dir"] == "linux" and dirs["kernel"]["repo"] == "linux"
    assert dirs["uboot"]["dir"] == "uboot" and dirs["uboot"]["repo"] is None
    # A build.pre naming the directory the kernel is built in is used as it is, and a dev repo named like the
    # component's directory (`linux-6.18` for `kernel`, `uboot-2022.10` for `uboot`) is matched by its stem.
    root = tmp_path / "sdk"
    (root / "instances").mkdir(parents=True)
    (root / "servers").mkdir()
    (root / "servers" / "s.yaml").write_text("id: s\nhost: h.example.test\nuser: u\n")
    (root / "families").mkdir()
    (root / "families" / "make-bsp.yaml").write_text((ROOT / "families" / "make-bsp.yaml").read_text())
    (root / "instances" / "k2.yaml").write_text(
        "id: k2\nfamily: make-bsp\nserver: s\npath: /w\nsoc: k3\ndev_projects: [linux-6.18]\n"
        "build: {pre: {kernel: 'cd linux-6.18/rootfs && pack'}}\n"
        "boot: {load: {status: todo, steps: []}, download: {status: todo, steps: []}}\n")
    # The dev repo `linux-6.18` is the kernel's checkout even when build.pre cd's into a subdirectory to pack an
    # initramfs (`linux-6.18/rootfs-cpio`): editing the kernel is editing `linux-6.18`.
    cfg = SdkCatalog(root).get("k2").component_dirs()
    assert cfg["kernel"]["dir"] == "linux-6.18" and cfg["kernel"]["repo"] == "linux-6.18"
    # With no build.pre, a dev repo `linux-6.18` is still found as the kernel's directory.
    (root / "instances" / "k2.yaml").write_text(
        "id: k2\nfamily: make-bsp\nserver: s\npath: /w\nsoc: k3\ndev_projects: [linux-6.18]\n"
        "boot: {load: {status: todo, steps: []}, download: {status: todo, steps: []}}\n")
    cfg = SdkCatalog(root).get("k2").component_dirs()
    assert cfg["kernel"]["dir"] == "linux-6.18" and cfg["kernel"]["repo"] == "linux-6.18"


def test_sdk_show_lists_each_component_directory_and_branch(monkeypatch, tmp_path):
    from frontends.cli import sdkcli
    from core.sdk.catalog import SdkCatalog
    cat = SdkCatalog(ROOT)
    monkeypatch.setattr(sdkcli, "catalog", lambda: cat)

    def fake_helper(inst, op, timeout=120, **args):
        assert op == "layout"
        return {"components": {
            "kernel": {"dir": "linux-6.18", "exists": True, "repo": "linux-6.18", "branch": "k3-dev", "head": "abc1234"},
            "uboot": {"dir": "uboot-2022.10", "exists": True, "repo": "uboot-2022.10", "branch": "k3-dev", "head": "def5678"},
            "opensbi": {"dir": "opensbi", "exists": False, "repo": None},
        }}
    monkeypatch.setattr(sdkcli, "helper", fake_helper)
    out, text = sdkcli.sdk_show(type("A", (), {"sdk": "bsp-a"})())
    assert "(where each component is built" in text
    assert "uboot-2022.10" in text and "/home/dev/work/bsp-a/uboot-2022.10" in text
    assert "linux-6.18" in text and "branch k3-dev" in text
    assert "opensbi" in text and "not in the tree right now" in text
    assert out["component_dirs"]["uboot"]["branch"] == "k3-dev"
