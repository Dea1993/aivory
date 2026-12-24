"""Unit tests for `aivory uninstall` discovery, execution, and CLI handling."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aivory.cli import main as cli_main
from aivory.uninstall import (
    _assert_safe_dir,
    _discover_podman,
    discover_uninstall_targets,
    execute_uninstall,
    format_uninstall_plan,
)


class TestUninstallPodmanDiscovery(unittest.TestCase):
    def test_filters_only_aivory_podman_resources(self) -> None:
        ps_json = json.dumps([
            {
                "Id": "aaa111111111",
                "Names": ["/aivory-default_claude_1"],
                "Labels": {"com.docker.compose.project": "aivory-default"},
            },
            {
                "Id": "bbb222222222",
                "Names": ["aivory-work-postgres-1"],
                "Labels": {},
            },
            {
                "Id": "ccc333333333",
                "Names": ["myproj_web_1"],
                "Labels": {"com.docker.compose.project": "myproj"},
            },
        ])
        pod_json = json.dumps([
            {"Id": "pod111111111", "Name": "pod_aivory-default", "Labels": {"io.podman.compose.project": "aivory-default"}},
            {"Id": "pod222222222", "Name": "myproj_pod", "Labels": {}},
        ])
        vol_json = json.dumps([
            {"Name": "aivory-default_home_claude", "Labels": {"com.docker.compose.project": "aivory-default"}},
            {"Name": "aivory-work_svc_postgres", "Labels": {}},
            {"Name": "myproj_pgdata", "Labels": {"com.docker.compose.project": "myproj"}},
        ])
        # Podman network ls uses lowercase 'name'/'labels'.
        net_json = json.dumps([
            {"name": "aivory-default_net_claude", "labels": {"com.docker.compose.project": "aivory-default"}},
            {"name": "aivory-default_egress", "labels": {}},
            {"name": "podman", "labels": {}},
            {"name": "myproj_net", "labels": {"com.docker.compose.project": "myproj"}},
        ])
        img_json = json.dumps([
            {"Id": "img1", "Names": ["localhost/aivory-default:latest"]},
            {"Id": "img2", "RepoTags": ["aivory-work:v1"]},
            {"Id": "img3", "Names": ["docker.io/library/python:3.13-slim", "docker.io/library/postgres:16"]},
            {"Id": "img4", "Names": ["docker.io/ubuntu/squid:latest", "localhost/myapp:latest"]},
        ])

        def fake_run(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
            sub = cmd[1]
            if sub == "ps":
                return subprocess.CompletedProcess(cmd, 0, ps_json, "")
            if sub == "pod":
                return subprocess.CompletedProcess(cmd, 0, pod_json, "")
            if sub == "volume":
                return subprocess.CompletedProcess(cmd, 0, vol_json, "")
            if sub == "network":
                return subprocess.CompletedProcess(cmd, 0, net_json, "")
            if sub == "image":
                return subprocess.CompletedProcess(cmd, 0, img_json, "")
            raise AssertionError(f"Unexpected podman cmd: {cmd}")

        with (
            mock.patch("aivory.uninstall.shutil.which", return_value="/usr/bin/podman"),
            mock.patch("aivory.uninstall.subprocess.run", side_effect=fake_run),
        ):
            containers, pods, volumes, networks, images, warnings = _discover_podman()

        self.assertEqual(warnings, [])
        self.assertEqual(
            containers,
            [("aaa111111111", "aivory-default_claude_1"), ("bbb222222222", "aivory-work-postgres-1")],
        )
        self.assertEqual(pods, [("pod111111111", "pod_aivory-default")])
        self.assertEqual(volumes, ["aivory-default_home_claude", "aivory-work_svc_postgres"])
        self.assertEqual(networks, ["aivory-default_net_claude", "aivory-default_egress"])
        self.assertEqual(images, ["aivory-work:v1", "localhost/aivory-default:latest"])

    def test_handles_missing_podman_and_errors(self) -> None:
        with mock.patch("aivory.uninstall.shutil.which", return_value=None):
            c, p, v, n, i, warnings = _discover_podman()
        self.assertEqual((c, p, v, n, i), ([], [], [], [], []))
        self.assertTrue(any("podman not found" in w for w in warnings))

        err_proc = subprocess.CompletedProcess(["podman"], 1, "", "storage error")
        with (
            mock.patch("aivory.uninstall.shutil.which", return_value="/usr/bin/podman"),
            mock.patch("aivory.uninstall.subprocess.run", return_value=err_proc),
        ):
            c, p, v, n, i, warnings = _discover_podman()
        self.assertEqual((c, p, v, n, i), ([], [], [], [], []))
        self.assertEqual(warnings, ["storage error"])


class TestUninstallFilesystemAndExecution(unittest.TestCase):
    def test_assert_safe_dir_blocks_protected_roots(self) -> None:
        with self.assertRaises(RuntimeError):
            _assert_safe_dir(Path("/"))
        with self.assertRaises(RuntimeError):
            _assert_safe_dir(Path.home())
        with self.assertRaises(RuntimeError):
            _assert_safe_dir(Path.home() / ".config")

    def test_discover_and_execute_removes_only_aivory_artifacts_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "cfg"
            state_dir = root / "state"
            install_root = root / "aivory-src"
            bin_dir = root / "bin"
            project_dir = root / "my-project"

            # Config artifacts
            (cfg_dir / "profiles").mkdir(parents=True)
            (cfg_dir / "profiles" / "demo.toml").write_text("name = 'demo'\n", encoding="utf-8")
            (cfg_dir / "active").write_text("demo\n", encoding="utf-8")
            (cfg_dir / "drafts").mkdir(parents=True)
            (cfg_dir / "drafts" / "wip.json").write_text("{}\n", encoding="utf-8")
            (cfg_dir / "configs" / "demo").mkdir(parents=True)
            (cfg_dir / "configs" / "demo" / "app.conf").write_text("x=1\n", encoding="utf-8")
            (cfg_dir / "ssh").mkdir(parents=True)
            (cfg_dir / "ssh" / "demo_ed25519").write_text("KEY", encoding="utf-8")

            # State artifacts (including read-only empty.file and read-only subdir)
            ro_sub = state_dir / "demo" / "empty"
            ro_sub.mkdir(parents=True)
            empty_file = state_dir / "demo" / "empty.file"
            empty_file.write_text("", encoding="utf-8")
            os.chmod(empty_file, 0o444)
            os.chmod(ro_sub, 0o555)

            # Install root artifacts
            (install_root / ".venv" / "bin").mkdir(parents=True)
            venv_bin = install_root / ".venv" / "bin" / "aivory"
            venv_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            (install_root / "src" / "aivory.egg-info").mkdir(parents=True)
            (install_root / "src" / "aivory.egg-info" / "PKG-INFO").write_text("Name: aivory\n", encoding="utf-8")
            (install_root / "pyproject.toml").write_text("[project]\nname='aivory'\n", encoding="utf-8")
            (install_root / "install.sh").write_text("#!/bin/bash\n", encoding="utf-8")

            # Launcher symlink + unrelated symlink + user project repo
            bin_dir.mkdir(parents=True)
            launcher = bin_dir / "aivory"
            launcher.symlink_to(venv_bin)
            unrelated_link = bin_dir / "other"
            unrelated_link.symlink_to(Path("/usr/bin/env"))

            project_dir.mkdir(parents=True)
            (project_dir / "main.py").write_text("print('keep me')\n", encoding="utf-8")

            plan = discover_uninstall_targets(
                cfg_dir=cfg_dir,
                st_dir=state_dir,
                install_root=install_root,
                bin_candidates=[launcher, unrelated_link],
                include_podman=False,
            )
            plan.containers = [("cid1", "aivory-demo_claude_1")]
            plan.pods = [("pid1", "pod_aivory-demo")]
            plan.volumes = ["aivory-demo_home_claude"]
            plan.networks = ["aivory-demo_net_claude"]
            plan.images = ["localhost/aivory-demo:latest"]

            self.assertFalse(plan.is_empty())
            self.assertEqual(plan.bin_links, [launcher])
            self.assertEqual(plan.state_profiles, ["demo"])
            self.assertIn("1 profile(s): demo", plan.config_summary)

            rendered = format_uninstall_plan(plan, dry_run=True)
            self.assertIn("Dry run", rendered)
            self.assertIn("aivory-demo_claude_1", rendered)
            self.assertIn("NOT touched", rendered)

            calls: list[list[str]] = []

            def fake_rm(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            try:
                with mock.patch("aivory.uninstall.subprocess.run", side_effect=fake_rm):
                    result = execute_uninstall(plan)
            finally:
                if ro_sub.exists():
                    os.chmod(ro_sub, 0o700)

            self.assertEqual(result.errors, [])
            self.assertEqual(
                calls,
                [
                    ["podman", "rm", "-f", "cid1"],
                    ["podman", "pod", "rm", "-f", "pid1"],
                    ["podman", "volume", "rm", "-f", "aivory-demo_home_claude"],
                    ["podman", "network", "rm", "-f", "aivory-demo_net_claude"],
                    ["podman", "rmi", "-f", "localhost/aivory-demo:latest"],
                ],
            )
            self.assertFalse(state_dir.exists())
            self.assertFalse(cfg_dir.exists())
            self.assertFalse(launcher.is_symlink())
            self.assertFalse((install_root / "src" / "aivory.egg-info").exists())
            self.assertFalse((install_root / ".venv").exists())

            # Source repo, unrelated symlink, and user project must remain untouched.
            self.assertTrue((install_root / "pyproject.toml").is_file())
            self.assertTrue(unrelated_link.is_symlink())
            self.assertTrue((project_dir / "main.py").is_file())


class TestUninstallCli(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_uninstall_cli_flows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "cfg"
            state_dir = root / "state"
            install_root = root / "src-root"
            bin_dir = root / "bin"

            def seed_artifacts() -> Path:
                (cfg_dir / "profiles").mkdir(parents=True, exist_ok=True)
                (cfg_dir / "profiles" / "demo.toml").write_text("name = 'demo'\n", encoding="utf-8")
                (state_dir / "demo").mkdir(parents=True, exist_ok=True)
                (install_root / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
                vbin = install_root / ".venv" / "bin" / "aivory"
                vbin.write_text("#!/bin/sh\n", encoding="utf-8")
                (install_root / "pyproject.toml").write_text("[project]\nname='aivory'\n", encoding="utf-8")
                (install_root / "install.sh").write_text("#!/bin/bash\n", encoding="utf-8")
                bin_dir.mkdir(parents=True, exist_ok=True)
                link = bin_dir / "aivory"
                if link.exists() or link.is_symlink():
                    link.unlink()
                link.symlink_to(vbin)
                return link

            old_cfg = os.environ.get("AIVORY_CONFIG_DIR")
            old_state = os.environ.get("AIVORY_STATE_DIR")
            os.environ["AIVORY_CONFIG_DIR"] = str(cfg_dir)
            os.environ["AIVORY_STATE_DIR"] = str(state_dir)
            try:
                link = seed_artifacts()
                with (
                    mock.patch("aivory.uninstall._detect_install_root", return_value=install_root),
                    mock.patch("aivory.uninstall._candidate_bin_links", return_value=[link]),
                    mock.patch("aivory.uninstall.shutil.which", return_value=None),
                ):
                    rc, out, _ = self._run_cli(["help"])
                    self.assertEqual(rc, 0)
                    self.assertIn("uninstall [--yes] [--dry-run]", out)

                    rc, out, _ = self._run_cli(["uninstall", "--help"])
                    self.assertEqual(rc, 0)
                    self.assertIn("Usage: aivory uninstall", out)

                    rc, _, err = self._run_cli(["-p", "demo", "uninstall", "--yes"])
                    self.assertEqual(rc, 1)
                    self.assertIn("aivory profile delete", err)

                    rc, _, err = self._run_cli(["uninstall", "--bogus"])
                    self.assertEqual(rc, 1)
                    self.assertIn("unknown option", err)

                    # Dry run deletes nothing.
                    rc, out, _ = self._run_cli(["uninstall", "--dry-run"])
                    self.assertEqual(rc, 0)
                    self.assertIn("Dry run", out)
                    self.assertTrue(cfg_dir.exists())
                    self.assertTrue((install_root / ".venv").exists())

                    # Non-TTY without --yes refuses.
                    with mock.patch("aivory.cli.sys.stdin.isatty", return_value=False):
                        rc, _, err = self._run_cli(["uninstall"])
                    self.assertEqual(rc, 1)
                    self.assertIn("--yes", err)
                    self.assertTrue(cfg_dir.exists())

                    # Interactive 'n' aborts.
                    with (
                        mock.patch("aivory.cli.sys.stdin.isatty", return_value=True),
                        mock.patch("builtins.input", return_value="n"),
                    ):
                        rc, out, _ = self._run_cli(["uninstall"])
                    self.assertEqual(rc, 1)
                    self.assertIn("Aborted", out)
                    self.assertTrue(cfg_dir.exists())

                    # Interactive 'y' uninstalls everything.
                    with (
                        mock.patch("aivory.cli.sys.stdin.isatty", return_value=True),
                        mock.patch("builtins.input", return_value="y"),
                    ):
                        rc, out, _ = self._run_cli(["uninstall"])
                    self.assertEqual(rc, 0)
                    self.assertIn("aivory has been uninstalled.", out)
                    self.assertIn(f"rm -rf {install_root}", out)
                    self.assertFalse(cfg_dir.exists())
                    self.assertFalse(state_dir.exists())
                    self.assertFalse(link.is_symlink())
                    self.assertFalse((install_root / ".venv").exists())

                    # Second run with nothing left prints Nothing to uninstall.
                    rc, out, _ = self._run_cli(["uninstall", "--yes"])
                    self.assertEqual(rc, 0)
                    self.assertIn("Nothing to uninstall.", out)
            finally:
                if old_cfg is None:
                    os.environ.pop("AIVORY_CONFIG_DIR", None)
                else:
                    os.environ["AIVORY_CONFIG_DIR"] = old_cfg
                if old_state is None:
                    os.environ.pop("AIVORY_STATE_DIR", None)
                else:
                    os.environ["AIVORY_STATE_DIR"] = old_state


if __name__ == "__main__":
    unittest.main()
