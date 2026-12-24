"""Complete uninstall discovery and cleanup for aivory."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .profiles import config_dir, state_dir

_UNSET = object()

_AIVORY_CONTAINER_NAME_RE = re.compile(r"^/?aivory-[a-z0-9][a-z0-9_-]*[_-]")
_AIVORY_POD_NAME_RE = re.compile(r"^(?:pod_)?aivory-[a-z0-9][a-z0-9_-]*(?:$|[_-])")
_AIVORY_RESOURCE_NAME_RE = re.compile(r"^aivory-[a-z0-9][a-z0-9_-]*_")
_AIVORY_IMAGE_TAG_RE = re.compile(r"^(?:localhost/)?aivory-[a-z0-9][a-z0-9_-]*(?::[^/]+)?$")


@dataclass
class UninstallPlan:
    containers: list[tuple[str, str]] = field(default_factory=list)
    pods: list[tuple[str, str]] = field(default_factory=list)
    volumes: list[str] = field(default_factory=list)
    networks: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    state_dir: Path | None = None
    state_profiles: list[str] = field(default_factory=list)
    config_dir: Path | None = None
    config_summary: list[str] = field(default_factory=list)
    bin_links: list[Path] = field(default_factory=list)
    egg_info_dir: Path | None = None
    venv_dir: Path | None = None
    source_dir: Path | None = None
    podman_warnings: list[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not any([
            self.containers,
            self.pods,
            self.volumes,
            self.networks,
            self.images,
            self.state_dir,
            self.config_dir,
            self.bin_links,
            self.egg_info_dir,
            self.venv_dir,
        ])


@dataclass
class UninstallResult:
    removed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _is_aivory_project_label(labels: Any) -> bool:
    if not isinstance(labels, dict):
        return False
    for key in ("com.docker.compose.project", "io.podman.compose.project"):
        val = labels.get(key)
        if isinstance(val, str) and val.startswith("aivory-"):
            return True
    return "aivory.proxy-config" in labels


def _podman_json(args: list[str]) -> tuple[list[dict[str, Any]], str | None]:
    proc = subprocess.run(
        ["podman", *args, "--format", "json"],
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"podman {' '.join(args)} failed").strip()
        return [], err
    raw = proc.stdout.strip()
    if not raw or raw == "null":
        return [], None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return [], f"podman {' '.join(args)}: invalid JSON ({exc})"
    if data is None:
        return [], None
    if not isinstance(data, list):
        return [], f"podman {' '.join(args)}: expected JSON list"
    return [item for item in data if isinstance(item, dict)], None


def _extract_names(raw_names: Any) -> list[str]:
    if isinstance(raw_names, list):
        return [str(n) for n in raw_names if isinstance(n, str) and n]
    if isinstance(raw_names, str) and raw_names:
        return [raw_names]
    return []


def _discover_podman() -> tuple[
    list[tuple[str, str]],
    list[tuple[str, str]],
    list[str],
    list[str],
    list[str],
    list[str],
]:
    if not shutil.which("podman"):
        return (
            [],
            [],
            [],
            [],
            [],
            ["podman not found in PATH — skipped container/volume/network/image cleanup."],
        )

    warnings: list[str] = []
    seen_warnings: set[str] = set()

    def _warn(msg: str | None) -> None:
        if msg and msg not in seen_warnings:
            seen_warnings.add(msg)
            warnings.append(msg)

    containers: list[tuple[str, str]] = []
    ps_items, err = _podman_json(["ps", "-a"])
    _warn(err)
    for item in ps_items:
        cid = str(item.get("Id") or item.get("ID") or "").strip()
        names = _extract_names(item.get("Names"))
        labels = item.get("Labels")
        if _is_aivory_project_label(labels) or any(_AIVORY_CONTAINER_NAME_RE.match(n) for n in names):
            display = names[0].lstrip("/") if names else cid[:12]
            if cid:
                containers.append((cid, display))

    pods: list[tuple[str, str]] = []
    pod_items, err = _podman_json(["pod", "ls"])
    _warn(err)
    for item in pod_items:
        pid = str(item.get("Id") or item.get("ID") or "").strip()
        name = str(item.get("Name") or item.get("name") or "").strip()
        labels = item.get("Labels") if "Labels" in item else item.get("labels")
        if _is_aivory_project_label(labels) or (name and _AIVORY_POD_NAME_RE.match(name)):
            if pid:
                pods.append((pid, name or pid[:12]))

    volumes: list[str] = []
    seen_vols: set[str] = set()
    vol_items, err = _podman_json(["volume", "ls"])
    _warn(err)
    for item in vol_items:
        name = str(item.get("Name") or item.get("name") or "").strip()
        labels = item.get("Labels") if "Labels" in item else item.get("labels")
        if name and (_is_aivory_project_label(labels) or _AIVORY_RESOURCE_NAME_RE.match(name)):
            if name not in seen_vols:
                seen_vols.add(name)
                volumes.append(name)

    networks: list[str] = []
    seen_nets: set[str] = set()
    net_items, err = _podman_json(["network", "ls"])
    _warn(err)
    for item in net_items:
        name = str(item.get("name") or item.get("Name") or "").strip()
        labels = item.get("labels") if "labels" in item else item.get("Labels")
        if name and (_is_aivory_project_label(labels) or _AIVORY_RESOURCE_NAME_RE.match(name)):
            if name not in seen_nets:
                seen_nets.add(name)
                networks.append(name)

    images: list[str] = []
    seen_imgs: set[str] = set()
    img_items, err = _podman_json(["image", "ls"])
    _warn(err)
    for item in img_items:
        tags: list[str] = []
        for field_name in ("Names", "RepoTags"):
            val = item.get(field_name)
            if isinstance(val, list):
                tags.extend(t for t in val if isinstance(t, str) and t)
        for tag in tags:
            if _AIVORY_IMAGE_TAG_RE.match(tag) and tag not in seen_imgs:
                seen_imgs.add(tag)
                images.append(tag)
    images.sort()

    return containers, pods, volumes, networks, images, warnings


def _detect_install_root() -> Path | None:
    root = Path(__file__).resolve().parents[2]
    if (root / "pyproject.toml").is_file() and (root / "install.sh").is_file():
        return root
    return None


def _candidate_bin_links() -> list[Path]:
    raw: list[Path] = [Path.home() / ".local" / "bin" / "aivory"]
    xdg_bin = os.environ.get("XDG_BIN_HOME")
    if xdg_bin:
        raw.append(Path(xdg_bin).expanduser() / "aivory")
    which_aivory = shutil.which("aivory")
    if which_aivory:
        raw.append(Path(which_aivory))
    if sys.argv and sys.argv[0]:
        argv0 = sys.argv[0]
        if "/" in argv0 or os.path.basename(argv0) == "aivory":
            raw.append(Path(argv0))

    deduped: list[Path] = []
    seen: set[str] = set()
    for p in raw:
        key = os.path.abspath(os.path.expanduser(str(p)))
        if key not in seen:
            seen.add(key)
            deduped.append(Path(key))
    return deduped


def _symlink_targets_aivory_venv(link: Path, install_root: Path | None) -> bool:
    if not link.is_symlink():
        return False
    try:
        raw_target = os.readlink(link)
    except OSError:
        return False

    link_abs_dir = os.path.dirname(os.path.abspath(str(link)))
    target_norm = os.path.normpath(os.path.join(link_abs_dir, raw_target))
    target_real = os.path.realpath(target_norm)

    if install_root is not None:
        venv_norm = os.path.normpath(str(install_root / ".venv"))
        venv_real = os.path.realpath(venv_norm)
        for cand, base in ((target_norm, venv_norm), (target_real, venv_real)):
            if cand == base or cand.startswith(base + os.sep):
                return True
        exe_aivory = os.path.normpath(str(Path(sys.executable).parent / "aivory"))
        if target_norm == exe_aivory or target_real == os.path.realpath(exe_aivory):
            return True

    return False


def _assert_safe_dir(path: Path) -> None:
    resolved = path.resolve(strict=False)
    home = Path.home().resolve(strict=False)
    forbidden = {
        Path("/"),
        home,
        home / ".config",
        home / ".local",
        home / ".local" / "state",
    }
    if resolved in forbidden or resolved in home.parents:
        raise RuntimeError(f"Refusing to remove protected directory: {resolved}")


def _safe_rmtree(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
        return
    _assert_safe_dir(path)

    def _on_rm_error(func: Any, p: str, _exc: Any) -> None:
        target = Path(p)
        try:
            os.chmod(target.parent, 0o700)
        except OSError:
            pass
        try:
            os.chmod(target, 0o700 if target.is_dir() else 0o600)
        except OSError:
            pass
        func(p)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_rm_error)
    else:
        shutil.rmtree(path, onerror=_on_rm_error)


def _summarize_config_dir(cdir: Path) -> list[str]:
    summary: list[str] = []
    pdir = cdir / "profiles"
    if pdir.is_dir():
        profiles = sorted(p.stem for p in pdir.glob("*.toml") if p.is_file())
        if profiles:
            summary.append(f"{len(profiles)} profile(s): {', '.join(profiles)}")
    ddir = cdir / "drafts"
    if ddir.is_dir():
        drafts = sorted(p.stem for p in ddir.glob("*.json") if p.is_file())
        if drafts:
            summary.append(f"{len(drafts)} draft(s)")
    if (cdir / "configs").is_dir():
        summary.append("configs/")
    if (cdir / "ssh").is_dir():
        summary.append("ssh/ (dedicated agent keys)")
    if (cdir / "active").is_file():
        summary.append("active")
    return summary


def discover_uninstall_targets(
    *,
    cfg_dir: Path | None = None,
    st_dir: Path | None = None,
    install_root: Path | None | object = _UNSET,
    bin_candidates: Sequence[Path] | None = None,
    include_podman: bool = True,
) -> UninstallPlan:
    """Discover all aivory artifacts on the system without modifying anything."""
    cdir = cfg_dir if cfg_dir is not None else config_dir()
    sdir = st_dir if st_dir is not None else state_dir()
    root = _detect_install_root() if install_root is _UNSET else install_root
    assert root is None or isinstance(root, Path)

    if include_podman:
        containers, pods, volumes, networks, images, warnings = _discover_podman()
    else:
        containers, pods, volumes, networks, images, warnings = [], [], [], [], [], []

    state_found: Path | None = sdir if sdir.exists() or sdir.is_symlink() else None
    state_profiles: list[str] = []
    if state_found is not None and state_found.is_dir():
        state_profiles = sorted(p.name for p in state_found.iterdir() if p.is_dir())

    cfg_found: Path | None = cdir if cdir.exists() or cdir.is_symlink() else None
    cfg_summary = _summarize_config_dir(cfg_found) if (cfg_found and cfg_found.is_dir()) else []

    candidates = list(bin_candidates) if bin_candidates is not None else _candidate_bin_links()
    bin_links = [link for link in candidates if _symlink_targets_aivory_venv(link, root)]

    venv_dir: Path | None = None
    egg_info_dir: Path | None = None
    if root is not None:
        vdir = root / ".venv"
        if vdir.exists() or vdir.is_symlink():
            venv_dir = vdir
        edir = root / "src" / "aivory.egg-info"
        if venv_dir is not None and (edir.exists() or edir.is_symlink()):
            egg_info_dir = edir

    return UninstallPlan(
        containers=containers,
        pods=pods,
        volumes=volumes,
        networks=networks,
        images=images,
        state_dir=state_found,
        state_profiles=state_profiles,
        config_dir=cfg_found,
        config_summary=cfg_summary,
        bin_links=bin_links,
        egg_info_dir=egg_info_dir,
        venv_dir=venv_dir,
        source_dir=root,
        podman_warnings=warnings,
    )


def format_uninstall_plan(plan: UninstallPlan, *, dry_run: bool = False) -> str:
    """Format a human-readable summary of what `aivory uninstall` will remove."""
    header = "Dry run — the following aivory resources would be removed:" if dry_run else "The following aivory resources will be removed:"
    lines: list[str] = [header]

    if plan.containers:
        lines.append(f"  Podman containers ({len(plan.containers)}):")
        for cid, name in plan.containers:
            lines.append(f"    - {name} ({cid[:12]})")
    if plan.pods:
        lines.append(f"  Podman pods ({len(plan.pods)}):")
        for pid, name in plan.pods:
            lines.append(f"    - {name} ({pid[:12]})")
    if plan.volumes:
        lines.append(f"  Podman volumes ({len(plan.volumes)}):")
        for v in plan.volumes:
            lines.append(f"    - {v}")
    if plan.networks:
        lines.append(f"  Podman networks ({len(plan.networks)}):")
        for n in plan.networks:
            lines.append(f"    - {n}")
    if plan.images:
        lines.append(f"  Podman images ({len(plan.images)}):")
        for img in plan.images:
            lines.append(f"    - {img}")

    if plan.state_dir is not None:
        detail = f" (profiles: {', '.join(plan.state_profiles)})" if plan.state_profiles else ""
        lines.append(f"  State directory: {plan.state_dir}{detail}")
    if plan.config_dir is not None:
        lines.append(f"  Config directory: {plan.config_dir}")
        for item in plan.config_summary:
            lines.append(f"    - {item}")
    if plan.bin_links:
        lines.append("  CLI launcher symlink(s):")
        for link in plan.bin_links:
            lines.append(f"    - {link}")
    if plan.egg_info_dir is not None:
        lines.append(f"  Package metadata: {plan.egg_info_dir}")
    if plan.venv_dir is not None:
        lines.append(f"  Virtualenv: {plan.venv_dir}")

    if plan.podman_warnings:
        lines.append("")
        lines.append("Warnings:")
        for w in plan.podman_warnings:
            lines.append(f"  - {w}")

    lines.append("")
    lines.append("Project repositories and the aivory source directory are NOT touched.")
    return "\n".join(lines)


def _run_podman_rm(subcmd: list[str], targets: list[str], label: str, result: UninstallResult) -> None:
    if not targets:
        return
    proc = subprocess.run(
        ["podman", *subcmd, *targets],
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        result.errors.append(f"Failed to remove {label}: {err}")
    else:
        result.removed.append(f"Removed {len(targets)} {label}")


def execute_uninstall(plan: UninstallPlan) -> UninstallResult:
    """Remove all targets in `plan` in safe dependency order."""
    result = UninstallResult()

    _run_podman_rm(["rm", "-f"], [cid for cid, _ in plan.containers], "Podman container(s)", result)
    _run_podman_rm(["pod", "rm", "-f"], [pid for pid, _ in plan.pods], "Podman pod(s)", result)
    _run_podman_rm(["volume", "rm", "-f"], plan.volumes, "Podman volume(s)", result)
    _run_podman_rm(["network", "rm", "-f"], plan.networks, "Podman network(s)", result)
    _run_podman_rm(["rmi", "-f"], plan.images, "Podman image(s)", result)

    if plan.state_dir is not None and (plan.state_dir.exists() or plan.state_dir.is_symlink()):
        try:
            _safe_rmtree(plan.state_dir)
            result.removed.append(f"Removed state directory {plan.state_dir}")
        except Exception as exc:
            result.errors.append(f"Failed to remove state directory {plan.state_dir}: {exc}")

    if plan.config_dir is not None and (plan.config_dir.exists() or plan.config_dir.is_symlink()):
        try:
            _safe_rmtree(plan.config_dir)
            result.removed.append(f"Removed config directory {plan.config_dir}")
        except Exception as exc:
            result.errors.append(f"Failed to remove config directory {plan.config_dir}: {exc}")

    for link in plan.bin_links:
        if link.is_symlink():
            try:
                link.unlink()
                result.removed.append(f"Removed launcher symlink {link}")
            except Exception as exc:
                result.errors.append(f"Failed to remove launcher symlink {link}: {exc}")

    # Remove editable install metadata and .venv very last.
    if plan.egg_info_dir is not None and (plan.egg_info_dir.exists() or plan.egg_info_dir.is_symlink()):
        try:
            _safe_rmtree(plan.egg_info_dir)
            result.removed.append(f"Removed package metadata {plan.egg_info_dir}")
        except Exception as exc:
            result.errors.append(f"Failed to remove package metadata {plan.egg_info_dir}: {exc}")

    if plan.venv_dir is not None and (plan.venv_dir.exists() or plan.venv_dir.is_symlink()):
        try:
            _safe_rmtree(plan.venv_dir)
            result.removed.append(f"Removed virtualenv {plan.venv_dir}")
        except Exception as exc:
            result.errors.append(f"Failed to remove virtualenv {plan.venv_dir}: {exc}")

    return result
