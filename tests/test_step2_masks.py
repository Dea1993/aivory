"""Unit tests for Step 2: multi-repo secret masking engine."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from aivory.masks import (
    MaskError,
    check_created_readonly_paths,
    generate_masks,
)
from aivory.schema import (
    AgentConfig,
    MaskConfig,
    MountConfig,
    Profile,
    RepoConfig,
    default_profile,
)


def _touch(path: Path, content: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


class TestMasksEngine(unittest.TestCase):
    def test_multi_repo_rw_and_ro_with_yaml_escaping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rw_repo = root / "app"
            ro_repo = root / "docs"
            state = root / "state"

            # rw repo contents
            _touch(rw_repo / ".git" / "HEAD", "ref: refs/heads/main")
            _touch(rw_repo / "Secrets" / "api.txt", "top-secret")
            _touch(rw_repo / ".env", "TOKEN=1")
            _touch(rw_repo / ".env.local", "TOKEN=2")
            _touch(rw_repo / "certs" / "cert.PEM", "pem-data")
            _touch(rw_repo / "src" / "main.py", "print('ok')")
            _touch(rw_repo / "src" / "cfg.py", "SECRET = '1'")
            _touch(rw_repo / "src" / "cfg.pyc", "bytecode")
            _touch(rw_repo / "src" / "__pycache__" / "cfg.cpython-314.pyc", "bytecode")
            _touch(rw_repo / "src" / "my$secret's.key", "k")
            _touch(rw_repo / "custom" / "sub" / "hidden.txt", "h")
            _touch(rw_repo / ".claude" / "settings.json", "{}")
            _touch(rw_repo / "CLAUDE.md", "# instructions")

            # ro repo contents
            _touch(ro_repo / ".git" / "config", "[core]")
            _touch(ro_repo / ".env", "RO_SECRET=1")
            _touch(ro_repo / ".claude" / "settings.json", "{}")
            _touch(ro_repo / "guide.md", "# guide")

            profile = Profile(
                name="multi",
                default_agent="claude",
                repos=[
                    RepoConfig(
                        path=str(rw_repo),
                        name="app",
                        mode="rw",
                        mask_extra_dirs=["custom"],
                        mask_extra_paths=["src/cfg.py"],
                    ),
                    RepoConfig(
                        path=str(ro_repo),
                        name="docs",
                        mode="ro",
                    ),
                ],
                agents={
                    "claude": AgentConfig(enabled=True),
                    "codex": AgentConfig(enabled=False),
                    "agy": AgentConfig(enabled=True),
                },
            )

            report = generate_masks(profile, state)

            # Directories masked across both repos.
            self.assertIn("/workspace/app/.git", report.dirs_masked)
            self.assertIn("/workspace/app/Secrets", report.dirs_masked)
            self.assertIn("/workspace/app/custom", report.dirs_masked)
            self.assertIn("/workspace/docs/.git", report.dirs_masked)
            # Files inside masked dirs should NOT be duplicated as file mounts.
            self.assertNotIn("/workspace/app/Secrets/api.txt", report.files_masked)
            self.assertNotIn("/workspace/app/custom/sub/hidden.txt", report.files_masked)

            # Files masked across both repos (including .pyc and special chars).
            self.assertIn("/workspace/app/.env", report.files_masked)
            self.assertIn("/workspace/app/.env.local", report.files_masked)
            self.assertIn("/workspace/app/certs/cert.PEM", report.files_masked)
            self.assertIn("/workspace/app/src/cfg.py", report.files_masked)
            self.assertIn("/workspace/app/src/cfg.pyc", report.files_masked)
            self.assertIn("/workspace/app/src/__pycache__/cfg.cpython-314.pyc", report.files_masked)
            self.assertIn("/workspace/app/src/my$secret's.key", report.files_masked)
            self.assertIn("/workspace/docs/.env", report.files_masked)
            # Normal files remain visible.
            self.assertNotIn("/workspace/app/src/main.py", report.files_masked)
            self.assertNotIn("/workspace/docs/guide.md", report.files_masked)

            # Read-only mounts generated ONLY for rw repo.
            self.assertIn("/workspace/app/.claude", report.readonly_paths)
            self.assertIn("/workspace/app/CLAUDE.md", report.readonly_paths)
            self.assertFalse(any(p.startswith("/workspace/docs/") for p in report.readonly_paths))
            self.assertTrue(any(r == "app" and p == ".mcp.json" for r, p in report.readonly_missing))
            self.assertFalse(any(r == "docs" for r, _ in report.readonly_missing))

            # compose.masks.yml is valid YAML and targets only enabled agents.
            raw_yml = report.compose_masks_path.read_text(encoding="utf-8")
            self.assertIn("my$$secret''s.key", raw_yml)
            parsed = yaml.safe_load(raw_yml)
            self.assertEqual(set(parsed["services"]), {"claude", "agy"})
            targets = {m["target"] for m in parsed["services"]["claude"]["volumes"]}
            self.assertIn("/workspace/app/.env", targets)
            self.assertIn("/workspace/app/src/my$$secret's.key", targets)
            self.assertIn("/workspace/docs/.env", targets)

            # masks.list matches report counts.
            lines = report.masks_list_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(sum(1 for l in lines if l.startswith("D\t")), len(report.dirs_masked))
            self.assertEqual(sum(1 for l in lines if l.startswith("F\t")), len(report.files_masked))
            self.assertEqual(sum(1 for l in lines if l.startswith("R\t")), len(report.readonly_paths))

    def test_customizable_preset_add_exclude_and_git_invariant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "proj"
            state = root / "state"
            _touch(repo / ".git" / "HEAD", "ref")
            _touch(repo / ".docker" / "config.json", "{}")
            _touch(repo / "public.crt", "cert")
            _touch(repo / "vault" / "item", "v")
            _touch(repo / "notes.secret", "s")
            _touch(repo / "repo_only.priv", "p")

            profile = default_profile(
                "custom",
                repos=[
                    RepoConfig(
                        path=str(repo),
                        name="proj",
                        mask_extra_file_names=["*.priv"],
                        mask_exclude_dir_names=[".git"],
                    )
                ],
            )
            profile.masks = MaskConfig(
                use_default_preset=True,
                extra_dir_names=["vault"],
                extra_file_names=["*.secret"],
                exclude_dir_names=[".docker"],
                exclude_file_names=["*.crt"],
            )

            report = generate_masks(profile, state)
            self.assertIn("/workspace/proj/.git", report.dirs_masked)
            self.assertIn("/workspace/proj/vault", report.dirs_masked)
            self.assertNotIn("/workspace/proj/.docker", report.dirs_masked)
            self.assertIn("/workspace/proj/notes.secret", report.files_masked)
            self.assertIn("/workspace/proj/repo_only.priv", report.files_masked)
            self.assertNotIn("/workspace/proj/public.crt", report.files_masked)

    def test_inode_tracking_across_parent_rename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "proj"
            state = root / "state"
            _touch(repo / "app" / "keys" / "k1.bin", "k1")
            _touch(repo / "app" / "token.txt", "tok")

            profile = default_profile(
                "track",
                repos=[
                    RepoConfig(
                        path=str(repo),
                        name="proj",
                        mask_extra_dirs=["app/keys"],
                        mask_extra_paths=["app/token.txt"],
                    )
                ],
            )

            r1 = generate_masks(profile, state)
            self.assertIn("/workspace/proj/app/keys", r1.dirs_masked)
            self.assertIn("/workspace/proj/app/token.txt", r1.files_masked)
            self.assertEqual(r1.warnings, [])

            # Rename parent directory on host.
            (repo / "app").rename(repo / "app_renamed")
            r2 = generate_masks(profile, state)
            self.assertIn("/workspace/proj/app_renamed/keys", r2.dirs_masked)
            self.assertIn("/workspace/proj/app_renamed/token.txt", r2.files_masked)
            self.assertTrue(any("a masked path was moved" in w for w in r2.warnings))

            # Move back to original location -> warnings clear.
            (repo / "app_renamed").rename(repo / "app")
            r3 = generate_masks(profile, state)
            self.assertIn("/workspace/proj/app/keys", r3.dirs_masked)
            self.assertIn("/workspace/proj/app/token.txt", r3.files_masked)
            self.assertEqual(r3.warnings, [])

    def test_empty_repo_generates_valid_empty_compose(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "empty_repo"
            repo.mkdir()
            state = root / "state"

            profile = default_profile("empty", repos=[RepoConfig(path=str(repo), name="empty_repo")])
            report = generate_masks(profile, state)
            self.assertEqual(report.dirs_masked, [])
            self.assertEqual(report.files_masked, [])
            self.assertEqual(report.readonly_paths, [])
            raw = report.compose_masks_path.read_text(encoding="utf-8")
            self.assertIn("x-masks: &masks []", raw)
            parsed = yaml.safe_load(raw)
            self.assertEqual(parsed["services"]["claude"]["volumes"], [])

    def test_fail_closed_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "proj"
            repo.mkdir()
            state = root / "state"

            # Missing repo dir.
            bad_profile = default_profile("bad", repos=[RepoConfig(path=str(root / "nope"), name="nope")])
            with self.assertRaises(MaskError):
                generate_masks(bad_profile, state)

            # Non-empty state/empty directory.
            good_profile = default_profile("good", repos=[RepoConfig(path=str(repo), name="proj")])
            _touch(state / "empty" / "oops.txt", "data")
            with self.assertRaises(MaskError):
                generate_masks(good_profile, state)
            (state / "empty" / "oops.txt").unlink()

            # Non-empty state/empty.file (it was created with mode 0o444 above).
            (state / "empty.file").chmod(0o644)
            _touch(state / "empty.file", "not-empty")
            with self.assertRaises(MaskError):
                generate_masks(good_profile, state)

    def test_check_created_readonly_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "proj"
            repo.mkdir()
            state = root / "state"

            profile = default_profile("rocheck", repos=[RepoConfig(path=str(repo), name="proj")])
            generate_masks(profile, state)
            self.assertEqual(check_created_readonly_paths(profile, state), [])

            _touch(repo / ".mcp.json", "{}")
            warnings = check_created_readonly_paths(profile, state)
            self.assertEqual(len(warnings), 1)
            self.assertIn(".mcp.json", warnings[0])

    def test_private_key_scanner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "proj"
            state = root / "state"
            _touch(repo / "src" / "leak.py", "K = '''-----BEGIN RSA PRIVATE KEY-----\nabc'''\n")
            _touch(repo / "masked.pem", "-----BEGIN RSA PRIVATE KEY-----\nabc\n")

            profile = default_profile("scan", repos=[RepoConfig(path=str(repo), name="proj")])
            report = generate_masks(profile, state, scan_keys=True)
            self.assertIn("/workspace/proj/masked.pem", report.files_masked)
            self.assertTrue(any("src/leak.py" in w for w in report.warnings))
            self.assertFalse(any("masked.pem" in w for w in report.warnings))

    def test_git_mode_masks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "proj"
            state = root / "state"
            _touch(repo / ".git" / "HEAD", "ref: refs/heads/main\n")
            _touch(repo / ".git" / "hooks" / "pre-commit", "#!/bin/sh\n")
            _touch(repo / ".git" / "objects" / "ab" / "cd", "obj")
            _touch(repo / ".env", "SECRET=1\n")

            # host-ro: .git mounted read-only, .git internals never walked/masked.
            p_ro = default_profile("hro", repos=[RepoConfig(path=str(repo), name="proj", mode="rw")])
            p_ro.features.git_mode = "host-ro"
            rep_ro = generate_masks(p_ro, state)
            self.assertNotIn("/workspace/proj/.git", rep_ro.dirs_masked)
            self.assertIn("/workspace/proj/.git", rep_ro.readonly_paths)
            self.assertIn("R\t/workspace/proj/.git", rep_ro.masks_list_path.read_text(encoding="utf-8"))
            self.assertIn("/workspace/proj/.env", rep_ro.files_masked)

            # host-rw: .git unmasked, .git/hooks mounted read-only.
            p_rw = default_profile("hrw", repos=[RepoConfig(path=str(repo), name="proj", mode="rw")])
            p_rw.features.git_mode = "host-rw"
            rep_rw = generate_masks(p_rw, state)
            self.assertNotIn("/workspace/proj/.git", rep_rw.dirs_masked)
            self.assertNotIn("/workspace/proj/.git", rep_rw.readonly_paths)
            self.assertIn("/workspace/proj/.git/hooks", rep_rw.readonly_paths)
            self.assertIn("R\t/workspace/proj/.git/hooks", rep_rw.masks_list_path.read_text(encoding="utf-8"))

            # none and log-only: .git masked empty (D\t).
            for gmode in ("none", "log-only"):
                p_m = default_profile(f"h-{gmode}", repos=[RepoConfig(path=str(repo), name="proj", mode="rw")])
                p_m.features.git_mode = gmode
                rep_m = generate_masks(p_m, state)
                self.assertIn("/workspace/proj/.git", rep_m.dirs_masked)
                self.assertIn("D\t/workspace/proj/.git", rep_m.masks_list_path.read_text(encoding="utf-8"))

    def test_custom_mount_path_extra_mounts_and_file_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_repo = root / "wb" / "src"
            ext_etc = root / "wb" / "etc"
            dev_env = root / "wb" / "dev.env"
            state = root / "state"
            (src_repo / ".git").mkdir(parents=True)
            (src_repo / "app.py").write_text("print(1)\n", encoding="utf-8")
            ext_etc.mkdir(parents=True)
            (ext_etc / "config.ini").write_text("[app]\nok=1\n", encoding="utf-8")
            (ext_etc / ".env").write_text("REAL_PASS=secret\n", encoding="utf-8")
            dev_env.write_text("DEV_PASS=sandbox\n", encoding="utf-8")

            p = default_profile(
                "wubook",
                repos=[RepoConfig(path=str(src_repo), name="wb-src", mount_path="/workspace/wubook/src")],
            )
            p.mounts = [
                MountConfig(source=str(ext_etc), target="/workspace/wubook/etc", mode="ro"),
                MountConfig(source=str(dev_env), target="/workspace/wubook/etc/.env", mode="ro", apply_masks=False),
            ]
            rep = generate_masks(p, state, scan_keys=True)
            self.assertIn("/workspace/wubook/src/.git", rep.dirs_masked)
            self.assertNotIn("/workspace/wubook/etc/.env", rep.files_masked)
            (ext_etc / "secrets").mkdir()
            (ext_etc / "secrets" / "vault.key").write_text("SECRET", encoding="utf-8")
            rep2 = generate_masks(p, state)
            self.assertIn("/workspace/wubook/etc/secrets", rep2.dirs_masked)

    def test_repo_overlay_dir_and_pyc_masking_and_key_suppression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            ov = root / "overlay"
            state = root / "state"
            (repo / ".git").mkdir(parents=True)
            (repo / "wlibs" / "__pycache__").mkdir(parents=True)
            (repo / "zapp").mkdir(parents=True)

            # Real files with private keys + compiled pyc
            (repo / "wlibs" / "syms.py").write_text('CREDS = {"private_key": "REAL"}\n', encoding="utf-8")
            (repo / "wlibs" / "syms.pyc").write_bytes(b"real-pyc")
            (repo / "wlibs" / "__pycache__" / "syms.cpython-313.pyc").write_bytes(b"real-pyc")
            (repo / "zapp" / "auth.json").write_text('{"private_key": "REAL"}\n', encoding="utf-8")

            # Dummy overlay files
            (ov / "wlibs").mkdir(parents=True)
            (ov / "zapp").mkdir(parents=True)
            dummy_py = ov / "wlibs" / "syms.py"
            dummy_py.write_text('CREDS = {"private_key": "DUMMY"}\n', encoding="utf-8")
            dummy_json = ov / "zapp" / "auth.json"
            dummy_json.write_text('{"private_key": "DUMMY"}\n', encoding="utf-8")

            p = default_profile("ovtest", repos=[RepoConfig(path=str(repo), name="repo", overlay_dir=str(ov))])
            rep = generate_masks(p, state, scan_keys=True)

            # No private key warnings for overlaid files
            self.assertFalse(any("syms.py" in w or "auth.json" in w for w in rep.warnings), rep.warnings)
            # Overlays are read-only in masks.list and compose.masks.yml
            self.assertIn("/workspace/repo/wlibs/syms.py", rep.readonly_paths)
            self.assertIn("/workspace/repo/zapp/auth.json", rep.readonly_paths)
            # Matching host .pyc files are masked empty
            self.assertIn("/workspace/repo/wlibs/syms.pyc", rep.files_masked)
            self.assertIn("/workspace/repo/wlibs/__pycache__/syms.cpython-313.pyc", rep.files_masked)
            compose_txt = rep.compose_masks_path.read_text(encoding="utf-8")
            self.assertIn(str(dummy_py), compose_txt)
            self.assertIn(str(dummy_json), compose_txt)

            # Missing overlay_dir fails closed
            p_missing = default_profile(
                "ovmiss",
                repos=[RepoConfig(path=str(repo), name="repo", overlay_dir=str(root / "nonexistent"))],
            )
            with self.assertRaises(MaskError):
                generate_masks(p_missing, state)

    def test_directory_override_mount_prunes_real_host_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            sandbox_sd = root / "sandbox_static_data"
            state = root / "state"
            (repo / ".git").mkdir(parents=True)
            (repo / ".static_data" / "ssl").mkdir(parents=True)
            (repo / ".static_data" / "ssl" / "ssl.key").write_text("BEGIN PRIVATE KEY\nREAL\n", encoding="utf-8")
            (repo / ".static_data" / "kring").write_text("REAL_KRING", encoding="utf-8")
            (sandbox_sd / "ssl").mkdir(parents=True)
            (sandbox_sd / "kring").write_text("SANDBOX_KRING", encoding="utf-8")

            p = default_profile("sdov", repos=[RepoConfig(path=str(repo), name="repo")])
            p.mounts = [
                MountConfig(source=str(sandbox_sd), target="/workspace/repo/.static_data", mode="rw", apply_masks=False),
            ]
            rep = generate_masks(p, state, scan_keys=True)
            self.assertEqual(rep.warnings, [])
            self.assertNotIn("/workspace/repo/.static_data/ssl/ssl.key", rep.files_masked)
            self.assertNotIn("/workspace/repo/.static_data", rep.dirs_masked)


if __name__ == "__main__":
    unittest.main()
