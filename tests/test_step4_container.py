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


if __name__ == "__main__":
    unittest.main()
