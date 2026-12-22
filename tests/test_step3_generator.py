"""Unit tests for Step 3: dynamic Dockerfile, compose.yml, policies, guards, and AGENTS.md."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

import yaml

from aivory.generator import (
    generate_all,
    render_agents_md,
    render_dockerfile,
)
from aivory.masks import generate_masks
from aivory.schema import (
    AgentConfig,
    FeaturesConfig,
    MaskConfig,
    Profile,
    RepoConfig,
    ResourcesConfig,
    ServiceConfig,
    ToolchainConfig,
    default_profile,
)


def _run_guard(script: Path, payload: dict) -> dict:
    proc = subprocess.run(
        ["python3", str(script)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


class TestGenerator(unittest.TestCase):
    def test_minimal_single_repo_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            state = root / "state"

            profile = default_profile("minimal", repos=[RepoConfig(path=str(repo), name="app")])
            profile.features.browser_live = False
            profile.features.persistent_memory = False

            art = generate_all(profile, state)
            df = art.dockerfile_path.read_text(encoding="utf-8")
            self.assertIn("AS node", df)
            self.assertIn("@anthropic-ai/claude-code@latest", df)
            self.assertNotIn("AS golang", df)
            self.assertNotIn("rustup", df)
            self.assertNotIn("AS agy", df)
            self.assertNotIn("@playwright/mcp", df)

            compose = yaml.safe_load(art.compose_path.read_text(encoding="utf-8"))
            self.assertEqual(compose["name"], "aivory-minimal")
            self.assertEqual(compose["x-podman"], {"in_pod": False})
            self.assertEqual(set(compose["services"]), {"proxy-claude", "claude"})
            self.assertNotIn("net_svc", compose["networks"])
            self.assertEqual(compose["services"]["claude"]["working_dir"], "/workspace/app")

            mcp = json.loads((art.generated_dir / "claude" / "managed-mcp.json").read_text(encoding="utf-8"))
            self.assertEqual(mcp["mcpServers"], {})

            agents_md = art.agents_md_path.read_text(encoding="utf-8")
            self.assertIn("`app`", agents_md)
            self.assertNotIn("playwright", agents_md.lower())

    def test_full_multi_repo_profile_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = root / "backend"
            docs = root / "docs"
            init_sql = root / "init_sql"
            backend.mkdir()
            docs.mkdir()
            init_sql.mkdir()
            state = root / "state"

            profile = Profile(
                name="fullstack",
                default_agent="claude",
                repos=[
                    RepoConfig(path=str(backend), name="backend", mode="rw", workdir="src"),
                    RepoConfig(path=str(docs), name="docs", mode="ro"),
                ],
                agents={
                    "claude": AgentConfig(enabled=True, version="latest", model="opus", effort="high"),
                    "codex": AgentConfig(enabled=True, version="latest", model="o3"),
                    "agy": AgentConfig(enabled=True, version="latest"),
                },
                toolchain=ToolchainConfig(
                    enabled=["python", "go", "rust", "php", "java", "pg-client"],
                    versions={"python": "3.13", "go": "1.24", "rust": "stable"},
                    extra_apt=["sqlite3"],
                    extra_pip=["httpx"],
                    extra_npm=["typescript"],
                    dockerfile_snippet="RUN echo custom-layer",
                ),
                services={
                    "postgres": ServiceConfig(
                        enabled=True,
                        user="dev",
                        password="dev",
                        databases=["app", "app_test"],
                        init_dir=str(init_sql),
                    ),
                    "mariadb": ServiceConfig(enabled=True),
                    "redis": ServiceConfig(enabled=True),
                    "mailpit": ServiceConfig(enabled=True),
                    "minio": ServiceConfig(enabled=True),
                },
                masks=MaskConfig(
                    extra_dir_names=["vault"],
                    extra_file_names=["*.tok"],
                ),
                resources=ResourcesConfig(mem_limit="0", cpus="0", pids_limit=0, tmp_size="2g"),
                features=FeaturesConfig(
                    session_git=True,
                    persistent_memory=True,
                    clipboard_images=True,
                    browser_live=True,
                    browser_port=6090,
                    browser_slowmo=200,
                    db_cli=True,
                    service_logs=True,
                ),
            )

            art = generate_all(profile, state)
            df = art.dockerfile_path.read_text(encoding="utf-8")
            for needle in (
                "AS node",
                "AS golang",
                "AS agy",
                "rustup",
                "php-cli",
                "default-jdk-headless",
                "postgresql-client",
                "sqlite3",
                "httpx",
                "typescript",
                "@playwright/mcp@",
                "@anthropic-ai/claude-code@latest",
                "@openai/codex@latest",
                "COPY --from=agy",
                "RUN echo custom-layer",
            ):
                self.assertIn(needle, df)

            compose = yaml.safe_load(art.compose_path.read_text(encoding="utf-8"))
            self.assertEqual(
                set(compose["services"]),
                {
                    "proxy-claude", "proxy-codex", "proxy-agy",
                    "claude", "codex", "agy",
                    "browser-view",
                    "postgres", "mariadb", "redis", "mailpit", "minio",
                },
            )
            claude_svc = compose["services"]["claude"]
            self.assertEqual(claude_svc["working_dir"], "/workspace")
            self.assertNotIn("pids_limit", claude_svc)
            self.assertNotIn("mem_limit", claude_svc)
            self.assertNotIn("cpus", claude_svc)
            self.assertIn(f"{backend.resolve()}:/workspace/backend", claude_svc["volumes"])
            self.assertIn(f"{docs.resolve()}:/workspace/docs:ro", claude_svc["volumes"])
            self.assertEqual(compose["services"]["browser-view"]["network_mode"], "pasta")
            self.assertTrue((art.generated_dir / "services" / "postgres-init.sh").is_file())
            self.assertIn("net_svc", compose["networks"])

            # Claude settings: rw allows Edit, ro does not.
            c_settings = json.loads((art.generated_dir / "claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertIn("Edit(//workspace/backend/**)", c_settings["permissions"]["allow"])
            self.assertNotIn("Edit(//workspace/docs/**)", c_settings["permissions"]["allow"])
            self.assertIn("mcp__playwright__*", c_settings["permissions"]["allow"])

            # Codex config: valid TOML with per-repo permissions.
            codex_cfg = tomllib.loads((art.generated_dir / "codex" / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(codex_cfg["permissions"]["aivory"]["filesystem"]["/workspace/backend"], "write")
            self.assertEqual(codex_cfg["permissions"]["aivory"]["filesystem"]["/workspace/docs"], "read")
            self.assertIn("playwright", codex_cfg["mcp_servers"])

            # Agy configs parse cleanly.
            agy_settings = json.loads((art.generated_dir / "agy" / "settings.json").read_text(encoding="utf-8"))
            self.assertIn("write_file(/workspace/backend)", agy_settings["permissions"]["allow"])
            self.assertNotIn("write_file(/workspace/docs)", agy_settings["permissions"]["allow"])
            self.assertIn("mcp(playwright/*)", agy_settings["permissions"]["allow"])
            json.loads((art.generated_dir / "agy" / "hooks.json").read_text(encoding="utf-8"))
            json.loads((art.generated_dir / "agy" / "mcp_config.json").read_text(encoding="utf-8"))

            # Execute generated claude/guard.py.
            c_guard = art.generated_dir / "claude" / "guard.py"
            res_deny = _run_guard(c_guard, {"tool_name": "Read", "tool_input": {"file_path": "/workspace/backend/.env"}})
            self.assertEqual(res_deny["hookSpecificOutput"]["permissionDecision"], "deny")
            res_custom = _run_guard(c_guard, {"tool_name": "Read", "tool_input": {"file_path": "/workspace/backend/api.tok"}})
            self.assertEqual(res_custom["hookSpecificOutput"]["permissionDecision"], "deny")
            res_allow = _run_guard(c_guard, {"tool_name": "Read", "tool_input": {"file_path": "/workspace/backend/app.py"}})
            self.assertEqual(res_allow, {})

            # Execute generated agy/guard.py.
            a_guard = art.generated_dir / "agy" / "guard.py"
            self.assertEqual(_run_guard(a_guard, {"toolCall": {"name": "search_web", "args": {}}})["decision"], "deny")
            self.assertEqual(
                _run_guard(a_guard, {"toolCall": {"name": "write_file", "args": {"Path": "/workspace/docs/a.md"}}})["decision"],
                "deny",
            )
            self.assertEqual(
                _run_guard(a_guard, {"toolCall": {"name": "write_file", "args": {"Path": "/workspace/backend/AGENTS.md"}}})["decision"],
                "deny",
            )
            self.assertEqual(
                _run_guard(a_guard, {"toolCall": {"name": "write_file", "args": {"Path": "/workspace/backend/app.py"}}})["decision"],
                "allow",
            )
            self.assertEqual(
                _run_guard(a_guard, {"toolCall": {"name": "write_file", "args": {"Path": "/home/agent/.gemini/config/rules/x.md"}}})["decision"],
                "allow",
            )
            self.assertEqual(
                _run_guard(a_guard, {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls", "BypassSandbox": True}}})["decision"],
                "ask",
            )

            # AGENTS.md reflects repos, services, and browser.
            agents_md = render_agents_md(profile)
            self.assertIn("`backend`", agents_md)
            self.assertIn("`docs`", agents_md)
            self.assertIn("`postgres`", agents_md)
            self.assertIn("Playwright MCP", agents_md)

    def test_podman_compose_dry_run(self) -> None:
        if not shutil.which("podman-compose"):
            self.skipTest("podman-compose not installed")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "proj"
            (repo / ".git").mkdir(parents=True)
            (repo / ".env").write_text("A=1\n", encoding="utf-8")
            state = root / "state"

            profile = default_profile("dryrun", repos=[RepoConfig(path=str(repo), name="proj")])
            profile.services["postgres"] = ServiceConfig(enabled=True)
            profile.services["redis"] = ServiceConfig(enabled=True)
            generate_masks(profile, state)
            generate_all(profile, state)

            cfg_proc = subprocess.run(
                ["podman-compose", "--dry-run", "-f", "compose.yml", "-f", "compose.masks.yml", "config"],
                cwd=state,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(cfg_proc.returncode, 0, cfg_proc.stderr)
            self.assertIn("/workspace/proj/.env", cfg_proc.stdout)
            self.assertIn("x-podman:", cfg_proc.stdout)

            bld_proc = subprocess.run(
                ["podman-compose", "--dry-run", "-f", "compose.yml", "-f", "compose.masks.yml", "build", "claude"],
                cwd=state,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(bld_proc.returncode, 0, bld_proc.stderr)

    def test_single_sql_init_file_mount(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "proj"
            repo.mkdir()
            schema = root / "schema.sql"
            schema.write_text("CREATE TABLE t(id int);\n", encoding="utf-8")
            state = root / "state"

            # Single-DB postgres + mariadb with a single .sql file.
            p_single = default_profile("singleinit", repos=[RepoConfig(path=str(repo), name="proj")])
            p_single.services["postgres"] = ServiceConfig(enabled=True, init_dir=str(schema))
            p_single.services["mariadb"] = ServiceConfig(enabled=True, init_dir=str(schema))
            art1 = generate_all(p_single, state)
            c1 = yaml.safe_load(art1.compose_path.read_text(encoding="utf-8"))
            self.assertIn(
                f"{schema.resolve()}:/docker-entrypoint-initdb.d/schema.sql:ro",
                c1["services"]["postgres"]["volumes"],
            )
            self.assertIn(
                f"{schema.resolve()}:/docker-entrypoint-initdb.d/schema.sql:ro",
                c1["services"]["mariadb"]["volumes"],
            )

            # Multi-DB postgres with a single .sql file.
            p_multi = default_profile("multiinit", repos=[RepoConfig(path=str(repo), name="proj")])
            p_multi.services["postgres"] = ServiceConfig(
                enabled=True,
                databases=["app", "app_test"],
                init_dir=str(schema),
            )
            art2 = generate_all(p_multi, state)
            c2 = yaml.safe_load(art2.compose_path.read_text(encoding="utf-8"))
            self.assertIn(
                f"{schema.resolve()}:/aivory-initdb/schema.sql:ro",
                c2["services"]["postgres"]["volumes"],
            )


if __name__ == "__main__":
    unittest.main()
