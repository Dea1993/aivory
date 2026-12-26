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
    MountConfig,
    NetworkConfig,
    Profile,
    RepoConfig,
    ResourcesConfig,
    SandboxConfig,
    ServiceConfig,
    SshConfig,
    StrataConfig,
    ToolchainConfig,
    default_profile,
)
from aivory.ssh import parse_ssh_config_hosts, resolve_ssh_allowed_targets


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

    def test_open_network_custom_sandbox_and_squid_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            state = root / "state"

            profile = default_profile("opennet", repos=[RepoConfig(path=str(repo), name="app", mode="rw")])
            profile.agents["codex"] = AgentConfig(enabled=True)
            profile.agents["agy"] = AgentConfig(enabled=True)
            profile.network = NetworkConfig(internet_access=True)
            profile.sandbox = SandboxConfig(
                enabled=True,
                auto_allow_bash=False,
                allow_unsandboxed_commands=False,
                approval_policy="untrusted",
                use_default_excluded_commands=False,
                excluded_commands=["uv *", "docker *"],
                allow_write=["/var/cache/pip"],
                deny_read=["/etc/shadow"],
                network_access=True,
                allowed_domains=["github.com", "*.npmjs.org"],
                allow_local_binding=True,
            )

            art = generate_all(profile, state)
            compose = yaml.safe_load(art.compose_path.read_text(encoding="utf-8"))
            c_svc = compose["services"]["claude"]
            self.assertIn("egress", c_svc["networks"])
            self.assertNotIn("net_claude", c_svc["networks"])
            self.assertNotIn("HTTPS_PROXY", c_svc["environment"])
            self.assertNotIn("HTTP_PROXY", c_svc["environment"])
            self.assertEqual(c_svc["environment"]["AIVORY_INTERNET_ACCESS"], "1")
            self.assertEqual(c_svc["environment"]["AIVORY_INNER_SANDBOX"], "1")
            self.assertEqual(c_svc["environment"]["AIVORY_SANDBOX_NETWORK"], "1")

            # Claude settings
            cs = json.loads((art.generated_dir / "claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertNotIn("WebFetch", cs["permissions"]["deny"])
            self.assertNotIn("WebSearch", cs["permissions"]["deny"])
            self.assertFalse(cs["sandbox"]["autoAllowBashIfSandboxed"])
            self.assertFalse(cs["sandbox"]["allowUnsandboxedCommands"])
            self.assertEqual(cs["sandbox"]["excludedCommands"], ["uv *", "docker *"])
            self.assertIn("/var/cache/pip", cs["sandbox"]["filesystem"]["allowWrite"])
            self.assertIn("/etc/shadow", cs["sandbox"]["filesystem"]["denyRead"])
            self.assertEqual(cs["sandbox"]["network"]["allowedDomains"], ["github.com", "*.npmjs.org"])
            self.assertTrue(cs["sandbox"]["network"]["strictAllowlist"])
            self.assertTrue(cs["sandbox"]["network"]["allowLocalBinding"])

            # Codex config & requirements
            codex_cfg = tomllib.loads((art.generated_dir / "codex" / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(codex_cfg["approval_policy"], "untrusted")
            self.assertEqual(codex_cfg["default_permissions"], "aivory")
            self.assertEqual(codex_cfg["web_search"], "live")
            self.assertEqual(codex_cfg["permissions"]["aivory"]["filesystem"]["/var/cache/pip"], "write")
            self.assertEqual(codex_cfg["permissions"]["aivory"]["filesystem"]["/etc/shadow"], "deny")
            self.assertEqual(codex_cfg["permissions"]["aivory"]["filesystem"]["/home/agent/.codex/auth.json"], "deny")
            self.assertTrue(codex_cfg["permissions"]["aivory"]["network"]["enabled"])
            self.assertEqual(
                codex_cfg["permissions"]["aivory"]["network"]["domains"],
                {"github.com": "allow", "*.npmjs.org": "allow"},
            )
            codex_req = tomllib.loads((art.generated_dir / "codex" / "requirements.toml").read_text(encoding="utf-8"))
            self.assertIn("untrusted", codex_req["allowed_approval_policies"])
            self.assertEqual(codex_req["allowed_sandbox_modes"], ["read-only", "workspace-write"])

            # Agy settings & guard
            agy_s = json.loads((art.generated_dir / "agy" / "settings.json").read_text(encoding="utf-8"))
            self.assertTrue(agy_s["enableTerminalSandbox"])
            self.assertEqual(agy_s["toolPermission"], "ask")
            self.assertIn("write_file(/var/cache/pip)", agy_s["permissions"]["allow"])
            self.assertIn("read_file(/etc/shadow)", agy_s["permissions"]["deny"])
            a_guard = art.generated_dir / "agy" / "guard.py"
            self.assertEqual(_run_guard(a_guard, {"toolCall": {"name": "search_web", "args": {}}})["decision"], "allow")
            self.assertEqual(
                _run_guard(a_guard, {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls", "BypassSandbox": True}}})["decision"],
                "deny",
            )
            self.assertEqual(
                _run_guard(a_guard, {"toolCall": {"name": "write_file", "args": {"Path": "/var/cache/pip/x"}}})["decision"],
                "allow",
            )
            self.assertEqual(
                _run_guard(a_guard, {"toolCall": {"name": "read_file", "args": {"Path": "/etc/shadow"}}})["decision"],
                "deny",
            )

            # AGENTS.md reflects open network
            agents_md = render_agents_md(profile)
            self.assertIn("Direct internet access is enabled", agents_md)
            self.assertIn("aivory --squid", agents_md)

            # Squid override artifact does not clobber compose.yml / generated/
            squid_art = generate_all(
                profile.with_squid_override(),
                state,
                compose_filename="compose.squid.yml",
                generated_subdir="generated-squid",
            )
            self.assertEqual(squid_art.compose_path.name, "compose.squid.yml")
            self.assertTrue(art.compose_path.is_file())
            self.assertTrue((state / "generated" / "claude" / "settings.json").is_file())
            sq_compose = yaml.safe_load(squid_art.compose_path.read_text(encoding="utf-8"))
            self.assertIn("net_claude", sq_compose["services"]["claude"]["networks"])
            self.assertEqual(sq_compose["services"]["claude"]["environment"]["HTTPS_PROXY"], "http://proxy:3128")
            self.assertEqual(sq_compose["services"]["claude"]["environment"]["AIVORY_INTERNET_ACCESS"], "0")
            self.assertEqual(sq_compose["services"]["claude"]["environment"]["AIVORY_SANDBOX_NETWORK"], "0")
            sq_cs = json.loads((squid_art.generated_dir / "claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertIn("WebFetch", sq_cs["permissions"]["deny"])
            self.assertEqual(sq_cs["sandbox"]["network"]["allowedDomains"], [])
            if shutil.which("podman-compose"):
                generate_masks(profile, state)
                for cf in ("compose.yml", "compose.squid.yml"):
                    proc = subprocess.run(
                        ["podman-compose", "--dry-run", "-f", cf, "-f", "compose.masks.yml", "config"],
                        cwd=state,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, f"{cf}: {proc.stderr}")

    def test_disabled_inner_sandbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            state = root / "state"

            profile = default_profile("nosbx", repos=[RepoConfig(path=str(repo), name="app")])
            profile.agents["codex"] = AgentConfig(enabled=True)
            profile.agents["agy"] = AgentConfig(enabled=True)
            profile.sandbox = SandboxConfig(enabled=False)

            art = generate_all(profile, state)
            compose = yaml.safe_load(art.compose_path.read_text(encoding="utf-8"))
            self.assertEqual(compose["services"]["claude"]["environment"]["AIVORY_INNER_SANDBOX"], "0")

            cs = json.loads((art.generated_dir / "claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertFalse(cs["sandbox"]["enabled"])
            self.assertFalse(cs["sandbox"]["failIfUnavailable"])

            codex_cfg = tomllib.loads((art.generated_dir / "codex" / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(codex_cfg["sandbox_mode"], "danger-full-access")
            self.assertNotIn("default_permissions", codex_cfg)
            codex_req = tomllib.loads((art.generated_dir / "codex" / "requirements.toml").read_text(encoding="utf-8"))
            self.assertIn("danger-full-access", codex_req["allowed_sandbox_modes"])

            agy_s = json.loads((art.generated_dir / "agy" / "settings.json").read_text(encoding="utf-8"))
            self.assertFalse(agy_s["enableTerminalSandbox"])
            self.assertEqual(agy_s["toolPermission"], "proceed-auto")
            a_guard = art.generated_dir / "agy" / "guard.py"
            self.assertEqual(
                _run_guard(a_guard, {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls", "BypassSandbox": True}}})["decision"],
                "allow",
            )
            self.assertIn("inner bubblewrap sandbox is disabled", render_agents_md(profile).lower())

    def test_git_modes_generator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()

            for gmode in ("host-ro", "host-rw", "none"):
                state = root / f"state-{gmode}"
                p = default_profile(f"gm-{gmode}", repos=[RepoConfig(path=str(repo), name="app", mode="rw")])
                p.agents["agy"] = AgentConfig(enabled=True)
                p.features.git_mode = gmode
                p.features.session_git = False
                art = generate_all(p, state)
                compose = yaml.safe_load(art.compose_path.read_text(encoding="utf-8"))
                env = compose["services"]["claude"]["environment"]
                self.assertEqual(env["AIVORY_GIT_MODE"], gmode)
                self.assertEqual(env["AIVORY_SESSION_GIT"], "0")

                cs = json.loads((art.generated_dir / "claude" / "settings.json").read_text(encoding="utf-8"))
                self.assertNotIn("/home/agent/session-git", cs["sandbox"]["filesystem"]["allowWrite"])
                a_guard = art.generated_dir / "agy" / "guard.py"
                self.assertEqual(
                    _run_guard(a_guard, {"toolCall": {"name": "write_file", "args": {"Path": "/workspace/app/.git/hooks/pre-commit"}}})["decision"],
                    "deny",
                )
                agents_md = render_agents_md(p)
                if gmode == "host-ro":
                    self.assertIn("Edit(//**/.git/**)", cs["permissions"]["deny"])
                    self.assertEqual(
                        _run_guard(a_guard, {"toolCall": {"name": "write_file", "args": {"Path": "/workspace/app/.git/config"}}})["decision"],
                        "deny",
                    )
                    self.assertIn("mounted read-only (`host-ro`)", agents_md)
                elif gmode == "host-rw":
                    self.assertIn("Edit(//**/.git/hooks/**)", cs["permissions"]["deny"])
                    self.assertNotIn("Edit(//**/.git/**)", cs["permissions"]["deny"])
                    self.assertIn("writable on `rw` repositories (`host-rw`)", agents_md)
                else:
                    self.assertIn('git_mode = "none"', agents_md)

            # log-only: emits metadata snapshot JSON with no file content or emails.
            lo_repo = root / "lorepo"
            lo_repo.mkdir()
            subprocess.run(["/usr/bin/git", "init", "-q", "-b", "main", str(lo_repo)], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(lo_repo), "config", "user.name", "Alice"], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(lo_repo), "config", "user.email", "alice@private.local"], check=True)
            (lo_repo / "secret.txt").write_text("TOP_SECRET_PAYLOAD_999\n", encoding="utf-8")
            subprocess.run(["/usr/bin/git", "-C", str(lo_repo), "add", "."], check=True)
            subprocess.run(["/usr/bin/git", "-C", str(lo_repo), "commit", "-q", "-m", "Add config"], check=True)

            p_lo = default_profile("gm-log", repos=[RepoConfig(path=str(lo_repo), name="lorepo", mode="rw")])
            p_lo.features.git_mode = "log-only"
            p_lo.features.git_log_limit = 25
            lo_state = root / "state-log-only"
            lo_art = generate_all(p_lo, lo_state)
            lo_compose = yaml.safe_load(lo_art.compose_path.read_text(encoding="utf-8"))
            self.assertEqual(lo_compose["services"]["claude"]["environment"]["AIVORY_GIT_MODE"], "log-only")
            snap_file = lo_art.generated_dir / "git-log" / "lorepo.json"
            self.assertTrue(snap_file.is_file())
            snap_text = snap_file.read_text(encoding="utf-8")
            self.assertNotIn("TOP_SECRET_PAYLOAD_999", snap_text)
            self.assertNotIn("alice@private.local", snap_text)
            snap_data = json.loads(snap_text)
            self.assertEqual(len(snap_data), 1)
            self.assertEqual(snap_data[0]["author"], "Alice")
            self.assertEqual(snap_data[0]["subject"], "Add config")
            self.assertIn('git_mode = "log-only"', render_agents_md(p_lo))

    def test_extra_mounts_env_and_ssh_generator_and_sanitization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "wb" / "src"
            ext_etc = root / "wb" / "etc"
            ext_rw = root / "wb" / "data"
            ssh_dir = root / "host_ssh"
            conf_d = ssh_dir / "config.d"
            state = root / "state"
            repo.mkdir(parents=True)
            ext_etc.mkdir(parents=True)
            ext_rw.mkdir(parents=True)
            conf_d.mkdir(parents=True)

            priv = ssh_dir / "agent_ed25519"
            priv.write_text("PRIVATE KEY DATA\n", encoding="utf-8")
            priv.chmod(0o600)
            pub = ssh_dir / "agent_ed25519.pub"
            pub.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest aivory\n", encoding="utf-8")

            (ssh_dir / "config").write_text(
                "Include ~/.ssh/config.d/*.conf\n"
                "Host jump\n"
                "  HostName 10.10.0.5\n"
                "  User deploy\n"
                "  IdentityFile ~/.ssh/personal_id\n"
                "  ForwardAgent yes\n",
                encoding="utf-8",
            )
            (conf_d / "10-prod.conf").write_text(
                "Host prod-ro\n"
                "  HostName prod.example.com\n"
                "  Port 2222\n"
                "  User readonly\n",
                encoding="utf-8",
            )
            (ssh_dir / "known_hosts").write_text("prod.example.com ssh-ed25519 AAAA\n", encoding="utf-8")

            p = default_profile(
                "wbssh",
                repos=[RepoConfig(path=str(repo), name="wb-src", mount_path="/workspace/wubook/src")],
            )
            p.agents["agy"] = AgentConfig(enabled=True)
            p.mounts = [
                MountConfig(source=str(ext_etc), target="/workspace/wubook/etc", mode="ro", description="External cfg"),
                MountConfig(source=str(ext_rw), target="/var/tmp/wb-data", mode="rw"),
            ]
            p.env = {"WB_INI": "/workspace/wubook/etc/app.ini"}
            p.ssh = SshConfig(
                enabled=True,
                mode="agent",
                key_path=str(priv),
                config_path=str(ssh_dir / "config"),
                config_d_dir=str(conf_d),
                known_hosts_path=str(ssh_dir / "known_hosts"),
                strict_host_key_checking="yes",
                allowed_hosts=["prod-ro", "jump"],
            )

            art = generate_all(p, state)
            df = art.dockerfile_path.read_text(encoding="utf-8")
            self.assertIn("openssh-client", df)

            compose = yaml.safe_load(art.compose_path.read_text(encoding="utf-8"))
            cenv = compose["services"]["claude"]["environment"]
            self.assertEqual(cenv["WB_INI"], "/workspace/wubook/etc/app.ini")
            self.assertEqual(cenv["AIVORY_SSH_ENABLED"], "1")
            self.assertEqual(cenv["AIVORY_SSH_MODE"], "agent")

            self.assertIn("wb-src\trw\t/workspace/wubook/src\n", (art.generated_dir / "repos.tsv").read_text(encoding="utf-8"))
            self.assertIn("/workspace/wubook/etc\tro\n", (art.generated_dir / "mounts.tsv").read_text(encoding="utf-8"))

            client_cfg = (art.generated_dir / "ssh" / "client_config").read_text(encoding="utf-8")
            self.assertIn("IdentitiesOnly yes", client_cfg)
            self.assertIn("ForwardAgent no", client_cfg)
            self.assertIn("StrictHostKeyChecking yes", client_cfg)
            self.assertIn("ssh_tunnel_client.py %h %p", client_cfg)
            user_cfg = (art.generated_dir / "ssh" / "user_config").read_text(encoding="utf-8")
            self.assertIn("Include /etc/aivory/generated/ssh/config.d/*.conf", user_cfg)
            self.assertIn("# aivory stripped: IdentityFile", user_cfg)
            self.assertIn("# aivory stripped: ForwardAgent", user_cfg)

            aliases, amap = parse_ssh_config_hosts(str(ssh_dir / "config"), str(conf_d))
            self.assertEqual(aliases, ["jump", "prod-ro"])
            self.assertEqual(
                resolve_ssh_allowed_targets(["prod-ro", "jump"], amap),
                [("10.10.0.5", 22), ("prod.example.com", 2222)],
            )

            c_guard = art.generated_dir / "claude" / "guard.py"
            self.assertEqual(
                _run_guard(c_guard, {"tool_name": "Bash", "tool_input": {"command": "ssh prod-ro ls"}}),
                {},
            )
            self.assertEqual(
                _run_guard(c_guard, {"tool_name": "Read", "tool_input": {"file_path": "/etc/aivory/ssh/id_agent"}})["hookSpecificOutput"]["permissionDecision"],
                "deny",
            )
            self.assertEqual(
                _run_guard(c_guard, {"tool_name": "Read", "tool_input": {"file_path": "/workspace/wubook/src/.ssh/id_rsa"}})["hookSpecificOutput"]["permissionDecision"],
                "deny",
            )
            a_guard = art.generated_dir / "agy" / "guard.py"
            self.assertEqual(
                _run_guard(a_guard, {"toolCall": {"name": "read_file", "args": {"Path": "/workspace/wubook/etc/app.ini"}}})["decision"],
                "allow",
            )
            self.assertEqual(
                _run_guard(a_guard, {"toolCall": {"name": "write_file", "args": {"Path": "/var/tmp/wb-data/out.txt"}}})["decision"],
                "allow",
            )
            self.assertEqual(
                _run_guard(a_guard, {"toolCall": {"name": "read_file", "args": {"Path": "/etc/aivory/ssh/id_agent"}}})["decision"],
                "deny",
            )

            amd = render_agents_md(p)
            self.assertIn("Extra host mounts", amd)
            self.assertIn("WB_INI", amd)
            self.assertIn("prod-ro", amd)

    def test_sidecar_mounts_pgbouncer_and_custom_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            cfg_dir = root / "configs"
            state = root / "state"
            repo.mkdir()
            cfg_dir.mkdir()
            rb_conf = cfg_dir / "rabbitmq.conf"
            rb_conf.write_text("listeners.tcp.default = 5672\n", encoding="utf-8")
            pgb_ini = cfg_dir / "pgbouncer.ini"
            pgb_ini.write_text("[databases]\napp = host=postgres port=5432 dbname=app\n", encoding="utf-8")

            p = default_profile("svcs", repos=[RepoConfig(path=str(repo), name="app")])
            p.services["rabbitmq"] = ServiceConfig(
                enabled=True,
                mounts=[f"{rb_conf}:/etc/rabbitmq/rabbitmq.conf:ro"],
            )
            p.services["pgbouncer"] = ServiceConfig(
                enabled=True,
                mounts=[f"{pgb_ini}:/etc/pgbouncer/pgbouncer.ini:ro"],
            )
            p.services["memcached"] = ServiceConfig(
                enabled=True,
                image="docker.io/library/memcached:1.6",
                ports=[11211],
                command=["memcached", "-m", "64"],
            )
            art = generate_all(p, state)
            compose = yaml.safe_load(art.compose_path.read_text(encoding="utf-8"))
            self.assertIn(f"{rb_conf}:/etc/rabbitmq/rabbitmq.conf:ro", compose["services"]["rabbitmq"]["volumes"])
            self.assertIn(f"{pgb_ini}:/etc/pgbouncer/pgbouncer.ini:ro", compose["services"]["pgbouncer"]["volumes"])
            self.assertEqual(compose["services"]["pgbouncer"]["environment"]["DB_HOST"], "postgres")
            self.assertEqual(compose["services"]["memcached"]["image"], "docker.io/library/memcached:1.6")
            self.assertEqual(compose["services"]["memcached"]["command"], ["memcached", "-m", "64"])
            forwards = compose["services"]["claude"]["environment"]["AIVORY_FORWARDS"]
            self.assertIn("5672:rabbitmq:5672", forwards)
            self.assertIn("6432:pgbouncer:6432", forwards)
            self.assertIn("11211:memcached:11211", forwards)
            amd = render_agents_md(p)
            self.assertIn("`pgbouncer`", amd)
            self.assertIn("`memcached`", amd)

            # overlay_dir targets appear in mounts.tsv and AGENTS.md
            ov_dir = root / "ov"
            (ov_dir / "keys").mkdir(parents=True)
            (ov_dir / "keys" / "dummy.pem").write_text("DUMMY", encoding="utf-8")
            p_ov = default_profile("ovgen", repos=[RepoConfig(path=str(repo), name="app", overlay_dir=str(ov_dir))])
            art_ov = generate_all(p_ov, root / "state-ov")
            self.assertIn("/workspace/app/keys/dummy.pem\tro\n", (art_ov.generated_dir / "mounts.tsv").read_text(encoding="utf-8"))
            self.assertIn("overlay_dir", render_agents_md(p_ov))

    def test_pip_requirements_staging_and_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            req_file = root / "requirements.txt"
            req_file.write_text("requests==2.32.0\n", encoding="utf-8")

            p = default_profile("reqs", repos=[RepoConfig(path=str(repo), name="app")])
            p.toolchain = ToolchainConfig(
                enabled=["python"],
                pip_requirements=[str(req_file)],
                pip_extra_args=["--no-binary", "lxml,xmlsec"],
            )
            sdir = root / "state"
            art1 = generate_all(p, sdir)
            df = art1.dockerfile_path.read_text(encoding="utf-8")
            self.assertIn("COPY build-reqs/req-0-requirements.txt /tmp/aivory-reqs/req-0-requirements.txt", df)
            self.assertIn("--no-binary lxml,xmlsec -r /tmp/aivory-reqs/req-0-requirements.txt", df)
            self.assertTrue((sdir / "build-reqs" / "req-0-requirements.txt").is_file())
            self.assertIn(str(req_file), render_agents_md(p))

            # Modifying requirements.txt updates image_fingerprint
            req_file.write_text("requests==2.32.3\n", encoding="utf-8")
            art2 = generate_all(p, sdir)
            self.assertNotEqual(art1.image_fingerprint, art2.image_fingerprint)

    def test_opencode_and_strata_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            sdir = root / "state"

            p = default_profile("ocprof", repos=[RepoConfig(path=str(repo), name="app", mode="rw")])
            p.agents["claude"].enabled = False
            p.agents["opencode"].enabled = True
            p.default_agent = "opencode"
            p.features.browser_live = True
            p.features.persistent_memory = True
            p.strata = StrataConfig(enabled=True, port=8095, family="qwen", model="q2_0", context="32k")

            art = generate_all(p, sdir)
            df = art.dockerfile_path.read_text(encoding="utf-8")
            self.assertIn("@opencode/cli@latest", df)
            self.assertIn("@ai-sdk/openai-compatible", df)
            self.assertIn("/home/agent/.config /home/agent/.config/opencode", df)
            self.assertIn("/home/agent/.cache /home/agent/.cache/opencode", df)
            self.assertIn("/home/agent/.local /home/agent/.local/share /home/agent/.local/share/opencode", df)
            self.assertIn("/home/agent/.local/state /home/agent/.local/state/opencode", df)

            compose = yaml.safe_load(art.compose_path.read_text(encoding="utf-8"))
            self.assertIn("opencode", compose["services"])
            oc_vols = compose["services"]["opencode"]["volumes"]
            self.assertTrue(any(v.endswith(":/var/lib/aivory-strata:ro") for v in oc_vols))
            self.assertTrue(any(v.endswith(":/home/agent/.local/share/opencode") for v in oc_vols))
            self.assertTrue((sdir / "strata").is_dir())
            self.assertTrue((sdir / "memory" / "opencode").is_dir())

            oc_cfg_path = art.generated_dir / "opencode" / "opencode.json"
            self.assertTrue(oc_cfg_path.is_file())
            oc_cfg = json.loads(oc_cfg_path.read_text(encoding="utf-8"))
            self.assertFalse(oc_cfg["autoupdate"])
            self.assertEqual(oc_cfg["instructions"], ["/home/agent/.config/opencode/AGENTS.md"])
            self.assertIn("playwright", oc_cfg["mcp"])
            # Last matching rule wins: secret read denies and config write denies must come after broad allows
            perms = oc_cfg["permissions"]
            allow_read_idx = max(i for i, r in enumerate(perms) if r["action"] == "read" and r["effect"] == "allow")
            deny_env_idx = next(i for i, r in enumerate(perms) if r["action"] == "read" and r["resource"] == "**/.env" and r["effect"] == "deny")
            self.assertGreater(deny_env_idx, allow_read_idx)
            allow_write_idx = max(i for i, r in enumerate(perms) if r["action"] == "write" and r["effect"] == "allow")
            deny_cfg_idx = next(i for i, r in enumerate(perms) if r["action"] == "write" and r["resource"] == "**/.opencode/**" and r["effect"] == "deny")
            self.assertGreater(deny_cfg_idx, allow_write_idx)

            amd = render_agents_md(p)
            self.assertIn("Local inference (Strata)", amd)
            self.assertIn("8095", amd)
            self.assertIn("qwen/q2_0", amd)


if __name__ == "__main__":
    unittest.main()
