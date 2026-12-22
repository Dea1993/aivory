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
    Profile,
    RepoConfig,
    ResourcesConfig,
    ServiceConfig,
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
        self.assertEqual(set(AGENTS), {"claude", "codex", "agy"})
        self.assertIn("python", TOOLCHAINS)
        self.assertIn("node", TOOLCHAINS)
        self.assertIn("playwright", TOOLCHAINS)
        self.assertIn("postgres", SERVICES)
        self.assertIn("mariadb", SERVICES)
        self.assertIn("mysql", SERVICES)
        self.assertIn("redis", SERVICES)
        self.assertIn("valkey", SERVICES)
        self.assertIn("rabbitmq", SERVICES)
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
            },
            toolchain=ToolchainConfig(
                enabled=["python", "go", "pg-client"],
                versions={"python": "3.13", "go": "1.24"},
                extra_apt=["jq", "curl"],
                extra_pip=["pytest", "httpx"],
                extra_npm=["typescript"],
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
