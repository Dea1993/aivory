"""Unit and live behavioral tests for Step 4: container runtime scripts."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

ASSETS = Path(__file__).resolve().parent.parent / "src" / "aivory" / "assets"
CONTAINER_DIR = ASSETS / "container"
GIT_WRAPPER = CONTAINER_DIR / "bin" / "git"
MAKE_WRAPPER = CONTAINER_DIR / "bin" / "make"
ENTRYPOINT = CONTAINER_DIR / "entrypoint.sh"
DOCTOR = CONTAINER_DIR / "doctor.sh"
MCP_SH = ASSETS / "browser" / "mcp.sh"


class TestContainerScripts(unittest.TestCase):
    def test_syntax_and_executable_bits(self) -> None:
        scripts = [GIT_WRAPPER, MAKE_WRAPPER, ENTRYPOINT, DOCTOR, MCP_SH]
        for script in scripts:
            self.assertTrue(script.is_file(), f"Missing script: {script}")
            self.assertTrue(os.access(script, os.X_OK), f"Script not executable: {script}")
            proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, f"bash -n failed for {script}: {proc.stderr}")

    def test_git_wrapper_multi_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspace"
            sg = root / "session-git"
            alpha = ws / "alpha"
            beta = ws / "beta"
            (alpha / ".git").mkdir(parents=True)
            (alpha / "sub").mkdir(parents=True)
            (beta / ".git").mkdir(parents=True)
            (alpha / "a.txt").write_text("one\n", encoding="utf-8")
            (beta / "b.txt").write_text("two\n", encoding="utf-8")

            # Seed isolated session-git repos for alpha and beta.
            for name, repo in (("alpha", alpha), ("beta", beta)):
                gdir = sg / name
                gdir.mkdir(parents=True)
                env = {**os.environ, "GIT_DIR": str(gdir), "GIT_WORK_TREE": str(repo)}
                subprocess.run(["/usr/bin/git", "init", "-q", "-b", "session"], env=env, check=True)
                subprocess.run(["/usr/bin/git", "config", "user.name", "t"], env=env, check=True)
                subprocess.run(["/usr/bin/git", "config", "user.email", "t@t"], env=env, check=True)
                subprocess.run(["/usr/bin/git", "add", "-A"], env=env, check=True)
                subprocess.run(["/usr/bin/git", "commit", "-q", "-m", "base"], env=env, check=True)

            # Edit alpha and beta differently.
            (alpha / "a.txt").write_text("one-mod\n", encoding="utf-8")
            (beta / "new_b.txt").write_text("hello\n", encoding="utf-8")

            wenv = {
                **os.environ,
                "AIVORY_WORKSPACE": str(ws),
                "AIVORY_SESSION_GIT_ROOT": str(sg),
                "AIVORY_SESSION_GIT": "1",
            }
            wenv.pop("GIT_DIR", None)

            # Inside alpha/sub: sees only alpha's edit.
            res_a = subprocess.run(
                [str(GIT_WRAPPER), "status", "--short"],
                cwd=alpha / "sub",
                env=wenv,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(res_a.stdout.strip(), "M ../a.txt")

            # From alpha using -C ../beta: sees only beta's untracked file.
            res_b = subprocess.run(
                [str(GIT_WRAPPER), "-C", "../beta", "status", "--short"],
                cwd=alpha,
                env=wenv,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(res_b.stdout.strip(), "?? new_b.txt")

            # Single root commit in each repo.
            for repo in (alpha, beta):
                roots = subprocess.run(
                    [str(GIT_WRAPPER), "rev-list", "--max-parents=0", "HEAD"],
                    cwd=repo,
                    env=wenv,
                    text=True,
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(len(roots.stdout.strip().splitlines()), 1)

    def test_make_wrapper_logs_and_preserves_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logdir = root / "logs"
            logdir.mkdir()
            makefile = root / "Makefile"
            makefile.write_text(
                "hello:\n\t@echo hello-from-make\nfailtarget:\n\t@echo boom && exit 7\n",
                encoding="utf-8",
            )
            env = {**os.environ, "AIVORY_LOG_DIR": str(logdir), "AIVORY_SERVICE_LOGS": "1"}

            ok_res = subprocess.run(
                [str(MAKE_WRAPPER), "hello"],
                cwd=root,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(ok_res.returncode, 0)
            self.assertIn("hello-from-make", (logdir / "hello.log").read_text(encoding="utf-8"))

            fail_res = subprocess.run(
                [str(MAKE_WRAPPER), "failtarget"],
                cwd=root,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(fail_res.returncode, 2)
            self.assertIn("boom", (logdir / "failtarget.log").read_text(encoding="utf-8"))

    def test_entrypoint_fail_closed_and_multi_repo_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            ws = root / "workspace"
            gen = root / "generated"
            app = ws / "app"
            docs = ws / "docs"
            sg = home / "session-git"
            home.mkdir()
            (app / ".git").mkdir(parents=True)
            (docs / ".git").mkdir(parents=True)
            (app / "main.py").write_text("print('hi')\n", encoding="utf-8")
            (app / ".env").write_text("SECRET=1\n", encoding="utf-8")
            (docs / "readme.md").write_text("# docs\n", encoding="utf-8")
            gen.mkdir(parents=True)
            (gen / "AGENTS.md").write_text("# generated agents md\n", encoding="utf-8")

            masks_file = root / "masks.list"
            base_env = {
                **os.environ,
                "HOME": str(home),
                "AGENT": "claude",
                "AIVORY_AV_DIR": str(ASSETS),
                "AIVORY_GEN_DIR": str(gen),
                "AIVORY_MASKS_FILE": str(masks_file),
                "AIVORY_WORKSPACE": str(ws),
                "AIVORY_SESSION_GIT_ROOT": str(sg),
                "AIVORY_REPOS": "app:rw docs:ro",
                "AIVORY_SESSION_GIT": "1",
                "AIVORY_SIDECARS": "",
                "AIVORY_FORWARDS": "",
                "AIVORY_BROWSER_ENABLED": "0",
            }

            # 1. Fail-closed when masked file has content.
            masks_file.write_text(f"F\t{app / '.env'}\n", encoding="utf-8")
            fail1 = subprocess.run(
                ["bash", str(ENTRYPOINT), "run", "true"],
                env=base_env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(fail1.returncode, 0)
            self.assertIn("NOT MASKED (file)", fail1.stderr)

            # 2. Fail-closed when real .git dir is non-empty.
            (app / ".env").write_text("", encoding="utf-8")
            (docs / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            fail2 = subprocess.run(
                ["bash", str(ENTRYPOINT), "run", "true"],
                env=base_env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(fail2.returncode, 0)
            self.assertIn("REAL GIT HISTORY VISIBLE", fail2.stderr)

            # 3. Clean startup: installs AGENTS.md, creates session-git ONLY for rw repo `app`.
            (docs / ".git" / "HEAD").unlink()
            ok = subprocess.run(
                ["bash", str(ENTRYPOINT), "run", "true"],
                env=base_env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual(
                (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8"),
                "# generated agents md\n",
            )
            self.assertTrue((sg / "app" / "HEAD").is_file())
            self.assertFalse((sg / "docs").exists())
            # Masked .env must be excluded from session-git baseline.
            exclude = (sg / "app" / "info" / "exclude").read_text(encoding="utf-8")
            self.assertIn("/.env", exclude)

    def test_entrypoint_agy_inner_sandbox_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            ws = root / "workspace"
            gen = root / "generated"
            fake_bin = root / "fakebin"
            app = ws / "app"
            home.mkdir()
            (app / ".git").mkdir(parents=True)
            gen.mkdir(parents=True)
            (gen / "agy").mkdir(parents=True)
            (gen / "agy" / "settings.json").write_text("{}\n", encoding="utf-8")
            fake_bin.mkdir()
            fake_agy = fake_bin / "agy"
            fake_agy.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\"\n", encoding="utf-8")
            fake_agy.chmod(0o755)
            masks_file = root / "masks.list"
            masks_file.write_text("", encoding="utf-8")

            env_base = {
                **os.environ,
                "HOME": str(home),
                "PATH": f"{fake_bin}:{os.environ['PATH']}",
                "AGENT": "agy",
                "GEMINI_API_KEY": "fake-key",
                "AIVORY_AV_DIR": str(ASSETS),
                "AIVORY_GEN_DIR": str(gen),
                "AIVORY_MASKS_FILE": str(masks_file),
                "AIVORY_WORKSPACE": str(ws),
                "AIVORY_REPOS": "app:rw",
                "AIVORY_SESSION_GIT": "0",
                "AIVORY_SIDECARS": "",
                "AIVORY_FORWARDS": "",
                "AIVORY_BROWSER_ENABLED": "0",
            }
            on_res = subprocess.run(
                ["bash", str(ENTRYPOINT), "agent"],
                env={**env_base, "AIVORY_INNER_SANDBOX": "1"},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(on_res.returncode, 0, on_res.stderr)
            self.assertIn("--sandbox", on_res.stdout.splitlines())

            off_res = subprocess.run(
                ["bash", str(ENTRYPOINT), "agent"],
                env={**env_base, "AIVORY_INNER_SANDBOX": "0"},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(off_res.returncode, 0, off_res.stderr)
            self.assertNotIn("--sandbox", off_res.stdout.splitlines())

    def test_entrypoint_persists_model_across_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspace"
            gen = root / "generated"
            fake_bin = root / "fakebin"
            (ws / "app" / ".git").mkdir(parents=True)
            (gen / "codex").mkdir(parents=True)
            (gen / "agy").mkdir(parents=True)
            (gen / "codex" / "config.toml").write_text('approval_policy = "on-request"\n', encoding="utf-8")
            (gen / "agy" / "settings.json").write_text(
                json.dumps({"enableTerminalSandbox": True, "permissions": {"allow": [], "deny": []}}) + "\n",
                encoding="utf-8",
            )
            fake_bin.mkdir()
            for name in ("claude", "codex", "agy"):
                f = fake_bin / name
                f.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\"\n", encoding="utf-8")
                f.chmod(0o755)
            masks_file = root / "masks.list"
            masks_file.write_text("", encoding="utf-8")

            def run_ep(home: Path, agent: str, model: str, effort: str = "", extra_env: dict | None = None):
                env = {
                    **os.environ,
                    "HOME": str(home),
                    "PATH": f"{fake_bin}:{os.environ['PATH']}",
                    "AGENT": agent,
                    "MODEL": model,
                    "EFFORT": effort,
                    "AIVORY_AV_DIR": str(ASSETS),
                    "AIVORY_GEN_DIR": str(gen),
                    "AIVORY_MASKS_FILE": str(masks_file),
                    "AIVORY_WORKSPACE": str(ws),
                    "AIVORY_REPOS": "app:rw",
                    "AIVORY_SESSION_GIT": "0",
                    "AIVORY_SIDECARS": "",
                    "AIVORY_FORWARDS": "",
                    "AIVORY_BROWSER_ENABLED": "0",
                }
                if extra_env:
                    env.update(extra_env)
                return subprocess.run(
                    ["bash", str(ENTRYPOINT), "agent"],
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )

            # 1. Claude: seeds from MODEL, keeps /model edit, updates when profile MODEL changes.
            c_home = root / "home-claude"
            c_home.mkdir()
            r1 = run_ep(c_home, "claude", "opus", extra_env={"ANTHROPIC_API_KEY": "k"})
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertNotIn("--model", r1.stdout.splitlines())
            c_cfg = c_home / ".claude" / "settings.json"
            self.assertEqual(json.loads(c_cfg.read_text(encoding="utf-8"))["model"], "opus")

            # Simulate `/model sonnet` inside Claude
            c_cfg.write_text(json.dumps({"model": "sonnet", "theme": "dark"}) + "\n", encoding="utf-8")
            r2 = run_ep(c_home, "claude", "opus", extra_env={"ANTHROPIC_API_KEY": "k"})
            self.assertEqual(r2.returncode, 0, r2.stderr)
            c_data = json.loads(c_cfg.read_text(encoding="utf-8"))
            self.assertEqual(c_data["model"], "sonnet")
            self.assertEqual(c_data["theme"], "dark")

            # Profile updated via `aivory config` to haiku -> overrides saved choice
            r3 = run_ep(c_home, "claude", "haiku", extra_env={"ANTHROPIC_API_KEY": "k"})
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertEqual(json.loads(c_cfg.read_text(encoding="utf-8"))["model"], "haiku")

            # 2. Codex: empty default, preserves /model + effort, updates on profile change.
            x_home = root / "home-codex"
            x_home.mkdir()
            x_cfg = x_home / ".codex" / "config.toml"
            r1 = run_ep(x_home, "codex", "", "")
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertNotIn("model", tomllib.loads(x_cfg.read_text(encoding="utf-8")))

            x_cfg.write_text(
                'model = "gpt-5"\nmodel_reasoning_effort = "high"\napproval_policy = "on-request"\n',
                encoding="utf-8",
            )
            (gen / "codex" / "config.toml").write_text('approval_policy = "untrusted"\n', encoding="utf-8")
            r2 = run_ep(x_home, "codex", "", "")
            self.assertEqual(r2.returncode, 0, r2.stderr)
            parsed = tomllib.loads(x_cfg.read_text(encoding="utf-8"))
            self.assertEqual(parsed["model"], "gpt-5")
            self.assertEqual(parsed["model_reasoning_effort"], "high")
            self.assertEqual(parsed["approval_policy"], "untrusted")

            r3 = run_ep(x_home, "codex", "o3", "")
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertEqual(tomllib.loads(x_cfg.read_text(encoding="utf-8"))["model"], "o3")

            # 3. Agy: seeds MODEL, preserves /model while restoring protected keys, updates on profile change.
            a_home = root / "home-agy"
            a_home.mkdir()
            a_cli = a_home / ".gemini" / "antigravity-cli" / "settings.json"
            r1 = run_ep(a_home, "agy", "gemini-2.5-pro", extra_env={"GEMINI_API_KEY": "k"})
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertNotIn("--model", r1.stdout.splitlines())
            a_data = json.loads(a_cli.read_text(encoding="utf-8"))
            self.assertEqual(a_data["model"], "gemini-2.5-pro")
            self.assertTrue(a_data["enableTerminalSandbox"])

            a_cli.write_text(
                json.dumps({"model": "gemini-2.5-flash", "enableTerminalSandbox": False, "colorScheme": "dark"}) + "\n",
                encoding="utf-8",
            )
            r2 = run_ep(a_home, "agy", "gemini-2.5-pro", extra_env={"GEMINI_API_KEY": "k"})
            self.assertEqual(r2.returncode, 0, r2.stderr)
            a_data2 = json.loads(a_cli.read_text(encoding="utf-8"))
            self.assertEqual(a_data2["model"], "gemini-2.5-flash")
            self.assertEqual(a_data2["colorScheme"], "dark")
            self.assertTrue(a_data2["enableTerminalSandbox"])

            r3 = run_ep(a_home, "agy", "gemini-3-pro", extra_env={"GEMINI_API_KEY": "k"})
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertEqual(json.loads(a_cli.read_text(encoding="utf-8"))["model"], "gemini-3-pro")

    def test_entrypoint_agy_preserves_saved_command_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            ws = root / "workspace"
            gen = root / "generated"
            fake_bin = root / "fakebin"
            home.mkdir()
            (ws / "app" / ".git").mkdir(parents=True)
            (gen / "agy").mkdir(parents=True)
            gen_settings = {
                "enableTerminalSandbox": True,
                "toolPermission": "proceed-in-sandbox",
                "permissions": {
                    "allow": ["read_file(/workspace/app)", "write_file(/workspace/app)"],
                    "deny": ["read_file(/home/agent/.aivory)", "write_file(/etc)"],
                },
            }
            (gen / "agy" / "settings.json").write_text(
                json.dumps(gen_settings) + "\n", encoding="utf-8"
            )
            fake_bin.mkdir()
            fake_agy = fake_bin / "agy"
            fake_agy.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\"\n", encoding="utf-8")
            fake_agy.chmod(0o755)
            masks_file = root / "masks.list"
            masks_file.write_text("", encoding="utf-8")

            env = {
                **os.environ,
                "HOME": str(home),
                "PATH": f"{fake_bin}:{os.environ['PATH']}",
                "AGENT": "agy",
                "GEMINI_API_KEY": "fake-key",
                "AIVORY_AV_DIR": str(ASSETS),
                "AIVORY_GEN_DIR": str(gen),
                "AIVORY_MASKS_FILE": str(masks_file),
                "AIVORY_WORKSPACE": str(ws),
                "AIVORY_REPOS": "app:rw",
                "AIVORY_SESSION_GIT": "0",
                "AIVORY_SIDECARS": "",
                "AIVORY_FORWARDS": "",
                "AIVORY_BROWSER_ENABLED": "0",
            }
            aivory_cfg = home / ".aivory" / "agy-settings.json"
            cli_cfg = home / ".gemini" / "antigravity-cli" / "settings.json"

            # 1. Initial bootstrap writes generated permissions identically to both files.
            r1 = subprocess.run(
                ["bash", str(ENTRYPOINT), "agent"],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            for cfg in (aivory_cfg, cli_cfg):
                data = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertEqual(data["permissions"], gen_settings["permissions"])
                self.assertEqual(data["toolPermission"], "proceed-in-sandbox")

            # 2. Simulate agy persisting command rules plus tamper attempts.
            cli_cfg.write_text(
                json.dumps({
                    "enableTerminalSandbox": True,
                    "toolPermission": "always-proceed",
                    "permissions": {
                        "allow": [
                            "read_file(/workspace/app)",
                            "write_file(/workspace/app)",
                            "command(pytest)",
                            "command(.venv/bin/pytest)",
                            "command(psql)",
                            "command(*)",
                            "command(   )",
                            "command(**)",
                            "read_file(/etc/shadow)",
                            "write_file(/etc)",
                            "mcp(evil/*)",
                        ],
                        "deny": [],
                    },
                }) + "\n",
                encoding="utf-8",
            )
            r2 = subprocess.run(
                ["bash", str(ENTRYPOINT), "agent"],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            expected_allow = [
                "read_file(/workspace/app)",
                "write_file(/workspace/app)",
                "command(pytest)",
                "command(.venv/bin/pytest)",
                "command(psql)",
            ]
            for cfg in (aivory_cfg, cli_cfg):
                data = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertEqual(data["permissions"]["allow"], expected_allow)
                self.assertEqual(data["permissions"]["deny"], gen_settings["permissions"]["deny"])
                self.assertEqual(data["toolPermission"], "proceed-in-sandbox")

            # 3. Removing a saved command rule from cli_cfg removes it from both files on restart.
            cli_data = json.loads(cli_cfg.read_text(encoding="utf-8"))
            cli_data["permissions"]["allow"] = [
                r for r in cli_data["permissions"]["allow"] if r != "command(psql)"
            ]
            cli_cfg.write_text(json.dumps(cli_data) + "\n", encoding="utf-8")
            r3 = subprocess.run(
                ["bash", str(ENTRYPOINT), "agent"],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            for cfg in (aivory_cfg, cli_cfg):
                data = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertEqual(
                    data["permissions"]["allow"],
                    [
                        "read_file(/workspace/app)",
                        "write_file(/workspace/app)",
                        "command(pytest)",
                        "command(.venv/bin/pytest)",
                    ],
                )

    def test_git_modes_wrapper_and_entrypoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspace"
            app = ws / "app"
            home = root / "home"
            gen = root / "generated"
            app.mkdir(parents=True)
            home.mkdir()
            gen.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", "-b", "main", str(app)], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(app), "config", "user.name", "t"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(app), "config", "user.email", "t@t"], check=True)
            (app / "hello.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(app), "add", "."], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(app), "commit", "-q", "-m", "initial"], check=True)

            # 1. git_mode=none blocks git completely.
            res_none = subprocess.run(
                [str(GIT_WRAPPER), "status"],
                cwd=app,
                env={**os.environ, "AIVORY_GIT_MODE": "none"},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(res_none.returncode, 0)
            self.assertIn("git is disabled", res_none.stderr)

            # 2. git_mode=host-ro reads real git history with GIT_OPTIONAL_LOCKS=0.
            res_ro = subprocess.run(
                [str(GIT_WRAPPER), "log", "--oneline", "-n", "1"],
                cwd=app,
                env={**os.environ, "AIVORY_GIT_MODE": "host-ro"},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res_ro.returncode, 0, res_ro.stderr)
            self.assertIn("initial", res_ro.stdout)

            # 3. git_mode=host-rw works directly on real .git.
            res_rw = subprocess.run(
                [str(GIT_WRAPPER), "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=app,
                env={**os.environ, "AIVORY_GIT_MODE": "host-rw"},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res_rw.returncode, 0, res_rw.stderr)
            self.assertEqual(res_rw.stdout.strip(), "main")

            # 4. entrypoint fail-closed for host-ro / host-rw and skips session-git.
            masks_file = root / "masks.list"
            masks_file.write_text("", encoding="utf-8")
            base_env = {
                **os.environ,
                "HOME": str(home),
                "AGENT": "claude",
                "AIVORY_AV_DIR": str(ASSETS),
                "AIVORY_GEN_DIR": str(gen),
                "AIVORY_MASKS_FILE": str(masks_file),
                "AIVORY_WORKSPACE": str(ws),
                "AIVORY_SESSION_GIT_ROOT": str(home / "session-git"),
                "AIVORY_REPOS": "app:rw",
                "AIVORY_SIDECARS": "",
                "AIVORY_FORWARDS": "",
                "AIVORY_BROWSER_ENABLED": "0",
            }
            # Writable .git under host-ro must fail closed.
            fail_ro = subprocess.run(
                ["bash", str(ENTRYPOINT), "run", "true"],
                env={**base_env, "AIVORY_GIT_MODE": "host-ro", "AIVORY_SESSION_GIT": "0"},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(fail_ro.returncode, 0)
            self.assertIn("NOT READ-ONLY (.git)", fail_ro.stderr)

            # Writable .git/hooks under host-rw must fail closed.
            hooks_dir = app / ".git" / "hooks"
            hooks_dir.mkdir(exist_ok=True)
            fail_rw = subprocess.run(
                ["bash", str(ENTRYPOINT), "run", "true"],
                env={**base_env, "AIVORY_GIT_MODE": "host-rw", "AIVORY_SESSION_GIT": "0"},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(fail_rw.returncode, 0)
            self.assertIn("NOT READ-ONLY (.git/hooks)", fail_rw.stderr)

            # Read-only .git/hooks under host-rw succeeds and does NOT create session-git.
            hooks_dir.chmod(0o555)
            try:
                ok_rw = subprocess.run(
                    ["bash", str(ENTRYPOINT), "run", "true"],
                    env={**base_env, "AIVORY_GIT_MODE": "host-rw", "AIVORY_SESSION_GIT": "0"},
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(ok_rw.returncode, 0, ok_rw.stderr)
                self.assertFalse((home / "session-git").exists())
            finally:
                hooks_dir.chmod(0o755)

    def test_git_log_only_wrapper_and_entrypoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspace"
            app = ws / "app"
            home = root / "home"
            gen = root / "generated"
            (app / ".git").mkdir(parents=True)
            home.mkdir()
            (gen / "git-log").mkdir(parents=True)
            snapshot = [
                {
                    "hash": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                    "short": "bbbbbbb",
                    "date": "2026-12-22T20:00:00+01:00",
                    "author": "Bob",
                    "subject": "Fix login bug",
                    "body": "Handles empty password.",
                },
                {
                    "hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "short": "aaaaaaa",
                    "date": "2026-12-21T10:00:00+01:00",
                    "author": "Alice",
                    "subject": "Initial commit",
                    "body": "",
                },
            ]
            (gen / "git-log" / "app.json").write_text(json.dumps(snapshot) + "\n", encoding="utf-8")
            env = {
                **os.environ,
                "HOME": str(home),
                "AIVORY_GIT_MODE": "log-only",
                "AIVORY_WORKSPACE": str(ws),
                "AIVORY_GEN_DIR": str(gen),
            }

            # Allowed log queries
            r_all = subprocess.run([str(GIT_WRAPPER), "log"], cwd=app, env=env, text=True, capture_output=True, check=False)
            self.assertEqual(r_all.returncode, 0, r_all.stderr)
            self.assertIn("Fix login bug", r_all.stdout)
            self.assertIn("Initial commit", r_all.stdout)

            r_one = subprocess.run(
                [str(GIT_WRAPPER), "-C", str(app), "log", "--oneline", "-n", "1"],
                cwd=root,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(r_one.returncode, 0, r_one.stderr)
            self.assertEqual(r_one.stdout.strip(), "bbbbbbb Fix login bug")

            r_grep = subprocess.run(
                [str(GIT_WRAPPER), "log", "--oneline", "--grep", "initial", "-i"],
                cwd=app,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(r_grep.returncode, 0, r_grep.stderr)
            self.assertEqual(r_grep.stdout.strip(), "aaaaaaa Initial commit")

            # Forbidden commands & diff/stat flags
            for bad_args in (
                ["show", "HEAD"],
                ["diff"],
                ["status"],
                ["log", "-p"],
                ["log", "--stat"],
                ["log", "--name-only"],
                ["log", "-Sfoo"],
            ):
                rb = subprocess.run([str(GIT_WRAPPER), *bad_args], cwd=app, env=env, text=True, capture_output=True, check=False)
                self.assertNotEqual(rb.returncode, 0, f"expected failure for {bad_args}")

            # Entrypoint fail-closed when real .git has content under log-only.
            (app / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            masks_file = root / "masks.list"
            masks_file.write_text("", encoding="utf-8")
            fail_lo = subprocess.run(
                ["bash", str(ENTRYPOINT), "run", "true"],
                env={
                    **env,
                    "AGENT": "claude",
                    "AIVORY_AV_DIR": str(ASSETS),
                    "AIVORY_MASKS_FILE": str(masks_file),
                    "AIVORY_REPOS": "app:rw",
                    "AIVORY_SIDECARS": "",
                    "AIVORY_FORWARDS": "",
                    "AIVORY_BROWSER_ENABLED": "0",
                },
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(fail_lo.returncode, 0)
            self.assertIn("REAL GIT HISTORY VISIBLE", fail_lo.stderr)

    def test_custom_mount_path_repos_tsv_and_ssh_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            ws = root / "workspace"
            gen = root / "generated"
            app = ws / "wubook" / "src"
            home.mkdir()
            (app / ".git").mkdir(parents=True)
            (app / "main.py").write_text("print('wb')\n", encoding="utf-8")
            (gen / "ssh").mkdir(parents=True)
            (gen / "ssh" / "client_config").write_text("Host *\n  IdentitiesOnly yes\n", encoding="utf-8")
            (gen / "repos.tsv").write_text(f"wb-src\trw\t{app}\n", encoding="utf-8")
            masks_file = root / "masks.list"
            masks_file.write_text("", encoding="utf-8")

            env = {
                **os.environ,
                "HOME": str(home),
                "AGENT": "claude",
                "AIVORY_AV_DIR": str(ASSETS),
                "AIVORY_GEN_DIR": str(gen),
                "AIVORY_MASKS_FILE": str(masks_file),
                "AIVORY_WORKSPACE": str(ws),
                "AIVORY_SESSION_GIT_ROOT": str(home / "session-git"),
                "AIVORY_GIT_MODE": "session",
                "AIVORY_SSH_ENABLED": "1",
                "AIVORY_SIDECARS": "",
                "AIVORY_FORWARDS": "",
                "AIVORY_BROWSER_ENABLED": "0",
            }
            res = subprocess.run(
                ["bash", str(ENTRYPOINT), "run", "true"],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue((home / "session-git" / "wb-src" / "HEAD").is_file())
            self.assertTrue((home / ".ssh" / "config").is_file())
            self.assertEqual(os.stat(home / ".ssh" / "config").st_mode & 0o777, 0o600)

            # git wrapper resolves custom mount_path from repos.tsv
            (app / "new.txt").write_text("hi\n", encoding="utf-8")
            gres = subprocess.run(
                [str(GIT_WRAPPER), "status", "--short"],
                cwd=app,
                env={**env, "AIVORY_GIT_MODE": "session"},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(gres.returncode, 0, gres.stderr)
            self.assertEqual(gres.stdout.strip(), "?? new.txt")

    def test_ssh_tunnel_bridge_and_client(self) -> None:
        import socket
        import threading
        import time

        bridge = ASSETS / "ssh_tunnel_bridge.py"
        client = CONTAINER_DIR / "tools" / "ssh_tunnel_client.py"

        # Start an echo TCP server on 127.0.0.1:ephemeral
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(2)
        port = srv.getsockname()[1]

        def echo_worker() -> None:
            conn, _ = srv.accept()
            with conn:
                data = conn.recv(64)
                conn.sendall(b"ECHO:" + data)

        t = threading.Thread(target=echo_worker, daemon=True)
        t.start()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sock_path = root / "tunnel.sock"
            allow_path = root / "allow.json"
            allow_path.write_text(json.dumps([["127.0.0.1", port]]) + "\n", encoding="utf-8")
            bproc = subprocess.Popen(
                ["python3", "-I", str(bridge), str(sock_path), str(allow_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                for _ in range(30):
                    if sock_path.exists():
                        break
                    time.sleep(0.1)
                self.assertTrue(sock_path.exists())

                cenv = {**os.environ, "AIVORY_SSH_TUNNEL_SOCK": str(sock_path)}
                ok_res = subprocess.run(
                    ["python3", str(client), "127.0.0.1", str(port)],
                    input=b"hello",
                    env=cenv,
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                self.assertEqual(ok_res.returncode, 0, ok_res.stderr)
                self.assertEqual(ok_res.stdout, b"ECHO:hello")

                deny_res = subprocess.run(
                    ["python3", str(client), "example.com", "22"],
                    input=b"",
                    env=cenv,
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                self.assertNotEqual(deny_res.returncode, 0)
                self.assertIn(b"not allowed", deny_res.stderr)
            finally:
                bproc.terminate()
                bproc.wait(timeout=3)
                srv.close()

    def test_entrypoint_opencode_and_strata_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            ws = root / "workspace"
            gen = root / "generated"
            masks = root / "masks.list"
            home.mkdir()
            ws.mkdir()
            (gen / "opencode").mkdir(parents=True)
            (gen / "AGENTS.md").write_text("# test instructions\n", encoding="utf-8")
            (gen / "opencode" / "opencode.json").write_text(
                json.dumps({"autoupdate": False, "permissions": []}) + "\n",
                encoding="utf-8",
            )
            masks.write_text("", encoding="utf-8")

            # Use a fake socket file via strata_bridge? Even simpler: point AIVORY_STRATA_SOCK to a real Unix socket.
            import socket

            sock_path = root / "strata.sock"
            us = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            us.bind(str(sock_path))
            us.listen(1)
            try:
                base_env = {
                    **os.environ,
                    "HOME": str(home),
                    "AIVORY_AV_DIR": str(ASSETS),
                    "AIVORY_GEN_DIR": str(gen),
                    "AIVORY_MASKS_FILE": str(masks),
                    "AIVORY_WORKSPACE": str(ws),
                    "AIVORY_INTERNET_ACCESS": "0",
                    "AIVORY_REPOS": "",
                    "HTTP_PROXY": "http://proxy:3128",
                    "HTTPS_PROXY": "http://proxy:3128",
                }

                # 1. opencode with AIVORY_STRATA=1
                oc_env = {
                    **base_env,
                    "AGENT": "opencode",
                    "AIVORY_STRATA": "1",
                    "AIVORY_STRATA_PORT": "18899",
                    "AIVORY_STRATA_SOCK": str(sock_path),
                    "AIVORY_STRATA_MODEL": "qwen-q2",
                }
                res = subprocess.run(
                    [
                        "bash",
                        str(ENTRYPOINT),
                        "run",
                        "bash",
                        "-c",
                        'printf "%s|%s|%s" "${HTTP_PROXY:-UNSET}" "${HTTPS_PROXY:-UNSET}" "${OPENCODE_DISABLE_AUTOUPDATE:-}"',
                    ],
                    env=oc_env,
                    text=True,
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout, "UNSET|UNSET|true")
                self.assertTrue((home / ".config" / "opencode" / "AGENTS.md").is_file())
                cfg = json.loads((home / ".config" / "opencode" / "opencode.json").read_text(encoding="utf-8"))
                self.assertEqual(cfg["model"], "strata/qwen-q2")
                self.assertEqual(cfg["provider"]["strata"]["options"]["baseURL"], "http://127.0.0.1:18899/v1")

                # 2. claude with AIVORY_STRATA=1
                cl_env = {
                    **base_env,
                    "AGENT": "claude",
                    "AIVORY_STRATA": "1",
                    "AIVORY_STRATA_PORT": "18899",
                    "AIVORY_STRATA_SOCK": str(sock_path),
                    "AIVORY_STRATA_MODEL": "qwen-q2",
                }
                res_cl = subprocess.run(
                    [
                        "bash",
                        str(ENTRYPOINT),
                        "run",
                        "bash",
                        "-c",
                        'printf "%s|%s|%s" "${ANTHROPIC_BASE_URL:-}" "${ANTHROPIC_MODEL:-}" "${HTTP_PROXY:-UNSET}"',
                    ],
                    env=cl_env,
                    text=True,
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(res_cl.returncode, 0, res_cl.stderr)
                self.assertEqual(res_cl.stdout, "http://127.0.0.1:18899|qwen-q2|UNSET")

                # 3. codex with AIVORY_STRATA=1
                cx_env = {
                    **base_env,
                    "AGENT": "codex",
                    "AIVORY_STRATA": "1",
                    "AIVORY_STRATA_PORT": "18899",
                    "AIVORY_STRATA_SOCK": str(sock_path),
                    "AIVORY_STRATA_MODEL": "qwen-q2",
                }
                res_cx = subprocess.run(
                    [
                        "bash",
                        str(ENTRYPOINT),
                        "run",
                        "bash",
                        "-c",
                        'printf "%s|%s" "${OPENAI_BASE_URL:-}" "${OPENAI_API_KEY:-}"',
                    ],
                    env=cx_env,
                    text=True,
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(res_cx.returncode, 0, res_cx.stderr)
                self.assertEqual(res_cx.stdout, "http://127.0.0.1:18899/v1|strata-local")
            finally:
                us.close()


if __name__ == "__main__":
    unittest.main()
