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

from unittest import mock

from aivory import __version__
from aivory.cli import format_post_config_guide, main as cli_main
from aivory.profiles import (
    delete_draft,
    get_active_profile,
    load_draft,
    load_profile,
    save_draft,
    save_profile,
    set_active_profile,
)
from aivory.runtime import AivoryRuntimeError, StrataBridge, compose_cmd, prepare, resolve_workdir, show_logs, start_services
from aivory.schema import MountConfig, NetworkConfig, RepoConfig, SandboxConfig, ServiceConfig, SshConfig, default_profile
from aivory.wizard import (
    available_commands_for_profile,
    build_profile_from_wizard_state,
    default_wizard_state,
    parse_csv_or_lines,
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

            custom = default_profile(
                "custom",
                repos=[RepoConfig(path=str(r1), name="wb-src", mount_path="/workspace/wubook/src")],
            )
            self.assertEqual(resolve_workdir(custom, cwd=Path(tmp)), "/workspace/wubook/src")
            self.assertEqual(resolve_workdir(custom, cwd=r1 / "src" / "api"), "/workspace/wubook/src/src/api")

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

    def test_start_services_and_prepare_force_squid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            sdir = root / "state"

            open_prof = default_profile("open", repos=[RepoConfig(path=str(repo), name="app")])
            open_prof.network = NetworkConfig(internet_access=True)
            open_prof.sandbox = SandboxConfig(network_access=True, allowed_domains=["example.org"])

            # Open network with no sidecars must NOT invoke podman compose up.
            with mock.patch("aivory.runtime.subprocess.run") as mrun:
                start_services(open_prof, sdir, "podman-compose", "claude")
                mrun.assert_not_called()

            # force_squid=True starts proxy-claude even when profile has open network.
            with mock.patch("aivory.runtime.subprocess.run") as mrun:
                mrun.return_value = subprocess.CompletedProcess([], 0, "", "")
                start_services(
                    open_prof,
                    sdir,
                    "podman-compose",
                    "claude",
                    force_squid=True,
                    compose_file=sdir / "compose.squid.yml",
                )
                mrun.assert_called_once()
                cmd = mrun.call_args[0][0]
                self.assertIn("proxy-claude", cmd)
                self.assertIn(str(sdir / "compose.squid.yml"), cmd)

            # prepare() normal vs force_squid=True generate separate files.
            _, norm_art = prepare(open_prof, sdir)
            _, squid_art = prepare(open_prof, sdir, force_squid=True)
            self.assertEqual(norm_art.compose_path.name, "compose.yml")
            self.assertEqual(squid_art.compose_path.name, "compose.squid.yml")
            self.assertTrue(norm_art.compose_path.is_file())
            self.assertTrue(squid_art.compose_path.is_file())
            self.assertIn("generated-squid", str(squid_art.generated_dir))
            self.assertNotIn("HTTPS_PROXY", norm_art.compose_path.read_text(encoding="utf-8"))
            self.assertIn("HTTPS_PROXY", squid_art.compose_path.read_text(encoding="utf-8"))

            # Restricted profile with use_strata=True skips proxy-claude unless force_squid=True.
            restricted = default_profile("rest", repos=[RepoConfig(path=str(repo), name="app")])
            with mock.patch("aivory.runtime.subprocess.run") as mrun:
                start_services(restricted, sdir, "podman-compose", "claude", use_strata=True)
                mrun.assert_not_called()
            with mock.patch("aivory.runtime.subprocess.run") as mrun:
                mrun.return_value = subprocess.CompletedProcess([], 0, "", "")
                start_services(restricted, sdir, "podman-compose", "claude", use_strata=True, force_squid=True)
                mrun.assert_called_once()
                self.assertIn("proxy-claude", mrun.call_args[0][0])

    def test_strata_bridge_lifecycle_and_http_roundtrip(self) -> None:
        import http.server
        import socket
        import threading
        import time

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = json.dumps({"data": [{"id": "qwen-test-q2"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _fmt: str, *_args: object) -> None:
                return

        srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                sdir = Path(tmp) / "state"
                repo = Path(tmp) / "app"
                repo.mkdir()
                prof = default_profile("stbridge", repos=[RepoConfig(path=str(repo), name="app")])
                prof.strata.port = port
                prof.strata.auto_start = False

                with (
                    mock.patch("aivory.strata.is_strata_reachable", return_value=True),
                    mock.patch("aivory.strata.query_strata_models", return_value=["qwen-test-q2"]),
                ):
                    with StrataBridge(prof, sdir, enabled=True) as env_out:
                        self.assertEqual(env_out["AIVORY_STRATA"], "1")
                        self.assertEqual(env_out["AIVORY_STRATA_PORT"], str(port))
                        self.assertEqual(env_out["AIVORY_STRATA_MODEL"], "qwen-test-q2")
                        sock_name = Path(env_out["AIVORY_STRATA_SOCK"]).name
                        host_sock = sdir / "strata" / sock_name
                        self.assertTrue(host_sock.exists())
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as us:
                            us.connect(str(host_sock))
                            us.sendall(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
                            chunks = []
                            while True:
                                d = us.recv(4096)
                                if not d:
                                    break
                                chunks.append(d)
                        resp = b"".join(chunks).decode("utf-8")
                        self.assertIn("200 OK", resp)
                        self.assertIn("qwen-test-q2", resp)
                    # Socket cleaned up on exit
                    time.sleep(0.05)
                    self.assertFalse(host_sock.exists())

                # Unreachable with auto_start=False raises AivoryRuntimeError
                with mock.patch("aivory.strata.is_strata_reachable", return_value=False):
                    with self.assertRaises(AivoryRuntimeError):
                        with StrataBridge(prof, sdir, enabled=True):
                            pass

                # Unreachable with auto_start=True calls ensure_strata_running
                prof.strata.auto_start = True
                with (
                    mock.patch("aivory.strata.is_strata_reachable", return_value=False),
                    mock.patch("aivory.strata.query_strata_models", return_value=["qwen-test-q2"]),
                    mock.patch("aivory.strata.ensure_strata_running") as m_ensure,
                ):
                    with StrataBridge(prof, sdir, enabled=True):
                        m_ensure.assert_called_once_with(prof)
        finally:
            srv.shutdown()
            srv.server_close()


class TestWizardLogic(unittest.TestCase):
    def test_wizard_file_compiles(self) -> None:
        source = WIZARD_PATH.read_text(encoding="utf-8")
        compile(source, str(WIZARD_PATH), "exec")

    def test_helpers_and_build_profile(self) -> None:
        self.assertEqual(parse_csv_or_space("jq, curl  jq\nsqlite3"), ["jq", "curl", "sqlite3"])
        self.assertEqual(parse_csv_or_lines("uv *, docker *\nuv *\n  pytest -q  "), ["uv *", "docker *", "pytest -q"])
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
            pip_requirements="/tmp/requirements.txt",
            pip_extra_args="--no-binary lxml",
            selected_services=["postgres", "redis"],
            service_init_dirs={"postgres": "/tmp/init"},
            selected_features=["browser_live", "db_cli", "service_logs"],
            git_mode="host-ro",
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
            internet_access=True,
            sandbox_enabled=True,
            sandbox_auto_allow_bash=False,
            sandbox_allow_unsandboxed=False,
            sandbox_approval_policy="untrusted",
            sandbox_use_default_excluded=False,
            selected_excluded_commands=["uv *", "docker *"],
            sandbox_excluded_commands="mycli *, uv *",
            sandbox_allow_write="/var/cache/pip",
            sandbox_deny_read="/etc/shadow",
            sandbox_network_access=True,
            sandbox_allowed_domains="github.com *.npmjs.org",
            sandbox_allow_local_binding=True,
            mounts=[MountConfig(source="/tmp/etc", target="/etc/app", mode="ro", description="App cfg")],
            env={"APP_ENV": "sandbox"},
            ssh_enabled=True,
            ssh_mode="agent",
            ssh_key_path="/tmp/agent_ed25519",
            ssh_allowed_hosts="staging prod:2222",
            service_mounts=[{"service": "postgres", "source": "/tmp/pg.conf", "target": "/etc/postgresql/postgresql.conf", "mode": "ro"}],
            custom_services=[{"id": "memcached", "image": "docker.io/library/memcached:1.6", "ports": "11211", "command": ""}],
        )
        self.assertEqual(p.validate(), [])
        self.assertEqual(p.effective_git_mode(), "host-ro")
        self.assertEqual(p.sandbox.excluded_commands, ["uv *", "docker *", "mycli *"])
        cmds = dict(available_commands_for_profile(p))
        self.assertIn("aivory claude", cmds)
        self.assertIn("aivory agy", cmds)
        self.assertNotIn("aivory codex", cmds)
        self.assertIn("aivory browser [agent]", cmds)
        self.assertIn("aivory psql", cmds)
        self.assertIn("aivory redis", cmds)
        self.assertIn("aivory logs [target]", cmds)
        self.assertIn("aivory db-reset [service]", cmds)
        self.assertIn("aivory --squid [cmd]", cmds)
        self.assertIn("aivory ssh-keygen [profile]", cmds)

        # JSON draft state round-trip (preserves active tab, preset/custom split, and profile fields).
        state = profile_to_wizard_state(p, active_tab="tab-services")
        self.assertEqual(state["selected_excluded_commands"], ["uv *", "docker *"])
        self.assertEqual(state["sandbox_excluded_commands"], "mycli *")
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

                # Select log-only Git mode on Tab 5.
                tabs.active = "tab-features"
                await pilot.pause()
                from textual.widgets import Select

                app.query_one("#sel-git-mode", Select).value = "log-only"
                await pilot.pause()

                # Switch to security tab and customize network + inner sandbox.
                tabs.active = "tab-security"
                await pilot.pause()
                from textual.widgets import Input, SelectionList, Switch

                app.query_one("#sw-internet-access", Switch).value = True
                app.query_one("#sw-sandbox-enabled", Switch).value = False
                excl_list = app.query_one("#list-sandbox-excluded", SelectionList)
                excl_list.select("git *")
                excl_list.select("uv *")
                app.query_one("#inp-sandbox-excluded", Input).value = "mycli *, uv *"
                await pilot.pause()

                # Switch to masks tab, uncheck .docker and *.crt, then save with Ctrl+S.
                tabs.active = "tab-masks"
                await pilot.pause()

                app.query_one("#list-mask-dirs", SelectionList).deselect(".docker")
                app.query_one("#list-mask-files", SelectionList).deselect("*.crt")
                await pilot.pause()

                await pilot.press("ctrl+s")
                await pilot.pause()
            self.assertIsNotNone(app.return_value)
            self.assertEqual(app.return_value.name, "tui-demo")
            self.assertEqual(app.return_value.effective_git_mode(), "log-only")
            self.assertTrue(app.return_value.network.internet_access)
            self.assertFalse(app.return_value.sandbox.enabled)
            self.assertEqual(app.return_value.sandbox.excluded_commands, ["git *", "uv *", "mycli *"])
            self.assertIn(".docker", app.return_value.masks.exclude_dir_names)
            self.assertIn("*.crt", app.return_value.masks.exclude_file_names)
            self.assertIn(".env", app.return_value.effective_masks()["file_names"])
            self.assertIn("*.pem", app.return_value.effective_masks()["file_names"])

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

            # Verify labels wrap cleanly without clipping and nav-bar doesn't overlap Footer.
            app3 = create_wizard_app(default_name="wrap-check")
            async with app3.run_test(size=(80, 30)) as pilot:
                from textual.widgets import Footer, TabbedContent

                app3.query_one("#tabs", TabbedContent).active = "tab-security"
                await pilot.pause()
                nav_bar = app3.query_one("#nav-bar")
                footer = app3.query_one(Footer)
                self.assertLessEqual(
                    nav_bar.region.bottom,
                    footer.region.y,
                    f"#nav-bar overlaps Footer: nav={nav_bar.region} footer={footer.region}",
                )
                for cls in (".hint", ".section-title", ".switch-label"):
                    for w in app3.query(f"#tab-security {cls}"):
                        self.assertLessEqual(w.size.width, 80, f"{cls} too wide: {w}")
                        self.assertGreaterEqual(
                            w.size.height,
                            w.virtual_size.height,
                            f"{cls} clipped: size={w.size} virtual={w.virtual_size}",
                        )

                # Check Tab 3 (Agents + Strata) wraps cleanly at 80x30 too.
                app3.query_one("#tabs", TabbedContent).active = "tab-agents"
                await pilot.pause()
                for cls in (".hint", ".section-title", ".switch-label"):
                    for w in app3.query(f"#tab-agents {cls}"):
                        self.assertLessEqual(w.size.width, 80, f"{cls} too wide: {w}")
                        self.assertGreaterEqual(
                            w.size.height,
                            w.virtual_size.height,
                            f"{cls} clipped: size={w.size} virtual={w.virtual_size}",
                        )

        asyncio.run(_exercise())

    def test_wizard_opencode_and_strata_roundtrip(self) -> None:
        st = default_wizard_state("oc-wiz", initial_repo=Path("/tmp/myrepo"))
        st["selected_agents"] = ["opencode"]
        st["default_agent"] = "opencode"
        st["strata_enabled"] = True
        st["strata_auto_start"] = False
        st["strata_port"] = "8091"
        st["strata_family"] = "coder"
        st["strata_model"] = "q2_0"
        st["strata_context"] = "64k"

        p = wizard_state_to_profile(st)
        self.assertEqual(p.validate(), [])
        self.assertEqual(p.default_agent, "opencode")
        self.assertTrue(p.strata.enabled)
        self.assertFalse(p.strata.auto_start)
        self.assertEqual(p.strata.port, 8091)
        self.assertEqual(p.strata.family, "coder")
        self.assertEqual(p.strata.model, "q2_0")
        self.assertEqual(p.strata.context, "64k")

        cmds = dict(available_commands_for_profile(p))
        self.assertIn("aivory opencode", cmds)
        self.assertIn("aivory <agent> --strata", cmds)
        self.assertIn("aivory strata doctor|models|up|down", cmds)

        st2 = profile_to_wizard_state(p)
        self.assertEqual(st2["strata_enabled"], True)
        self.assertEqual(st2["strata_auto_start"], False)
        self.assertEqual(st2["strata_port"], "8091")
        self.assertEqual(st2["strata_family"], "coder")
        self.assertEqual(st2["strata_model"], "q2_0")
        self.assertEqual(st2["strata_context"], "64k")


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
                self.assertIn("--squid", out)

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

                # CLI --squid flag propagation on open-network profile.
                p_open = default_profile("opencli", repos=[RepoConfig(path=str(r1), name="repo1")])
                p_open.network = NetworkConfig(internet_access=True)
                p_open.agents["opencode"].enabled = True
                p_open.agents["agy"].enabled = True
                save_profile(p_open)
                with (
                    mock.patch("aivory.cli._ensure_podman_ready", return_value="podman-compose"),
                    mock.patch("aivory.cli.ensure_image"),
                    mock.patch("aivory.cli.start_services") as m_start,
                    mock.patch("aivory.cli.run_in_container", return_value=0) as m_run,
                ):
                    rc, _, err = self._run_cli(["-p", "opencli", "--squid"])
                    self.assertEqual(rc, 0)
                    self.assertIn("--squid active", err)
                    self.assertTrue(m_start.call_args.kwargs["force_squid"])
                    self.assertEqual(m_start.call_args.kwargs["compose_file"].name, "compose.squid.yml")
                    self.assertEqual(m_run.call_args.kwargs["compose_file"].name, "compose.squid.yml")

                    # Bare `aivory --squid` with active profile
                    set_active_profile("opencli")
                    m_start.reset_mock()
                    m_run.reset_mock()
                    rc, _, err = self._run_cli(["--squid", "shell"])
                    self.assertEqual(rc, 0)
                    self.assertTrue(m_start.call_args.kwargs["force_squid"])
                    self.assertEqual(m_run.call_args.args[4], "shell")

                    # Post-agent `--strata` on opencode
                    m_start.reset_mock()
                    m_run.reset_mock()
                    rc, _, _ = self._run_cli(["opencode", "--strata", "--prompt", "hi"])
                    self.assertEqual(rc, 0)
                    self.assertEqual(m_run.call_args.args[3], "opencode")
                    self.assertTrue(m_start.call_args.kwargs["use_strata"])
                    self.assertTrue(m_run.call_args.kwargs["use_strata"])
                    self.assertEqual(m_run.call_args.args[5], ["--prompt", "hi"])

                    # Global `--strata` before opencode
                    m_start.reset_mock()
                    m_run.reset_mock()
                    rc, _, _ = self._run_cli(["--strata", "opencode"])
                    self.assertEqual(rc, 0)
                    self.assertEqual(m_run.call_args.args[3], "opencode")
                    self.assertTrue(m_start.call_args.kwargs["use_strata"])
                    self.assertTrue(m_run.call_args.kwargs["use_strata"])

                    # `--strata` preserved after `--` in `aivory run`
                    m_start.reset_mock()
                    m_run.reset_mock()
                    rc, _, _ = self._run_cli(["run", "opencode", "--strata", "--", "echo", "--strata"])
                    self.assertEqual(rc, 0)
                    self.assertTrue(m_run.call_args.kwargs["use_strata"])
                    self.assertEqual(m_run.call_args.args[5], ["echo", "--strata"])

                    # `agy --strata` rejected clearly
                    rc, _, err = self._run_cli(["agy", "--strata"])
                    self.assertNotEqual(rc, 0)
                    self.assertIn("does not support --strata", err)

                    # `uninstall --strata` rejected
                    rc, _, err = self._run_cli(["--strata", "uninstall", "--dry-run"])
                    self.assertNotEqual(rc, 0)
                    self.assertIn("--strata", err)

                # CLI ssh-keygen command
                rc, out, _ = self._run_cli(["ssh-keygen", "myprof"])
                self.assertEqual(rc, 0)
                self.assertIn("myprof_ed25519", out)
                self.assertTrue((Path(tmp) / "cfg" / "ssh" / "myprof_ed25519").is_file())
                self.assertTrue((Path(tmp) / "cfg" / "ssh" / "myprof_ed25519.pub").is_file())

                # Post init/config checklist output
                p_guide = default_profile(
                    "wubook",
                    repos=[RepoConfig(path=str(r1), name="repo1", overlay_dir=str(Path(tmp) / "missing_ov"))],
                )
                p_guide.services["rabbitmq"] = ServiceConfig(enabled=True)
                p_guide.services["pgbouncer"] = ServiceConfig(
                    enabled=True,
                    mounts=[f"{Path(tmp) / 'missing_pgbouncer.ini'}:/etc/pgbouncer/pgbouncer.ini:ro"],
                )
                p_guide.mounts = [MountConfig(source=str(Path(tmp) / "missing_etc"), target="/etc/wb", mode="ro")]
                p_guide.ssh = SshConfig(enabled=True, key_path=str(Path(tmp) / "missing_key"))
                guide = format_post_config_guide(p_guide, Path(tmp) / "cfg" / "profiles" / "wubook.toml")
                self.assertIn("Config & files checklist:", guide)
                self.assertIn("/configs/wubook/", guide)
                self.assertIn("overlay_dir", guide)
                self.assertIn("/etc/rabbitmq/rabbitmq.conf", guide)
                self.assertIn("[missing — create before launch]", guide)
                self.assertIn("aivory ssh-keygen wubook", guide)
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
