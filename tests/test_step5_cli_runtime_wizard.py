"""Unit tests for Step 5: runtime helpers, wizard pure logic, and CLI commands."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from aivory import __version__
from aivory.cli import main as cli_main
from aivory.profiles import (
    delete_draft,
    get_active_profile,
    load_draft,
    load_profile,
    save_draft,
    save_profile,
)
from aivory.runtime import AivoryRuntimeError, compose_cmd, resolve_workdir, show_logs
from aivory.schema import RepoConfig, ServiceConfig, default_profile
from aivory.wizard import (
    available_commands_for_profile,
    build_profile_from_wizard_state,
    default_wizard_state,
    parse_csv_or_space,
    profile_to_wizard_state,
    suggested_toolchains_for_services,
    wizard_state_to_profile,
)

WIZARD_PATH = Path(__file__).resolve().parent.parent / "src" / "aivory" / "wizard.py"


class TestRuntimeHelpers(unittest.TestCase):
    def test_resolve_workdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            r1 = Path(tmp) / "backend"
            r2 = Path(tmp) / "docs"
            (r1 / "src" / "api").mkdir(parents=True)
            r2.mkdir()

            single = default_profile("one", repos=[RepoConfig(path=str(r1), name="backend", workdir="src")])
            self.assertEqual(resolve_workdir(single, cwd=Path(tmp)), "/workspace/backend/src")
            self.assertEqual(resolve_workdir(single, cwd=r1 / "src" / "api"), "/workspace/backend/src/api")

            multi = default_profile(
                "multi",
                repos=[RepoConfig(path=str(r1), name="backend"), RepoConfig(path=str(r2), name="docs", mode="ro")],
            )
            self.assertEqual(resolve_workdir(multi, cwd=Path(tmp)), "/workspace")
            self.assertEqual(resolve_workdir(multi, cwd=r1 / "src"), "/workspace/backend/src")
            self.assertEqual(resolve_workdir(multi, cwd=r2), "/workspace/docs")
            self.assertEqual(resolve_workdir(multi, cwd=r1, repo_name="docs"), "/workspace/docs")
            self.assertEqual(resolve_workdir(single, cwd=Path(tmp), repo_name="backend"), "/workspace/backend/src")
            with self.assertRaises(AivoryRuntimeError):
                resolve_workdir(multi, repo_name="unknown")

    def test_compose_cmd_provider_flag(self) -> None:
        sdir = Path("/tmp/s")
        pc = compose_cmd(sdir, "podman-compose", "build", "claude")
        self.assertNotIn("--project-directory", pc)
        self.assertEqual(pc[-2:], ["build", "claude"])

        dc = compose_cmd(sdir, "docker-compose", "build", "claude")
        self.assertIn("--project-directory", dc)
        self.assertIn(str(sdir), dc)

    def test_show_logs_empty_and_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = show_logs(sdir)
            self.assertEqual(rc, 0)
            self.assertIn("no logs yet", buf.getvalue())

            (sdir / "logs").mkdir()
            (sdir / "logs" / "dev.log").write_text("hello\n", encoding="utf-8")
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = show_logs(sdir)
            self.assertEqual(rc2, 0)
            self.assertIn("dev", buf2.getvalue())


class TestWizardLogic(unittest.TestCase):
    def test_wizard_file_compiles(self) -> None:
        source = WIZARD_PATH.read_text(encoding="utf-8")
        compile(source, str(WIZARD_PATH), "exec")

    def test_helpers_and_build_profile(self) -> None:
        self.assertEqual(parse_csv_or_space("jq, curl  jq\nsqlite3"), ["jq", "curl", "sqlite3"])
        self.assertEqual(
            suggested_toolchains_for_services(["postgres", "mariadb", "mysql", "redis"]),
            ["pg-client", "mariadb-client", "redis-tools"],
        )

        p = build_profile_from_wizard_state(
            name="wiztest",
            repos=[RepoConfig(path="/tmp/app", name="app", mode="rw")],
            selected_agents=["claude", "agy"],
            default_agent="claude",
            agent_models={"claude": "opus", "agy": ""},
            selected_toolchains=["python", "pg-client"],
            toolchain_versions={"python": "3.13"},
            extra_apt="jq, sqlite3",
            extra_pip="httpx",
            extra_npm="",
            selected_services=["postgres", "redis"],
            service_init_dirs={"postgres": "/tmp/init"},
            selected_features=["session_git", "browser_live", "db_cli", "service_logs"],
            use_default_preset=True,
            extra_dir_names="vault",
            extra_file_names="*.tok",
            extra_paths="",
            exclude_dir_names=".docker",
            exclude_file_names="",
            mem_limit="4g",
            cpus="2",
            pids_limit="256",
            tmp_size="1g",
        )
        self.assertEqual(p.validate(), [])
        cmds = dict(available_commands_for_profile(p))
        self.assertIn("aivory claude", cmds)
        self.assertIn("aivory agy", cmds)
        self.assertNotIn("aivory codex", cmds)
        self.assertIn("aivory browser [agent]", cmds)
        self.assertIn("aivory psql", cmds)
        self.assertIn("aivory redis", cmds)
        self.assertIn("aivory logs [target]", cmds)
        self.assertIn("aivory db-reset [service]", cmds)

        # JSON draft state round-trip (preserves active tab and profile fields).
        state = profile_to_wizard_state(p, active_tab="tab-services")
        reloaded = json.loads(json.dumps(state))
        self.assertEqual(reloaded["active_tab"], "tab-services")
        p2 = wizard_state_to_profile(reloaded, existing=p)
        self.assertEqual(p2, p)

        # Default draft state conversion.
        st0 = default_wizard_state("starter", initial_repo=Path("/tmp/myrepo"))
        self.assertEqual(st0["active_tab"], "tab-repos")
        self.assertEqual(st0["repos"][0]["path"], "/tmp/myrepo")
        p0 = wizard_state_to_profile(st0)
        self.assertEqual(p0.name, "starter")
        self.assertEqual(p0.validate(), [])

    def test_draft_persistence_and_install_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_cfg = os.environ.get("AIVORY_CONFIG_DIR")
            os.environ["AIVORY_CONFIG_DIR"] = tmp
            try:
                self.assertIsNone(load_draft("default"))
                save_draft("default", {"active_tab": "tab-services", "name": "wip"})
                loaded = load_draft("default")
                self.assertEqual(loaded, {"active_tab": "tab-services", "name": "wip"})
                delete_draft("default")
                self.assertIsNone(load_draft("default"))
            finally:
                if old_cfg is None:
                    os.environ.pop("AIVORY_CONFIG_DIR", None)
                else:
                    os.environ["AIVORY_CONFIG_DIR"] = old_cfg

        install_sh = Path(__file__).resolve().parent.parent / "install.sh"
        self.assertTrue(install_sh.is_file())
        self.assertTrue(os.access(install_sh, os.X_OK))
        proc = subprocess.run(["bash", "-n", str(install_sh)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_textual_wizard_headless(self) -> None:
        try:
            import asyncio
            import textual  # noqa: F401
        except ImportError:
            self.skipTest("textual not installed in this python environment")

        from aivory.wizard import create_wizard_app

        async def _exercise() -> None:
            saved_drafts: list[dict] = []
            reset_calls: list[bool] = []
            app = create_wizard_app(
                default_name="tui-demo",
                initial_repo=Path("/tmp/my-repo"),
                on_draft_change=saved_drafts.append,
                on_reset_draft=lambda: reset_calls.append(True),
            )
            async with app.run_test(size=(120, 40)) as pilot:
                from textual.widgets import TabbedContent

                tabs = app.query_one("#tabs", TabbedContent)
                self.assertEqual(tabs.active, "tab-repos")

                # Switch tab -> draft callback records updated active_tab.
                tabs.active = "tab-services"
                await pilot.pause()
                self.assertTrue(any(d.get("active_tab") == "tab-services" for d in saved_drafts))

                # Click reset -> resets back to defaults & invokes callback.
                await pilot.click("#btn-reset")
                await pilot.pause()
                self.assertEqual(reset_calls, [True])
                self.assertEqual(tabs.active, "tab-repos")

                # Save with Ctrl+S -> returns validated Profile cleanly.
                await pilot.press("ctrl+s")
                await pilot.pause()
            self.assertIsNotNone(app.return_value)
            self.assertEqual(app.return_value.name, "tui-demo")

            # Resume from saved draft directly on tab-services.
            app2 = create_wizard_app(
                default_name="tui-demo",
                draft_state={
                    **default_wizard_state("tui-demo", Path("/tmp/my-repo")),
                    "active_tab": "tab-services",
                },
            )
            async with app2.run_test(size=(120, 40)) as pilot:
                from textual.widgets import TabbedContent

                await pilot.pause()
                self.assertEqual(app2.query_one("#tabs", TabbedContent).active, "tab-services")

        asyncio.run(_exercise())


class TestCliCommands(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_version_help_and_profile_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            r1 = root / "repo1"
            r2 = root / "repo2"
            r1.mkdir()
            r2.mkdir()
            old_cfg = os.environ.get("AIVORY_CONFIG_DIR")
            old_state = os.environ.get("AIVORY_STATE_DIR")
            os.environ["AIVORY_CONFIG_DIR"] = str(root / "cfg")
            os.environ["AIVORY_STATE_DIR"] = str(root / "state")
            try:
                rc, out, _ = self._run_cli(["--version"])
                self.assertEqual(rc, 0)
                self.assertIn(__version__, out)

                rc, out, _ = self._run_cli(["help"])
                self.assertEqual(rc, 0)
                self.assertIn("aivory", out)

                rc, out, _ = self._run_cli(["profile", "list"])
                self.assertEqual(rc, 0)
                self.assertIn("No profiles", out)

                # Seed profile and test CLI operations.
                p = default_profile("demo", repos=[RepoConfig(path=str(r1), name="repo1")])
                p.services["postgres"] = ServiceConfig(enabled=True)
                save_profile(p)

                rc, out, _ = self._run_cli(["profile", "use", "demo"])
                self.assertEqual(rc, 0)
                self.assertEqual(get_active_profile(), "demo")

                rc, out, _ = self._run_cli(["help"])
                self.assertEqual(rc, 0)
                self.assertIn("aivory psql", out)

                rc, out, _ = self._run_cli(["profile", "add-repo", str(r2), "--name", "repo2", "--ro"])
                self.assertEqual(rc, 0)
                loaded = load_profile("demo")
                self.assertEqual([r.resolved_name() for r in loaded.repos], ["repo1", "repo2"])
                self.assertEqual(loaded.repos[1].mode, "ro")

                rc, out, _ = self._run_cli(["status", "--no-podman"])
                self.assertEqual(rc, 0)
                self.assertIn("profile       : demo", out)
                self.assertIn("repo2 [ro]", out)

                rc, out, _ = self._run_cli(["profile", "rm-repo", "repo2"])
                self.assertEqual(rc, 0)
                self.assertEqual([r.resolved_name() for r in load_profile("demo").repos], ["repo1"])

                rc, out, _ = self._run_cli(["profile", "delete", "demo"])
                self.assertEqual(rc, 0)
                self.assertIsNone(get_active_profile())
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
