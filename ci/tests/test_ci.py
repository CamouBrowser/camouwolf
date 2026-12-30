"""Self-tests for the pipeline: the parts that decide what a run means.

No browser. The suite-version test reads public release metadata from GitHub;
everything else is offline. The stages shared with Camoufox (results, the
summary, sundial, version resolution, the pytest plumbing) are tested where they
live, in camoucore's browser-ci/tests. Run with `python -m pytest ci/tests`.
"""

from __future__ import annotations

import difflib
import importlib.util
import json
import os
import re
import subprocess
import types
import zipfile
from pathlib import Path

import pytest
import yaml

from ci import release, run_build, run_build_tester, run_install, run_playwright, summarize, targets, versions
from ci._util import REPO_ROOT, read_upstream_sh
from ci.pw_camouwolf_plugin import load_skiplist, merge_launch, parse_shard, shard_of, skip_reason
from ci.run_prepare import is_transient
from ci.run_skiplist_audit import targets as audit_targets

WORKFLOWS = sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml"))


# --------------------------------------------------------------- the plugin


def test_merge_launch_layers_the_test_over_the_launcher() -> None:
    options = {"executable_path": "/b/camouwolf", "args": ["--a"], "ignore_default_args": ["--enable-automation"],
               "env": {"CAMOU_CONFIG_1": "x", "TZ": "UTC"}, "headless": True}
    merged = merge_launch({"args": ["--t"], "env": {"TZ": "Asia/Tokyo"}, "ignoreDefaultArgs": ["--mute-audio"]}, options)
    assert merged["executablePath"] == "/b/camouwolf"
    assert merged["args"] == ["--a", "--t"]
    assert merged["ignoreDefaultArgs"] == ["--enable-automation", "--mute-audio"]
    assert merged["env"] == {"CAMOU_CONFIG_1": "x", "TZ": "Asia/Tokyo"}
    assert merged["headless"] is True


def test_merge_launch_keeps_a_tests_own_executable_and_headless() -> None:
    options = {"executable_path": "/b/camouwolf", "headless": True}
    merged = merge_launch({"executablePath": "/other", "headless": False, "ignoreDefaultArgs": True}, options)
    assert merged["executablePath"] == "/other"
    assert merged["headless"] is False
    assert merged["ignoreDefaultArgs"] is True


def test_a_test_draws_the_same_identity_on_every_run(monkeypatch) -> None:
    # Each launch drew a fresh identity, so a test whose outcome depends on the
    # drawn devicePixelRatio (wheel deltas, screenshots) passed or failed by luck.
    import random

    from ci import pw_camouwolf_plugin as plugin

    def run(test: str, launches: int) -> list:
        monkeypatch.setattr(plugin, "_LAUNCHES", {})
        monkeypatch.setenv("PYTEST_CURRENT_TEST", f"{test} (setup)")
        draws = []
        for _ in range(launches):
            plugin.seed_draw()
            draws.append(random.random())
        return draws

    first = run("tests/async/test_input.py::test_wheel_should_work[chromium]", 2)
    assert first == run("tests/async/test_input.py::test_wheel_should_work[chromium]", 2)
    assert first[0] != first[1], "a test's second launch draws its own identity"
    assert first[0] != run("tests/async/test_input.py::test_other[chromium]", 1)[0]


def test_remote_servers_launch_the_build_through_the_launcher(monkeypatch, tmp_path) -> None:
    # Upstream's launch_server fixture hands cli.js a JSON config in a child
    # process, so the launch wrapper never sees it; unwrapped, it launched a
    # stock Chromium that was not installed and printed no endpoint.
    import types

    from ci import browser, pw_camouwolf_plugin

    options = {"executable_path": "/b/camouwolf", "args": ["--a"], "env": {"CAMOU_CONFIG_1": "x"}, "headless": True}
    monkeypatch.setattr(browser, "launcher_options", lambda *a, **k: options)
    seen = []

    class RemoteServer:
        def __init__(self, browser_name, launch_server_options, tmpfile):
            seen.append((browser_name, launch_server_options))

    conftest = types.SimpleNamespace(RemoteServer=RemoteServer)
    assert pw_camouwolf_plugin.install_remote_server(Path("/b/camouwolf"), "linux", [conftest])
    RemoteServer("chromium", {"headless": True, "args": ["--t"]}, tmp_path / "s.json")
    RemoteServer("firefox", {"headless": True}, tmp_path / "f.json")
    assert seen[0][1]["executablePath"] == "/b/camouwolf"
    assert seen[0][1]["args"] == ["--a", "--t"]
    assert seen[0][1]["env"] == {"CAMOU_CONFIG_1": "x"}
    assert seen[1][1] == {"headless": True}
    assert not pw_camouwolf_plugin.install_remote_server(Path("/b/camouwolf"), "linux", [types.SimpleNamespace()])


def test_the_tracing_test_waits_for_its_screenshot() -> None:
    import asyncio
    import types

    from ci import pw_camouwolf_plugin as plugin

    counts = []

    async def rafraf(target, count=1):  # noqa: ANN001, ANN202
        counts.append((target, count))

    module = types.SimpleNamespace(rafraf=rafraf)
    assert plugin.install_tracing_wait([module])
    assert plugin.install_tracing_wait([module])  # wrapped once, however often it is collected
    asyncio.run(module.rafraf("page"))
    assert counts == [("page", plugin._TRACING_FRAMES)]
    assert not plugin.install_tracing_wait([types.SimpleNamespace()])


def test_shards_partition_the_suite() -> None:
    ids = [f"tests/async/test_{i}.py::test_{j}" for i in range(40) for j in range(10)]
    total = 6
    buckets: dict = {}
    for node in ids:
        buckets.setdefault(shard_of(node, total), []).append(node)
    assert len(buckets) == total, "a shard got nothing"
    assert sorted(sum(buckets.values(), [])) == sorted(ids)
    assert all(shard_of(node, total) == shard_of(node, total) for node in ids[:20])
    assert parse_shard("3/6") == (3, 6)
    assert parse_shard(None) is None
    for bad in ("0/6", "7/6", "x", "3"):
        with pytest.raises(RuntimeError):
            parse_shard(bad)


def test_skiplist_entries_are_valid() -> None:
    entries = load_skiplist(REPO_ROOT / "ci" / "skiplist.yml")
    assert entries, "the skiplist is expected to have entries"
    assert summarize.validate_skiplist() == []
    for entry in entries:
        assert sum(k in entry for k in ("test", "module", "pattern")) == 1, entry
        target = entry.get("test") or entry.get("module")
        if target:
            assert target.startswith("tests/"), f"{target}: entries are pytest node ids of the upstream checkout"


def test_skip_reason_matches_parametrized_ids() -> None:
    entries = [{"test": "tests/async/test_a.py::test_x", "reason": "r1"}, {"module": "tests/sync/test_b.py", "reason": "r2"}]
    assert skip_reason("tests/async/test_a.py::test_x[chromium]", entries) == "r1"
    assert skip_reason("tests/async/test_a.py::test_xy[chromium]", entries) is None
    assert skip_reason("tests/sync/test_b.py::test_any", entries) == "r2"
    assert skip_reason("tests/sync/test_c.py::test_any", entries) is None


def test_what_checks_a_skiplist_entry_exists() -> None:
    """The audit leaves a `checked_by` entry to the test it names, so that test has to be there."""
    named = [entry["checked_by"] for entry in load_skiplist(REPO_ROOT / "ci" / "skiplist.yml") if "checked_by" in entry]
    for node in named:
        path, _, name = node.partition("::")
        assert name and re.search(rf"^(?:async )?def {re.escape(name)}\(", (REPO_ROOT / path).read_text(), re.M), node


def test_validate_skiplist_rejects_an_empty_reason(tmp_path: Path) -> None:
    path = tmp_path / "skiplist.yml"
    path.write_text("schema: 1\nskip:\n  - test: tests/a.py::t\n    reason: ''\n")
    assert summarize.validate_skiplist(path)


def test_audit_reports_patterns_it_cannot_run() -> None:
    selectable, unresolved = audit_targets([{"test": "tests/a.py::t", "reason": "r"}, {"pattern": "xyz", "reason": "r"}])
    assert selectable == ["tests/a.py::t"] and unresolved == ["xyz"]


# ------------------------------------------------------------------ versions


def test_suite_respects_the_launchers_playwright_ceiling() -> None:
    peer = json.loads((REPO_ROOT / "npm" / "package.json").read_text())["peerDependencies"]["playwright-core"]
    ceiling = re.fullmatch(r"<(\d+)\.(\d+)", peer)
    assert ceiling, peer
    tag = versions.resolve(browser_version="999.0.0.0")["playwright_tag"]
    assert tuple(int(x) for x in tag.lstrip("v").split(".")[:2]) < (int(ceiling.group(1)), int(ceiling.group(2)))


def test_upstream_sh_is_coherent() -> None:
    assert release.problems() == []


# ------------------------------------------------------------- the playwright runner


def test_every_upstream_path_is_run_or_excluded(tmp_path: Path) -> None:
    for name in ("async", "sync", "common", "brand_new"):
        (tmp_path / "tests" / name).mkdir(parents=True)
        (tmp_path / "tests" / name / "test_x.py").write_text("")
    (tmp_path / "tests" / "assets").mkdir()
    (tmp_path / "tests" / "test_installation.py").write_text("")
    (tmp_path / "tests" / "test_reference_count_async.py").write_text("")
    assert run_playwright.unclaimed(tmp_path) == ["tests/brand_new/"]


def test_playwright_runs_through_the_plugin_as_full_chromium() -> None:
    args = run_playwright.BASE_ARGS
    assert args[args.index("-p") + 1] == "ci.pw_camouwolf_plugin"
    assert args[args.index("--browser") + 1] == "chromium"
    assert args[args.index("--browser-channel") + 1] == "chromium"
    assert "--timeout" in args, "one hung test must not hold its group"


# ------------------------------------------------------------- build-tester policy


def test_build_tester_imports_the_launcher_from_the_tree() -> None:
    # CI's suite Python does not have the launcher installed, so a plain
    # `import camouwolf` in the driver fails there and nowhere else.
    import ast  # noqa: PLC0415

    tree = ast.parse((REPO_ROOT / "tests" / "build-tester" / "run_tests.py").read_text())
    named = [node.lineno for node in ast.walk(tree)
             if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "camouwolf"
             or isinstance(node, ast.Import) and any(a.name.split(".")[0] == "camouwolf" for a in node.names)]
    assert not named, f"run_tests.py imports camouwolf directly at lines {named}; use ci.browser.import_launcher()"


def test_build_tester_policy_names_every_category_once() -> None:
    policy = run_build_tester.load_policy()
    required, reported = set(policy["required_categories"]), set(policy["reported_categories"])
    assert not required & reported
    spec = importlib.util.spec_from_file_location("bt", REPO_ROOT / "tests" / "build-tester" / "run_tests.py")
    source = (REPO_ROOT / "tests" / "build-tester" / "run_tests.py").read_text()
    page = (REPO_ROOT / "tests" / "build-tester" / "page" / "checks.js").read_text()
    emitted = set(re.findall(r'out\["([^"]+)"\] = \{\}', source)) | set(re.findall(r'checks\["([^"]+)"\] = \{\}', page))
    emitted.add("Launch")
    assert spec is not None
    assert emitted == required | reported, (emitted - required - reported, (required | reported) - emitted)


def build_tester_module():
    spec = importlib.util.spec_from_file_location("bt", REPO_ROOT / "tests" / "build-tester" / "run_tests.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("languages, header", [
    # Measured on Chromium 158: navigator.languages, then the Accept-Language tags.
    (["ja-JP", "en-US", "en"], ["ja-JP", "ja", "en-US", "en"]),
    (["fr-FR"], ["fr-FR", "fr"]),
    (["de-DE", "de", "en-US", "en"], ["de-DE", "de", "en-US", "en"]),
])
def test_build_tester_expects_chromes_header_expansion(languages, header) -> None:
    assert build_tester_module().header_languages(languages) == header


@pytest.mark.parametrize("passed, served", [
    ("de-DE,de", ["de-DE", "de", "en-US", "en"]),
    ("ja-JP,ja", ["ja-JP", "en-US", "en"]),
    ("fr-FR", ["fr-FR"]),
])
def test_build_tester_expects_the_off_the_record_language_list(passed, served) -> None:
    options = {"args": ["--lang=x", f"--accept-lang={passed}"]}
    assert build_tester_module().served_languages(options) == served


def test_build_tester_flatten() -> None:
    report = {"profiles": [{"name": "linux-0", "results": {"A": {"x": {"passed": True, "detail": ""}, "y": {"passed": False, "detail": "d"}}}}]}
    assert run_build_tester.flatten(report) == [("linux-0", "A", "x", True, ""), ("linux-0", "A", "y", False, "d")]


# ------------------------------------------------------------------ packaging


def test_every_target_the_launchers_fetch_is_built_as_camoufox_releases() -> None:
    # The installed launcher's (python3 -m ci.driver), through the wrapper, so
    # it follows the matrix wherever camoucore keeps it.
    from camouwolf.pkgman import OS_ARCH_MATRIX

    # camoufox releases every launcher arch but Linux i686, which Chromium dropped.
    released = {f"{targets.OS_SHORT[t.os]}.{t.arch}" for t in targets.TARGETS.values() if t.enabled}
    fetched = {f"{os_short}.{arch}" for os_short, arches in OS_ARCH_MATRIX.items() for arch in arches}
    assert released == fetched - {"lin.i686"}
    for target in targets.TARGETS.values():
        assert target.enabled or (target.disabled_reason and "\n" not in target.disabled_reason)
    with pytest.raises(SystemExit):
        targets.get("linux", "i686")
    with pytest.raises(SystemExit):
        targets.require_enabled("windows", "arm64")


def test_release_builds_every_enabled_target_but_the_tested_one() -> None:
    import yaml

    # tests.yml builds TESTED in the release run; a second build of it would
    # upload a second artifact of the same name.
    tests = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "tests.yml").read_text())
    built = tests["jobs"]["build"]["with"]
    assert f"{built['target']}-{built['arch']}" == targets.TESTED
    assert targets.TARGETS[targets.TESTED].enabled
    released = {f"{m['target']}-{m['arch']}" for m in targets.release_matrix()}
    assert released == {t.name for t in targets.TARGETS.values() if t.enabled} - {targets.TESTED}
    release = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "release.yml").read_text())
    assert "ci.targets --release-matrix" in json.dumps(release["jobs"]["plan"])
    assert release["jobs"]["build-browser"]["strategy"]["matrix"] == {"include": "${{ fromJSON(needs.plan.outputs.matrix) }}"}


def test_the_launchers_wait_for_a_browser_release_that_failed() -> None:
    import yaml

    # GitHub marks publish-browser skipped when a browser build fails, so
    # accepting a bare skip ships the launcher ahead of the build it pins.
    release = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "release.yml").read_text())
    gate = " ".join(release["jobs"]["publish-pypi"]["if"].split())
    assert "needs.publish-browser.result == 'success'" in gate
    for skip in re.findall(r"[^(|]*needs\.publish-browser\.result == 'skipped'[^)|]*", gate):
        assert "!inputs.browser" in skip, gate


def test_signed_executables_replace_theirs_and_every_other_entry_is_kept(tmp_path: Path) -> None:
    def entry(name: str, mode: int) -> zipfile.ZipInfo:
        info = zipfile.ZipInfo(name, date_time=(2026, 11, 1, 12, 0, 0))
        info.create_system = 3
        info.external_attr = mode << 16
        info.compress_type = zipfile.ZIP_DEFLATED
        return info

    package = tmp_path / "camouwolf-win.x86_64.zip"
    with zipfile.ZipFile(package, "w") as z:
        z.writestr(entry("camouwolf/camouwolf.exe", 0o100755), b"unsigned exe")
        z.writestr(entry("camouwolf/chrome.dll", 0o100644), b"unsigned dll")
        z.writestr(entry("camouwolf/version.json", 0o100644), b"{}")
    before = {i.filename: i for i in zipfile.ZipFile(package).infolist()}

    out = tmp_path / "pe"
    release.main(["pe-extract", "--zip", str(package), "--dir", str(out)])
    signed = {"camouwolf/camouwolf.exe": b"signed exe", "camouwolf/chrome.dll": b"signed dll"}
    assert {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()} == set(signed)
    for name, data in signed.items():
        (out / name).write_bytes(data)
    release.main(["pe-replace", "--zip", str(package), "--dir", str(out)])

    assert run_build.checksum_ok(package)
    with zipfile.ZipFile(package) as z:
        assert [i.filename for i in z.infolist()] == list(before)
        assert z.read("camouwolf/version.json") == b"{}"
        for name, data in signed.items():
            assert z.read(name) == data
        for info in z.infolist():
            assert info.external_attr == before[info.filename].external_attr


def test_a_package_without_executables_is_refused(tmp_path: Path) -> None:
    package = tmp_path / "camouwolf-lin.x86_64.zip"
    with zipfile.ZipFile(package, "w") as z:
        z.writestr("camouwolf/camouwolf", b"elf")
    with pytest.raises(SystemExit):
        release.main(["pe-extract", "--zip", str(package), "--dir", str(tmp_path / "pe")])


def test_a_configured_signing_job_must_pass_before_the_browser_is_published() -> None:
    jobs = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "release.yml").read_text())["jobs"]
    assert "vars.ARTIFACT_SIGNING_ACCOUNT != ''" in jobs["sign-windows"]["if"]
    windows = {t.arch for t in targets.TARGETS.values() if t.os == "windows" and t.enabled}
    assert set(jobs["sign-windows"]["strategy"]["matrix"]["arch"]) == windows
    publish = jobs["publish-browser"]
    assert "sign-windows" in publish["needs"]
    assert "needs.sign-windows.result == 'success'" in publish["if"]


def test_every_browser_release_declares_its_interface(tmp_path) -> None:
    import yaml

    # The launchers read the interface at install, and record a release that
    # declares none as interface 1: such a build got no proxy:httpCredentials,
    # and its proxy's 407 failed the page.
    assert release.manifest("v1-2", "abc")["interface"] == release.browser_interface() >= 3
    (tmp_path / "browser").mkdir()
    (tmp_path / "browser" / "INTERFACE").write_text("# a comment\n3\n4\n")
    with pytest.raises(ValueError, match="one integer"):
        release.browser_interface(tmp_path)
    steps = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "release.yml").read_text())["jobs"]["publish-browser"]["steps"]
    runs = [step.get("run", "") for step in steps]
    declare = next(i for i, run in enumerate(runs) if "ci.release manifest" in run and "artifacts/manifest.json" in run)
    publish = next(i for i, run in enumerate(runs) if "gh release create" in run)
    assert declare < publish
    assert "python3 -m ci.release interface" in (REPO_ROOT / "scripts" / "release-camouwolf.sh").read_text()


def test_archive_name_matches_the_packaging_script() -> None:
    script = (REPO_ROOT / "scripts" / "release-camouwolf.sh").read_text()
    assert 'ARCHIVE="${PREFIX}-${OS_SHORT}.${ARCH}.zip"' in script
    for os_name, short in targets.OS_SHORT.items():
        assert f"{os_name}) " in script and f"OS_SHORT={short};" in script
    up = read_upstream_sh()
    assert targets.archive_name(targets.TARGETS["linux-x86_64"]) == f"camouwolf-{up['version']}-{up['release']}-lin.x86_64.zip"
    assert targets.archive_name(targets.TARGETS["macos-arm64"]).endswith("-mac.arm64.zip")


def test_checksum_must_match(tmp_path: Path) -> None:
    import hashlib

    archive = tmp_path / "a.zip"
    archive.write_bytes(b"payload")
    assert not run_build.checksum_ok(archive)
    (tmp_path / "a.zip.sha256").write_text("0" * 64 + "  a.zip\n")
    assert not run_build.checksum_ok(archive)
    (tmp_path / "a.zip.sha256").write_text(hashlib.sha256(b"payload").hexdigest() + "  a.zip\n")
    assert run_build.checksum_ok(archive)


def test_unpack_refuses_an_escaping_entry_and_a_flat_archive(tmp_path: Path) -> None:
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("../escape", "x")
    with pytest.raises(ValueError):
        run_install.unpack(bad, tmp_path / "out1")
    flat = tmp_path / "flat.zip"
    with zipfile.ZipFile(flat, "w") as archive:
        archive.writestr("camouwolf", "x")
        archive.writestr("other", "x")
    with pytest.raises(ValueError):
        run_install.unpack(flat, tmp_path / "out2")
    good = tmp_path / "good.zip"
    with zipfile.ZipFile(good, "w") as archive:
        archive.writestr("camouwolf-1/camouwolf", "x")
    assert run_install.unpack(good, tmp_path / "out3") == tmp_path / "out3" / "camouwolf-1" / "camouwolf"


def test_only_network_failures_are_retried() -> None:
    assert is_transient("fatal: unable to access: Connection reset by peer")
    assert is_transient("error: RPC failed; HTTP 502")
    assert not is_transient("error: patch failed: chrome/browser/foo.cc:12")
    assert not is_transient("ninja: build stopped: subcommand failed.")


# -------------------------------------------------------------------- release


def test_prerelease_numbers_follow_both_registries() -> None:
    plan = release.plan_prerelease("0.1.0", ["0.1.0.dev1", "0.1.0.dev2"], ["0.1.0-dev.4", "0.0.9"])
    assert (plan.pypi, plan.npm) == ("0.1.0.dev5", "0.1.0-dev.5")
    assert release.plan_prerelease("0.1.0", [], []).pypi == "0.1.0.dev1"
    with pytest.raises(ValueError):
        release.plan_prerelease("0.1.0", ["0.1.0"], [])


def test_stable_refuses_a_published_version() -> None:
    assert release.plan_stable("0.2.0", ["0.1.0"], ["0.1.0"]).npm == "0.2.0"
    with pytest.raises(ValueError):
        release.plan_stable("0.1.0", [], ["0.1.0"])
    with pytest.raises(ValueError):
        release.plan_stable("0.1", [], [])


def _wrapper_tree(root: Path, py_pin: str = "==0.6.4", npm_pin: str = "0.6.4") -> Path:
    """A copy of the wrapper's manifests and pins, to stamp and check."""
    (root / "npm" / "camouwolf_pin").mkdir(parents=True)
    (root / "camouwolf_pin").mkdir()
    (root / "ci").mkdir()
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "camouwolf"\nversion = "0.1.0"\ndependencies = [\n    "camoucore{py_pin}",\n]\n'
        f'[project.optional-dependencies]\ngeoip = [\n    "camoucore[geoip]{py_pin}",\n]\n'
        '[project.scripts]\ncamouwolf = "camoucore.camouwolf.__main__:cli"\n')
    (root / "npm" / "package.json").write_text(json.dumps({
        "name": "camouwolf", "version": "0.1.0", "dependencies": {"camoucore": npm_pin},
        "peerDependencies": {"playwright-core": "<1.63"}}, indent=2) + "\n")
    for rel in release.PIN_PATHS:
        (root / rel).write_text("{}\n")
    return root


def test_stamp_writes_both_packages_and_both_pins(tmp_path: Path) -> None:
    root = _wrapper_tree(tmp_path)
    release.stamp("0.1.0.dev3", "0.1.0-dev.3", "v158.0.8127.36-alpha.2", {"a.zip": "a" * 64}, root)
    assert 'version = "0.1.0.dev3"' in (root / "pyproject.toml").read_text()
    assert json.loads((root / "npm" / "package.json").read_text())["version"] == "0.1.0-dev.3"
    pins = {(root / rel).read_text() for rel in release.PIN_PATHS}
    assert len(pins) == 1
    assert json.loads(pins.pop()) == {"tag": "v158.0.8127.36-alpha.2", "repo": "CamouBrowser/camouwolf",
                                      "repo_name": "Official", "version": "158.0.8127.36", "build": "alpha.2",
                                      "sha256": {"a.zip": "a" * 64}}
    assert release.driver_version(root) == "0.6.4"


def test_the_pin_holds_the_sha256_of_every_browser_archive(monkeypatch):
    def assets(*digests):
        found = [{"name": f"b-{i}.zip", "digest": d} for i, d in enumerate(digests)]
        monkeypatch.setattr(release, "http_json", lambda *a, **k: {"assets": [{"name": "manifest.json"}, *found]})

    assets("sha256:" + "a" * 64, "sha256:" + "b" * 64)
    assert release.release_sha256("v1.0-beta.1", "o/r") == {"b-0.zip": "a" * 64, "b-1.zip": "b" * 64}
    # A package without one could not be installed, so it is not released.
    for digests in ((), ("sha256:" + "a" * 64, None)):
        assets(*digests)
        with pytest.raises(ValueError, match="no sha256"):
            release.release_sha256("v1.0-beta.1", "o/r")


def test_a_stable_browser_tag_pins_its_numeric_build() -> None:
    tag = release.browser_tag({"version": "158.0.8127.36", "release": "1"})
    assert json.loads(release.pin_json(tag, {}))["build"] == "1"


def test_the_camoucore_pins_are_one_exact_version(tmp_path: Path) -> None:
    assert release.driver_version(_wrapper_tree(tmp_path / "a")) == "0.6.4"
    with pytest.raises(ValueError, match="pin one version"):
        release.driver_version(_wrapper_tree(tmp_path / "b", npm_pin="0.6.3"))
    with pytest.raises(ValueError, match="only ==X.Y.Z"):
        release.driver_version(_wrapper_tree(tmp_path / "c", py_pin=">=0.6.4"))
    root = _wrapper_tree(tmp_path / "d")
    (root / release.PIN_PATHS[0]).write_text('{"tag": "x"}\n')
    with pytest.raises(ValueError, match="one pin"):
        release.driver_version(root)


def test_no_wrapper_ships_while_ci_tested_another_camoucore(tmp_path: Path) -> None:
    root = _wrapper_tree(tmp_path)
    assert release.wrapper_blocker(root, published=lambda version: []) is None
    assert "not published on npm" in release.wrapper_blocker(root, published=lambda version: ["npm"])
    (root / "ci" / "driver-ref").write_text("# a comment\nabc123\n")
    assert "ci/driver-ref names camoucore abc123" in release.wrapper_blocker(root, published=lambda version: [])


def test_browser_tag() -> None:
    assert release.browser_tag({"version": "158.0.8127.36", "release": "alpha.1"}) == "v158.0.8127.36-alpha.1"


# ------------------------------------------------------------------ workflows


def test_workflows_parse_and_only_call_stages_that_exist() -> None:
    assert WORKFLOWS, "no workflows"
    for path in WORKFLOWS:
        document = yaml.safe_load(path.read_text())
        assert isinstance(document, dict) and document.get("jobs"), path.name
        for module in re.findall(r"python3? -m (ci\.[a-z_]+)", path.read_text()):
            assert importlib.util.find_spec(module) is not None, f"{path.name} calls {module}, which does not exist"


def _step(job: str, name: str) -> dict:
    tests = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "tests.yml").read_text())
    return next(step for step in tests["jobs"][job]["steps"] if step.get("name") == name)


def test_the_summary_refuses_two_copies_of_one_result(tmp_path: Path) -> None:
    # A self-hosted job once uploaded a shard's result left over from an earlier
    # run beside its own, and the summary judged whichever copy it found first.
    script = _step("summary", "Collect every result file")["run"]
    for artifact, tally in (("results-build", "stale"), ("results-playwright-1of4", "fresh")):
        (tmp_path / "downloaded" / artifact).mkdir(parents=True)
        (tmp_path / "downloaded" / artifact / "playwright-1of4.json").write_text(json.dumps({"tally": tally}))
    proc = subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, capture_output=True, text=True)
    assert proc.returncode != 0, proc.stdout
    assert "playwright-1of4.json" in proc.stderr


def test_branch_protection_names_the_gate_job() -> None:
    contexts = json.loads((REPO_ROOT / "ci" / "branch-protection.json").read_text())["required_status_checks"]["contexts"]
    tests = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "tests.yml").read_text())
    names = {job.get("name") for job in tests["jobs"].values()}
    assert set(contexts) <= names


def _patch_apis():
    spec = importlib.util.spec_from_file_location("patch_apis", REPO_ROOT / "scripts" / "check-patch-apis.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "line",
    ['  return IsASCIIAlphanumeric(c);', '  s.Substring(0, 3);', '  if (s.StartsWith("gl_M")) {'],
)
def test_blink_string_spellings_that_no_longer_compile_are_flagged(monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    apis = _patch_apis()
    monkeypatch.setattr(apis, "sources_to_scan", lambda: [("x.patch", f"+{line}\n")])
    assert apis.check_banned()


@pytest.mark.parametrize("line", ["  __uint128_t p = (__uint128_t)a * b;", "  unsigned __int128 p = 0;"])
def test_a_native_128_bit_integer_is_flagged(monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    apis = _patch_apis()
    monkeypatch.setattr(apis, "sources_to_scan", lambda: [("browser/additions/x.h", f"{line}\n")])
    assert apis.check_banned()


@pytest.mark.parametrize(
    ("hunk", "flagged"),
    [
        (' #include "base/feature_list.h"\n+#include "base/file_descriptor_store.h"\n', True),
        ('+#if BUILDFLAG(IS_WIN)\n+#include <unistd.h>\n+#endif\n', True),
        ('+#if BUILDFLAG(IS_LINUX)\n+#include "base/file_descriptor_store.h"\n+#endif\n', False),
        (' #if BUILDFLAG(IS_MAC)\n+#include <unistd.h>\n #endif\n', False),
    ],
)
def test_a_posix_only_include_needs_a_platform_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hunk: str, flagged: bool
) -> None:
    apis = _patch_apis()
    (tmp_path / "x.patch").write_text(f"diff --git a/x.cc b/x.cc\n--- a/x.cc\n+++ b/x.cc\n@@ -1,2 +1,3 @@\n{hunk}")
    monkeypatch.setattr(apis, "PATCHES", tmp_path)
    monkeypatch.setattr(apis, "ADDITIONS", tmp_path / "none")
    assert bool(apis.check_platform_includes()) is flagged


def test_a_v8_include_is_looked_up_from_v8s_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    apis = _patch_apis()
    (tmp_path / "x.patch").write_text(
        "--- a/v8/src/inspector/x.cc\n+++ b/v8/src/inspector/x.cc\n@@ -1,1 +1,2 @@\n"
        '+#include "src/inspector/injected-script.h"\n')
    monkeypatch.setattr(apis, "PATCHES", tmp_path)
    monkeypatch.setattr(apis, "ADDITIONS", tmp_path / "none")
    (tmp_path / "none").mkdir()
    looked_up = []
    monkeypatch.setattr(apis, "deps_managed_roots", lambda *_: set())
    monkeypatch.setattr(apis, "exists_upstream", lambda path, *_: looked_up.append(path) or True)
    monkeypatch.setattr(apis, "save_cache", lambda _: None)
    assert apis.check_includes("1.0", offline=False, src=None)[0] == []
    assert looked_up == ["v8/src/inspector/injected-script.h"]


@pytest.mark.parametrize("code", [429, 503])
def test_a_throttled_include_lookup_is_never_read_as_missing(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    import urllib.error

    apis = _patch_apis()

    def throttled(url, timeout):
        raise urllib.error.HTTPError(url, code, "busy", {}, None)

    monkeypatch.setattr(apis.urllib.request, "urlopen", throttled)
    monkeypatch.setattr(apis.time, "sleep", lambda _: None)
    cache: dict = {}
    with pytest.raises(apis.Unverifiable):
        apis.exists_upstream("base/values.h", "1.0", cache, offline=False)
    assert "base/values.h" not in cache


def test_a_timed_out_include_lookup_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read timeout surfaces as a bare TimeoutError, not a URLError, and failed a guard run."""
    import base64
    import io

    apis = _patch_apis()
    replies = [TimeoutError("The read operation timed out"), base64.b64encode(b"int x;\n")]

    def slow_then_served(url, timeout):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return io.BytesIO(reply)

    monkeypatch.setattr(apis.urllib.request, "urlopen", slow_then_served)
    monkeypatch.setattr(apis.time, "sleep", lambda _: None)
    assert apis.googlesource("base/values.h", "1.0") == "int x;\n"


def test_only_a_404_means_an_include_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.error

    apis = _patch_apis()

    def missing(url, timeout):
        raise urllib.error.HTTPError(url, 404, "not found", {}, None)

    monkeypatch.setattr(apis.urllib.request, "urlopen", missing)
    assert apis.exists_upstream("base/nope.h", "1.0", {}, offline=False) is False


def test_a_generated_mojom_header_is_checked_by_its_mojom(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`foo.mojom.h` exists in no checkout; the build makes it from `foo.mojom`."""
    apis = _patch_apis()
    patches = tmp_path / "patches"
    patches.mkdir()
    (patches / "0001-x.patch").write_text(
        "+++ b/a.cc\n@@ -1,0 +1,2 @@\n"
        '+#include "services/network/public/mojom/network_context.mojom.h"\n'
        '+#include "services/network/public/mojom/nope.mojom.h"\n'
    )
    src = tmp_path / "src"
    (src / "services/network/public/mojom").mkdir(parents=True)
    (src / "services/network/public/mojom/network_context.mojom").write_text("")
    monkeypatch.setattr(apis, "PATCHES", patches)
    monkeypatch.setattr(apis, "CACHE", tmp_path / "cache.json")
    problems, checked, _ = apis.check_includes("1.0", offline=True, src=src)
    assert checked == 1
    assert problems == ['0001-x.patch: #include "services/network/public/mojom/nope.mojom.h" not found in ' + str(src)]


# ---------------------------------------------------------------- fetch-sources


def test_fetch_sources_retries_a_throttled_file_and_reads_only_404_as_missing(tmp_path: Path) -> None:
    """A 429 from googlesource is the shared runner being throttled, not a moved file."""
    import base64
    import http.server
    import subprocess
    import threading

    throttled = {"once": True}

    class Gitiles(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/busy.cc") and throttled.pop("once", False):
                self.send_response(429)
                self.send_header("Retry-After", "0")
                self.end_headers()
                return
            if self.path.startswith("/gone.cc"):
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(base64.b64encode(b"int x;\n"))

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Gitiles)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        def fetch(*paths: str) -> subprocess.CompletedProcess:
            files = tmp_path / "files.txt"
            files.write_text("\n".join(paths) + "\n")
            env = {"PATH": "/usr/bin:/bin", "CAMOUWOLF_FILELIST": str(files),
                   "CAMOUWOLF_SOURCE_BASE": f"http://127.0.0.1:{server.server_port}"}
            return subprocess.run(["bash", str(REPO_ROOT / "browser" / "scripts" / "fetch-sources.sh"), str(tmp_path / "m")],
                                  env=env, capture_output=True, text=True, timeout=120)

        ok = fetch("busy.cc")
        assert ok.returncode == 0, ok.stderr
        assert (tmp_path / "m" / "busy.cc").read_text() == "int x;\n"
        gone = fetch("gone.cc")
        assert gone.returncode == 1 and "MISSING gone.cc" in gone.stderr, gone.stderr
        assert not (tmp_path / "m" / "gone.cc").exists()
    finally:
        server.shutdown()


def test_packaging_fetches_the_font_bundle_first(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # A package without the bundle fails every foreign-OS font check.
    calls: list = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd[1])
        return types.SimpleNamespace(ok=cmd[1] != str(run_build.FETCH_FONTS), code=1)

    monkeypatch.setattr(run_build, "run", fake_run)
    assert run_build.main(["--results-dir", str(tmp_path)]) == 1
    assert calls[-1] == str(run_build.FETCH_FONTS)  # a failed fetch stops before packaging


def test_the_suite_interpreter_has_what_tests_native_imports() -> None:
    # run_native runs tests/native with the suite's interpreter, which once lacked psutil.
    import ast
    import sys

    from ci import suite

    native = REPO_ROOT / "tests" / "native"
    local = {p.stem for p in native.glob("*.py")} | {"ci", "playwright"}
    imported = set()
    for path in native.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
    third_party = imported - set(sys.stdlib_module_names) - local
    assert third_party <= set(suite._REQUIRED_MODULES), third_party - set(suite._REQUIRED_MODULES)


def test_dead_patch_check_applies_the_series_in_order(tmp_path: Path) -> None:
    # Two patches that each apply to pristine can still collide when the build
    # applies them one after the other.
    spec = importlib.util.spec_from_file_location("dead", REPO_ROOT / "scripts" / "check-dead-patches.py")
    assert spec is not None and spec.loader is not None
    dead = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dead)
    src, patches = tmp_path / "src", tmp_path / "patches"
    src.mkdir()
    patches.mkdir()
    lines = [f"line {i}\n" for i in range(20)]
    (src / "f.cc").write_text("".join(lines))
    for cmd in (["init", "-q"], ["add", "-A"], ["-c", "user.email=k@k", "-c", "user.name=k", "commit", "-qm", "base"]):
        subprocess.run(["git", *cmd], cwd=src, check=True)

    def patch(name: str, at: int, text: str) -> str:
        new = [*lines[:at], text, *lines[at:]]
        diff = "".join(difflib.unified_diff(lines, new, "a/f.cc", "b/f.cc"))
        (patches / name).write_text(f"diff --git a/f.cc b/f.cc\n{diff}")
        return name

    names = [patch("1.patch", 3, "one\n"), patch("2.patch", 4, "two\n"), patch("3.patch", 15, "three\n")]
    assert [v for _, v, _ in dead.check_series(src, names, patches)] == ["OK", "DEAD", "OK"]


def test_the_checked_in_tree_holds_no_driver_code():
    # The offline half of ci/check_no_driver.py (the other half reads
    # camoucore's module list at the pin): every tracked file, including the
    # wrapper's __init__.py and ci/_bootstrap.py, which must be camoucore's.
    from ci.check_no_driver import violations

    tracked = subprocess.run(["git", "ls-files"], cwd=REPO_ROOT, check=True,
                             capture_output=True, text=True).stdout.splitlines()
    assert violations(tracked) == []


# ------------------------------------------------------- what a build is made of


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_a_build_key_moves_with_the_build_inputs_and_nothing_else(tmp_path: Path) -> None:
    from ci import build_inputs

    for rel in ("browser/patches/0001-x.patch", "tests/native/test_x.py", "ci/skiplist.yml", "ci/driver-ref"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("one\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", ".")
    first = build_inputs.key(tmp_path)
    for rel in ("tests/native/test_x.py", "ci/skiplist.yml", "ci/driver-ref"):
        (tmp_path / rel).write_text("two\n")
    _git(tmp_path, "add", ".")
    assert build_inputs.key(tmp_path) == first
    (tmp_path / "browser/patches/0001-x.patch").write_text("two\n")
    _git(tmp_path, "add", ".")
    assert build_inputs.key(tmp_path) != first


def test_the_build_stages_read_only_what_the_build_key_covers() -> None:
    import ast

    from ci import build_inputs

    # The stages build-stage runs, and every ci module they load. An import
    # inside a function is a hook the build does not call (_util's driver).
    seen, todo = set(), ["run_prepare", "run_build", "build_inputs"]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        for node in ast.parse((REPO_ROOT / "ci" / f"{name}.py").read_text()).body:
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                todo.extend([node.module] if node.module else [a.name for a in node.names])
    covered = {line.split("\t", 1)[1] for line in build_inputs.tracked()}
    missing = sorted(f"ci/{name}.py" for name in seen if f"ci/{name}.py" not in covered)
    assert not missing, f"the build reads {missing}, which ci/build_inputs.py INPUTS leaves out"
    for script in re.findall(r"python3 ci/([a-z_]+)\.py", (REPO_ROOT / ".github/actions/build-stage/action.yml").read_text()):
        assert f"ci/{script}.py" in covered


def test_a_seeded_build_dates_only_what_changed_since_the_seed(tmp_path: Path) -> None:
    from ci import build_inputs

    src, out = tmp_path / "src", tmp_path / "src" / "out" / "Camouwolf"
    out.mkdir(parents=True)
    files = {"base/camouwolf_config.h": "a", "third_party/blink/x.cc": "b", "chrome/app/theme/logo.png": "c"}
    for rel, text in files.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text)
    (src / ".camouwolf-patched-files").write_text("third_party/blink/x.cc\n")
    (src / ".camouwolf-installed-files").write_text("base/camouwolf_config.h\nchrome/app/theme/logo.png\n")
    build_inputs.record(src, out)

    # The next run's series changes one patched file and installs one more.
    (src / "third_party/blink/x.cc").write_text("b2")
    (src / "base/new.h").write_text("d")
    (src / ".camouwolf-installed-files").write_text("base/camouwolf_config.h\nchrome/app/theme/logo.png\nbase/new.h\n")
    old = 946684800  # build-stage's one old time
    for rel in [*files, "base/new.h"]:
        os.utime(src / rel, (old, old))

    dated = build_inputs.touch(src, out, seeded=True)
    assert dated == ["base/new.h", "third_party/blink/x.cc"]
    when = (src / "base/new.h").stat().st_mtime
    assert when > old and (src / "base/camouwolf_config.h").stat().st_mtime == old

    # A later job of the chain syncs afresh and dates the same files alike.
    for rel in dated:
        os.utime(src / rel, (old, old))
    assert build_inputs.touch(src, out) == dated
    assert (src / "third_party/blink/x.cc").stat().st_mtime == when

    # Once the build finishes, out/ describes this run's source and is no seed.
    build_inputs.record(src, out)
    assert build_inputs.touch(src, out) == []


def test_an_unseeded_chain_dates_nothing(tmp_path: Path) -> None:
    from ci import build_inputs

    src, out = tmp_path, tmp_path / "out" / "Camouwolf"
    out.mkdir(parents=True)
    (src / "x.cc").write_text("a")
    (src / ".camouwolf-patched-files").write_text("x.cc\n")
    # Stage 2 of a cold build: out/ is this run's own, with no manifest yet.
    assert build_inputs.touch(src, out) == []


def test_a_published_build_is_compiled_by_the_run_that_publishes_it() -> None:
    workflows = REPO_ROOT / ".github" / "workflows"
    tests = yaml.safe_load((workflows / "tests.yml").read_text())
    release = yaml.safe_load((workflows / "release.yml").read_text())
    assert tests["jobs"]["build"]["with"]["reuse"] == "${{ !inputs.publish }}"
    assert release["jobs"]["tests"]["with"]["publish"] == "${{ inputs.browser }}"
    assert "reuse" not in release["jobs"]["build-browser"]["with"]
    build = yaml.safe_load((workflows / "build-browser.yml").read_text())
    # yaml reads the `on:` key as True.
    assert build[True]["workflow_call"]["inputs"]["reuse"]["default"] is False


def test_a_package_with_a_path_outside_it_is_refused(tmp_path: Path) -> None:
    package = tmp_path / "win.zip"
    with zipfile.ZipFile(package, "w") as z:
        z.writestr("../outside.exe", b"pe")
    with pytest.raises(SystemExit):
        release.main(["pe-extract", "--zip", str(package), "--dir", str(tmp_path / "pe")])


def test_the_font_pin_check_outlasts_a_busy_github(monkeypatch):
    """A 503 is asked again, up to a limit; a 404 is an answer."""
    import io
    import urllib.error

    path = REPO_ROOT / "scripts" / "gen-bundle-fonts.py"
    spec = importlib.util.spec_from_file_location("gen_bundle_fonts", path)
    fonts = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fonts)
    monkeypatch.setattr(fonts.time, "sleep", lambda _: None)
    asked = []

    def answers(*codes):
        left = list(codes)
        asked.clear()

        def urlopen(url, timeout):
            asked.append(url)
            code = left.pop(0)
            if code != 200:
                raise urllib.error.HTTPError(url, code, "no", None, None)
            return io.BytesIO(b'{"sha256": "x"}')

        monkeypatch.setattr(fonts.urllib.request, "urlopen", urlopen)

    answers(503, 429, 200)
    assert fonts.camoufox_spec("o/r") == {"sha256": "x"} and len(asked) == 3
    for codes in ((404,), (503,) * 5):
        answers(*codes)
        with pytest.raises(urllib.error.HTTPError):
            fonts.camoufox_spec("o/r")
        assert len(asked) == len(codes)


@pytest.mark.parametrize("statuses, ok", [
    ([], False),
    ([{"context": "release-check", "state": "failure"}], False),
    ([{"context": "release-check", "state": "pending"}], False),
    ([{"context": "something else", "state": "success"}], False),
    ([{"context": "release-check", "state": "success"}], True),
])
def test_a_stable_release_was_a_prerelease_that_passed(monkeypatch, statuses, ok):
    monkeypatch.setattr(release, "http_json", lambda url: {"statuses": statuses} if url.endswith("/commits/abc/status?per_page=100") else None)
    if ok:
        assert release.main(["check-stable", "--commit", "abc"]) == 0
    else:
        with pytest.raises(SystemExit, match="release-check"):
            release.main(["check-stable", "--commit", "abc"])
