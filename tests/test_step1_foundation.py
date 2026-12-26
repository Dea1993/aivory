"""Unit tests for Step 1 foundation: catalog, schema, TOML I/O, and profiles CRUD."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from aivory import __version__
from aivory.catalog import (
    AGENTS,
    DEFAULT_MASK_PRESET,
    DEFAULT_PROXY_IMAGE,
    FEATURES,
    SERVICES,
    TOOLCHAINS,
)
from aivory.profiles import (
    config_dir,
    delete_profile,
    get_active_profile,
    list_profiles,
    load_profile,
    profile_exists,
    save_profile,
    set_active_profile,
    state_dir,
)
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
    ValidationError,
    default_profile,
    profile_from_toml,
    profile_to_toml,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestCatalogAndAssets(unittest.TestCase):
    def test_version_and_registries_populated(self) -> None:
        self.assertTrue(__version__)
        self.assertEqual(set(AGENTS), {"claude", "codex", "agy", "opencode"})
        self.assertIn("python", TOOLCHAINS)
        self.assertIn("node", TOOLCHAINS)
        self.assertIn("playwright", TOOLCHAINS)
        self.assertIn("postgres", SERVICES)
        self.assertIn("mariadb", SERVICES)
        self.assertIn("mysql", SERVICES)
        self.assertIn("redis", SERVICES)
        self.assertIn("valkey", SERVICES)
        self.assertIn("rabbitmq", SERVICES)
        self.assertIn("pgbouncer", SERVICES)
        self.assertIn("mongodb", SERVICES)
        self.assertIn("mailpit", SERVICES)
        self.assertIn("minio", SERVICES)
        self.assertIn("browser_live", FEATURES)
        self.assertIn(".git", DEFAULT_MASK_PRESET.dir_names)

    def test_agent_and_feature_dependencies_exist(self) -> None:
        for spec in AGENTS.values():
            for dep in spec.requires_toolchains:
                self.assertIn(dep, TOOLCHAINS)
            allowlist = REPO_ROOT / "src" / "aivory" / "assets" / "proxy" / spec.allowlist_file
            self.assertTrue(allowlist.is_file(), f"Missing allowlist: {allowlist}")
        for spec in TOOLCHAINS.values():
            for dep in spec.requires_toolchains:
                self.assertIn(dep, TOOLCHAINS)
        for spec in FEATURES.values():
            for dep in spec.requires_toolchains:
                self.assertIn(dep, TOOLCHAINS)
            for sid in spec.relevant_services:
                self.assertIn(sid, SERVICES)
        for spec in SERVICES.values():
            for tc in spec.suggested_toolchains:
                self.assertIn(tc, TOOLCHAINS)
            self.assertGreaterEqual(len(spec.ports), 1)


class TestSchemaAndToml(unittest.TestCase):
    def _build_full_profile(self) -> Profile:
        return Profile(
            name="my-stack_1",
            default_agent="claude",
            image="",
            proxy_image=DEFAULT_PROXY_IMAGE,
            repos=[
                RepoConfig(
                    path="/tmp/repos/backend",
                    name="backend",
                    mode="rw",
                    workdir="src",
                    mask_extra_dir_names=["private_certs"],
                    mask_extra_dirs=["config/keys"],
                    mask_extra_file_names=["*.local.json"],
                    mask_extra_paths=["src/hardcoded.py"],
                    mask_extra_readonly_paths=["scripts/deploy.sh"],
                    mask_exclude_dir_names=["secret"],
                    mask_exclude_file_names=["*.crt"],
                    mask_exclude_readonly_paths=[".vscode"],
                ),
                RepoConfig(
                    path="/tmp/repos/shared-docs",
                    name="",
                    mode="ro",
                ),
            ],
            agents={
                "claude": AgentConfig(enabled=True, version="latest", model="opus", effort="high"),
                "codex": AgentConfig(enabled=True, version="1.2.3", model="o3", effort="medium"),
                "agy": AgentConfig(enabled=False, version="latest", model="", effort=""),
                "opencode": AgentConfig(enabled=False, version="latest", model="", effort=""),
            },
            toolchain=ToolchainConfig(
                enabled=["python", "go", "pg-client"],
                versions={"python": "3.13", "go": "1.24"},
                extra_apt=["jq", "curl"],
                extra_pip=["pytest", "httpx"],
                extra_npm=["typescript"],
                pip_requirements=["~/Projects/app/requirements.txt"],
                pip_extra_args=["--no-binary", "lxml,xmlsec"],
                dockerfile_snippet='RUN echo "custom layer"\nRUN echo "second line"',
            ),
            services={
                "postgres": ServiceConfig(
                    enabled=True,
                    image="docker.io/library/postgres:17",
                    local_port=6432,
                    user="dev",
                    password="devpass",
                    databases=["app", "app_test"],
                    init_dir="/tmp/sql-init",
                    env={"POSTGRES_INITDB_ARGS": "--encoding=UTF8"},
                ),
                "mailpit": ServiceConfig(
                    enabled=True,
                    extra_ports={"8025": 18025},
                ),
                "redis": ServiceConfig(enabled=False),
            },
            masks=MaskConfig(
                use_default_preset=True,
                extra_dir_names=["vault"],
                extra_dirs=["certs"],
                extra_file_names=["*.secret"],
                extra_paths=["app/token.txt"],
                extra_readonly_paths=["Makefile"],
                exclude_dir_names=[".docker", ".git"],
                exclude_file_names=["*.dump"],
                exclude_readonly_paths=[".idea"],
            ),
            resources=ResourcesConfig(mem_limit="6g", cpus="6", pids_limit=1024, tmp_size="2g"),
            features=FeaturesConfig(
                session_git=True,
                session_git_max_file_mb=20,
                persistent_memory=True,
                clipboard_images=False,
                browser_live=True,
                browser_port=6081,
                browser_slowmo=250,
                db_cli=True,
                service_logs=True,
            ),
            network=NetworkConfig(internet_access=True),
            sandbox=SandboxConfig(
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
            ),
        )

    def test_toml_round_trip(self) -> None:
        original = self._build_full_profile()
        original.check()
        text = profile_to_toml(original)
        parsed = profile_from_toml(text)
        parsed.check()
        self.assertEqual(parsed, original)
        self.assertEqual(parsed.effective_image(), "localhost/aivory-my-stack_1:latest")
        self.assertEqual(parsed.repos[1].resolved_name(), "shared-docs")

    def test_effective_toolchains_implicit_deps(self) -> None:
        p = default_profile(
            "deps",
            repos=[RepoConfig(path="/tmp/app", name="app")],
        )
        p.features.browser_live = True
        tcs = p.effective_toolchains()
        self.assertIn("node", tcs)
        self.assertIn("playwright", tcs)
        # node must appear before playwright
        self.assertLess(tcs.index("node"), tcs.index("playwright"))

    def test_effective_masks_and_git_invariant(self) -> None:
        p = self._build_full_profile()
        eff_profile = p.effective_masks()
        self.assertIn(".git", eff_profile["dir_names"])
        self.assertIn("vault", eff_profile["dir_names"])
        self.assertNotIn(".docker", eff_profile["dir_names"])
        self.assertIn("*.secret", eff_profile["file_names"])
        self.assertNotIn("*.dump", eff_profile["file_names"])
        self.assertNotIn(".idea", eff_profile["readonly_paths"])
        self.assertIn("Makefile", eff_profile["readonly_paths"])

        eff_repo = p.effective_masks(p.repos[0])
        self.assertIn("private_certs", eff_repo["dir_names"])
        self.assertNotIn("secret", eff_repo["dir_names"])
        self.assertIn("*.local.json", eff_repo["file_names"])
        self.assertNotIn("*.crt", eff_repo["file_names"])
        self.assertNotIn(".vscode", eff_repo["readonly_paths"])
        self.assertIn("scripts/deploy.sh", eff_repo["readonly_paths"])

        # Even if preset disabled and .git excluded at repo level, .git stays masked.
        minimal = default_profile("min", repos=[RepoConfig(path="/tmp/r", mask_exclude_dir_names=[".git"])])
        minimal.masks.use_default_preset = False
        self.assertIn(".git", minimal.effective_masks(minimal.repos[0])["dir_names"])

    def test_effective_forwards(self) -> None:
        p = self._build_full_profile()
        self.assertEqual(
            p.effective_forwards(),
            [
                "6432:postgres:5432",
                "1025:mailpit:1025",
                "18025:mailpit:8025",
            ],
        )

    def test_validation_errors(self) -> None:
        # Bad profile name
        p = default_profile("Bad Name!")
        self.assertTrue(any("Invalid profile name" in e for e in p.validate()))

        # No enabled agents
        p = default_profile("noagents", repos=[RepoConfig(path="/tmp/r")])
        p.agents["claude"].enabled = False
        self.assertTrue(any("At least one agent" in e for e in p.validate()))

        # Disabled default_agent
        p = default_profile("baddef", repos=[RepoConfig(path="/tmp/r")])
        p.default_agent = "agy"
        self.assertTrue(any("default_agent" in e for e in p.validate()))

        # No repos
        p = default_profile("norepos")
        self.assertTrue(any("At least one repository" in e for e in p.validate()))

        # Duplicate repo names
        p = default_profile("dup", repos=[RepoConfig(path="/a/app"), RepoConfig(path="/b/app")])
        self.assertTrue(any("duplicate repository name" in e for e in p.validate()))

        # Invalid repo mode
        p = default_profile("badmode", repos=[RepoConfig(path="/a/app", mode="rw+")])
        self.assertTrue(any("mode must be" in e for e in p.validate()))

        # Workdir traversal
        p = default_profile("trav", repos=[RepoConfig(path="/a/app", workdir="../etc")])
        self.assertTrue(any("workdir" in e for e in p.validate()))

        # Unknown toolchain / service
        p = default_profile("unk", repos=[RepoConfig(path="/a/app")])
        p.toolchain.enabled = ["cobol"]
        p.services["oracle"] = ServiceConfig(enabled=True)
        errs = p.validate()
        self.assertTrue(any("cobol" in e for e in errs))
        self.assertTrue(any("oracle" in e for e in errs))

        # Port conflict: mariadb + mysql both default 3306
        p = default_profile("ports", repos=[RepoConfig(path="/a/app")])
        p.services["mariadb"] = ServiceConfig(enabled=True)
        p.services["mysql"] = ServiceConfig(enabled=True)
        self.assertTrue(any("Port conflict" in e and "3306" in e for e in p.validate()))

        # Resolved with local_port override
        p.services["mysql"].local_port = 3307
        self.assertEqual(p.validate(), [])

        with self.assertRaises(ValidationError):
            default_profile("INVALID").check()

        # Invalid approval_policy
        p = default_profile("badpol", repos=[RepoConfig(path="/a/app")])
        p.sandbox.approval_policy = "yolo"
        self.assertTrue(any("approval_policy" in e for e in p.validate()))

        # Relative allow_write / deny_read
        p = default_profile("relpath", repos=[RepoConfig(path="/a/app")])
        p.sandbox.allow_write = ["relative/dir"]
        p.sandbox.deny_read = ["also/relative"]
        errs = p.validate()
        self.assertTrue(any("sandbox.allow_write" in e for e in errs))
        self.assertTrue(any("sandbox.deny_read" in e for e in errs))

        # Whitespace in allowed_domains
        p = default_profile("baddom", repos=[RepoConfig(path="/a/app")])
        p.sandbox.allowed_domains = ["bad domain.com"]
        self.assertTrue(any("sandbox.allowed_domains" in e for e in p.validate()))

    def test_backwards_compat_toml_and_squid_override(self) -> None:
        legacy_toml = """
name = "legacy"
default_agent = "claude"

[[repos]]
path = "/tmp/app"
name = "app"
mode = "rw"
"""
        parsed = profile_from_toml(legacy_toml)
        parsed.check()
        self.assertFalse(parsed.network.internet_access)
        self.assertTrue(parsed.sandbox.enabled)
        self.assertEqual(parsed.sandbox.approval_policy, "on-request")

        open_prof = self._build_full_profile()
        self.assertTrue(open_prof.network.internet_access)
        self.assertTrue(open_prof.sandbox.network_access)
        self.assertTrue(bool(open_prof.sandbox.allowed_domains))

        squid_prof = open_prof.with_squid_override()
        self.assertFalse(squid_prof.network.internet_access)
        self.assertFalse(squid_prof.sandbox.network_access)
        self.assertEqual(squid_prof.sandbox.allowed_domains, [])
        # Original must remain unchanged.
        self.assertTrue(open_prof.network.internet_access)
        self.assertTrue(open_prof.sandbox.network_access)
        self.assertEqual(squid_prof.sandbox.allow_write, open_prof.sandbox.allow_write)
        self.assertEqual(squid_prof.sandbox.excluded_commands, open_prof.sandbox.excluded_commands)

    def test_git_modes_toml_validation_and_masks(self) -> None:
        # Legacy session_git = false maps cleanly to git_mode = "none"
        legacy_no_git = """
name = "nogit"
default_agent = "claude"

[[repos]]
path = "/tmp/app"
name = "app"
mode = "rw"

[features]
session_git = false
"""
        parsed = profile_from_toml(legacy_no_git)
        parsed.check()
        self.assertEqual(parsed.effective_git_mode(), "none")
        self.assertFalse(parsed.features.session_git)

        # Invalid git_mode rejected
        bad = default_profile("badgit", repos=[RepoConfig(path="/tmp/app", name="app")])
        bad.features.git_mode = "mirror"
        self.assertTrue(any("git_mode" in e for e in bad.validate()))

        # Effective masks differ per git_mode
        p_sess = default_profile("gsess", repos=[RepoConfig(path="/tmp/app", name="app")])
        p_sess.features.git_mode = "session"
        m_sess = p_sess.effective_masks()
        self.assertIn(".git", m_sess["dir_names"])

        p_ro = default_profile("gro", repos=[RepoConfig(path="/tmp/app", name="app")])
        p_ro.features.git_mode = "host-ro"
        m_ro = p_ro.effective_masks()
        self.assertNotIn(".git", m_ro["dir_names"])
        self.assertIn(".git", m_ro["readonly_paths"])
        self.assertEqual(profile_from_toml(profile_to_toml(p_ro)).effective_git_mode(), "host-ro")

        p_rw = default_profile("grw", repos=[RepoConfig(path="/tmp/app", name="app")])
        p_rw.features.git_mode = "host-rw"
        m_rw = p_rw.effective_masks()
        self.assertNotIn(".git", m_rw["dir_names"])
        self.assertNotIn(".git", m_rw["readonly_paths"])
        self.assertIn(".git/hooks", m_rw["readonly_paths"])
        self.assertEqual(profile_from_toml(profile_to_toml(p_rw)).effective_git_mode(), "host-rw")

        p_none = default_profile("gnone", repos=[RepoConfig(path="/tmp/app", name="app")])
        p_none.features.git_mode = "none"
        m_none = p_none.effective_masks()
        self.assertIn(".git", m_none["dir_names"])
        self.assertEqual(profile_from_toml(profile_to_toml(p_none)).effective_git_mode(), "none")

        p_log = default_profile("glog", repos=[RepoConfig(path="/tmp/app", name="app")])
        p_log.features.git_mode = "log-only"
        p_log.features.git_log_limit = 50
        m_log = p_log.effective_masks()
        self.assertIn(".git", m_log["dir_names"])
        reloaded_log = profile_from_toml(profile_to_toml(p_log))
        self.assertEqual(reloaded_log.effective_git_mode(), "log-only")
        self.assertEqual(reloaded_log.features.git_log_limit, 50)
        p_log.features.git_log_limit = 0
        self.assertTrue(any("git_log_limit" in e for e in p_log.validate()))

    def test_mounts_env_ssh_and_repo_mount_path_round_trip_and_validation(self) -> None:
        p = default_profile(
            "wubook",
            repos=[
                RepoConfig(
                    path="/tmp/wb/src",
                    name="wubook-src",
                    mount_path="/workspace/wubook/src",
                    overlay_dir="/tmp/wb/overlay",
                )
            ],
        )
        p.mounts = [
            MountConfig(source="/tmp/wb/etc", target="/workspace/wubook/etc", mode="ro", description="App configs"),
            MountConfig(source="/tmp/wb/dev.ini", target="/workspace/wubook/etc/secrets.ini", mode="ro", apply_masks=False),
        ]
        p.env = {"WUBOOK_CFG": "/workspace/wubook/etc/dev.ini"}
        p.ssh = SshConfig(
            enabled=True,
            mode="agent",
            key_path="~/.config/aivory/ssh/wubook_ed25519",
            config_path="~/.ssh/config",
            config_d_dir="~/.ssh/config.d",
            known_hosts_path="~/.ssh/known_hosts",
            strict_host_key_checking="yes",
            allowed_hosts=["staging", "10.0.0.5:2222"],
        )
        p.check()
        reloaded = profile_from_toml(profile_to_toml(p))
        self.assertEqual(reloaded, p)

        # Validation failures: forbidden mount target, protected env, missing ssh key_path, bad port
        bad_repo = default_profile("bad1", repos=[RepoConfig(path="/tmp/r", mount_path="/etc/aivory/evil")])
        self.assertTrue(any("protected sandbox path" in e for e in bad_repo.validate()))

        bad_mount = default_profile("bad2", repos=[RepoConfig(path="/tmp/r")])
        bad_mount.mounts = [MountConfig(source="/tmp/x", target="/opt/aivory/bin")]
        self.assertTrue(any("protected sandbox path" in e for e in bad_mount.validate()))

        bad_env = default_profile("bad3", repos=[RepoConfig(path="/tmp/r")])
        bad_env.env = {"AIVORY_SECRET": "1", "HTTP_PROXY": "x"}
        errs_env = bad_env.validate()
        self.assertTrue(any("env.AIVORY_SECRET" in e for e in errs_env))
        self.assertTrue(any("env.HTTP_PROXY" in e for e in errs_env))

        bad_ssh = default_profile("bad4", repos=[RepoConfig(path="/tmp/r")])
        bad_ssh.ssh = SshConfig(enabled=True, mode="badmode", key_path="", allowed_hosts=["host:99999"])
        errs_ssh = bad_ssh.validate()
        self.assertTrue(any("ssh.mode" in e for e in errs_ssh))
        self.assertTrue(any("ssh.key_path" in e for e in errs_ssh))
        self.assertTrue(any("invalid port" in e for e in errs_ssh))

    def test_service_mounts_command_and_custom_sidecars(self) -> None:
        p = default_profile("svcmount", repos=[RepoConfig(path="/tmp/r")])
        p.services["rabbitmq"] = ServiceConfig(
            enabled=True,
            mounts=["~/.config/aivory/configs/svcmount/rabbitmq/rabbitmq.conf:/etc/rabbitmq/rabbitmq.conf:ro"],
        )
        p.services["pgbouncer"] = ServiceConfig(
            enabled=True,
            mounts=["~/.config/aivory/configs/svcmount/pgbouncer/pgbouncer.ini:/etc/pgbouncer/pgbouncer.ini"],
        )
        p.services["memcached"] = ServiceConfig(
            enabled=True,
            image="docker.io/library/memcached:1.6",
            ports=[11211],
            command=["memcached", "-m", "64"],
        )
        p.check()
        reloaded = profile_from_toml(profile_to_toml(p))
        self.assertEqual(reloaded, p)
        self.assertEqual(
            reloaded.effective_forwards(),
            ["11211:memcached:11211", "6432:pgbouncer:6432", "5672:rabbitmq:5672"],
        )

        # Invalid mount format
        bad = default_profile("badsvc", repos=[RepoConfig(path="/tmp/r")])
        bad.services["rabbitmq"] = ServiceConfig(enabled=True, mounts=["relative/target"])
        self.assertTrue(any("invalid mount" in e for e in bad.validate()))

    def test_strata_config_round_trip_and_validation(self) -> None:
        p = default_profile("stratap", repos=[RepoConfig(path="/tmp/r")])
        p.strata = StrataConfig(
            enabled=True,
            port=8090,
            preset="Office",
            family="qwen",
            model="q2_0",
            context="64k",
            auto_start=False,
            extra_args=["--threads", "8"],
        )
        p.check()
        reloaded = profile_from_toml(profile_to_toml(p))
        self.assertEqual(reloaded.strata, p.strata)

        # Backwards compatibility when [strata] is absent
        legacy = profile_from_toml('name = "old"\n[[repos]]\npath = "/tmp/r"\n')
        self.assertEqual(legacy.strata, StrataConfig())

        # Invalid preset characters rejected
        bad_preset = default_profile("badst0", repos=[RepoConfig(path="/tmp/r")])
        bad_preset.strata = StrataConfig(preset="bad'preset")
        self.assertTrue(any("strata.preset" in e for e in bad_preset.validate()))

        # Invalid port
        bad_port = default_profile("badst1", repos=[RepoConfig(path="/tmp/r")])
        bad_port.strata = StrataConfig(enabled=True, port=70000)
        self.assertTrue(any("strata.port" in e for e in bad_port.validate()))

        # Port conflict with sidecar when enabled
        conflict = default_profile("badst2", repos=[RepoConfig(path="/tmp/r")])
        conflict.services["postgres"] = ServiceConfig(enabled=True, local_port=8080)
        conflict.strata = StrataConfig(enabled=True, port=8080)
        self.assertTrue(any("Port conflict" in e and "strata" in e for e in conflict.validate()))

        # No conflict when strata is disabled
        conflict.strata.enabled = False
        self.assertEqual(conflict.validate(), [])

        # Quotes/newlines rejected
        bad_str = default_profile("badst3", repos=[RepoConfig(path="/tmp/r")])
        bad_str.strata = StrataConfig(family="qwen'bad", extra_args=["--ok\nbad"])
        errs = bad_str.validate()
        self.assertTrue(any("strata.family" in e for e in errs))
        self.assertTrue(any("strata.extra_args" in e for e in errs))


class TestProfilesCrud(unittest.TestCase):
    def test_crud_and_active_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_cfg = os.environ.get("AIVORY_CONFIG_DIR")
            old_state = os.environ.get("AIVORY_STATE_DIR")
            os.environ["AIVORY_CONFIG_DIR"] = str(Path(tmp) / "cfg")
            os.environ["AIVORY_STATE_DIR"] = str(Path(tmp) / "state")
            try:
                self.assertEqual(config_dir(), Path(tmp) / "cfg")
                self.assertEqual(state_dir("alpha"), Path(tmp) / "state" / "alpha")
                self.assertEqual(list_profiles(), [])
                self.assertIsNone(get_active_profile())

                p1 = default_profile("alpha", repos=[RepoConfig(path="/tmp/r1")])
                p2 = default_profile("beta", repos=[RepoConfig(path="/tmp/r2")])
                save_profile(p1)
                save_profile(p2)

                self.assertTrue(profile_exists("alpha"))
                self.assertEqual(list_profiles(), ["alpha", "beta"])
                self.assertEqual(load_profile("alpha"), p1)

                set_active_profile("alpha")
                self.assertEqual(get_active_profile(), "alpha")

                delete_profile("alpha")
                self.assertFalse(profile_exists("alpha"))
                self.assertIsNone(get_active_profile())
                self.assertEqual(list_profiles(), ["beta"])

                with self.assertRaises(FileNotFoundError):
                    load_profile("alpha")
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
