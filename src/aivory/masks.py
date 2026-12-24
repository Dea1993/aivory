"""Multi-repository secret masking engine for aivory.

Scans each configured repository according to its effective mask rules
(customizable preset + profile extras/excludes + repo extras/excludes), tracks
explicitly masked paths by inode across parent-directory renames, and emits:
  - compose.masks.yml   bind mounts covering secrets with empty ro files/dirs
                        and protecting agent/editor config paths read-only
  - masks.list          TSV verified fail-closed by the container entrypoint
  - readonly.missing    RW-repo readonly paths absent at launch (checked post-session)
  - masks.inodes        inode records for paths masked explicitly
"""

from __future__ import annotations

import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from .schema import MountConfig, Profile, RepoConfig

PRIVATE_KEY_RE = re.compile(rb'BEGIN [A-Z ]*PRIVATE KEY|"private_key"\s*:')


class MaskError(RuntimeError):
    """Raised when masks cannot be safely generated."""


@dataclass
class MaskReport:
    dirs_masked: list[str]
    files_masked: list[str]
    readonly_paths: list[str]
    readonly_missing: list[tuple[str, str]]
    warnings: list[str] = field(default_factory=list)
    compose_masks_path: Path = Path()
    masks_list_path: Path = Path()
    readonly_missing_path: Path = Path()


def _yaml_quote(value: str) -> str:
    """Single-quoted YAML string with Compose interpolation disabled."""
    escaped = value.replace("'", "''").replace("$", "$$")
    return f"'{escaped}'"


def _atomic_write(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _ensure_empty_sources(state_dir: Path) -> tuple[Path, Path]:
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(state_dir, 0o700)
    except OSError:
        pass

    empty_dir = state_dir / "empty"
    empty_dir.mkdir(parents=True, exist_ok=True)
    if not empty_dir.is_dir() or empty_dir.is_symlink():
        raise MaskError(f"{empty_dir} must be a regular directory.")
    if any(empty_dir.iterdir()):
        raise MaskError(f"{empty_dir} must stay empty.")

    empty_file = state_dir / "empty.file"
    if not os.path.lexists(empty_file):
        empty_file.touch()
        os.chmod(empty_file, 0o444)
    st = os.lstat(empty_file)
    if not stat.S_ISREG(st.st_mode):
        raise MaskError(f"{empty_file} must be a regular file.")
    if st.st_size != 0:
        raise MaskError(f"{empty_file} must stay empty.")

    return empty_dir, empty_file


def _is_under(rel_path: str, dirs: set[str] | list[str]) -> bool:
    for d in dirs:
        if rel_path == d or rel_path.startswith(d + "/"):
            return True
    return False


def _matches_any(name: str, patterns: list[str]) -> bool:
    low = name.lower()
    return any(fnmatchcase(low, pat.lower()) for pat in patterns)


def _norm_rel(path_str: str) -> str:
    return path_str.strip().strip("/")


def _load_inode_records(record_path: Path) -> dict[str, list[tuple[str, str, int, str]]]:
    records: dict[str, list[tuple[str, str, int, str]]] = {}
    if not record_path.is_file():
        return records
    for line in record_path.read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) != 5:
            continue
        repo_name, origin, kind, ino_str, rel_path = parts
        if kind not in ("D", "F") or not ino_str.isdigit():
            continue
        records.setdefault(repo_name, []).append((origin, kind, int(ino_str), rel_path))
    return records


def _validate_safe_path(rel_path: str, repo_name: str) -> None:
    if "\n" in rel_path or "\t" in rel_path:
        raise MaskError(f"[{repo_name}] path with newline or tab cannot be masked: {rel_path!r}")


def _scan_host_dir(
    label: str,
    host_root: Path,
    eff: dict[str, list[str]],
    *,
    is_rw: bool,
    expose_host_git: bool,
    prev_records: list[tuple[str, str, int, str]],
    container_root: str = "",
    skip_targets: set[str] | None = None,
) -> tuple[list[str], list[str], list[str], list[tuple[str, str]], list[str], list[tuple[str, str, str, int, str]]]:
    if not host_root.is_dir():
        raise MaskError(f"Mount '{label}' does not exist or is not a directory: {host_root}")
    root_dev = os.stat(host_root).st_dev

    dir_name_pats = eff["dir_names"]
    file_name_pats = eff["file_names"]
    explicit_dir_globs = eff["dirs"]
    explicit_file_paths = eff["paths"]
    readonly_cfg_paths = eff["readonly_paths"]

    warnings: list[str] = []
    dirs: set[str] = set()
    path_dirs: list[str] = []
    files: set[str] = set()
    path_files: list[str] = []
    moved_files: list[str] = []
    keep_records: list[tuple[str, str, str, int, str]] = []
    seen_moved: set[tuple[str, int]] = set()

    # 1. Explicit directories (with glob support relative to host_root).
    for pattern in explicit_dir_globs:
        clean_pat = _norm_rel(pattern)
        if not clean_pat:
            continue
        for match in sorted(host_root.glob(clean_pat)):
            if match.is_symlink() or not match.is_dir():
                continue
            try:
                rel = match.relative_to(host_root).as_posix()
            except ValueError:
                continue
            if rel in ("", "."):
                continue
            if rel not in dirs:
                dirs.add(rel)
                path_dirs.append(rel)

    explicit_file_set = {_norm_rel(p) for p in explicit_file_paths if _norm_rel(p)}

    def follow(kind: str, ino: int, rel_path: str) -> None:
        if kind == "D":
            if rel_path in path_dirs or rel_path in dirs:
                return
            dirs.add(rel_path)
        else:
            if rel_path in explicit_file_set:
                return
            moved_files.append(rel_path)
        if (kind, ino) not in seen_moved:
            seen_moved.add((kind, ino))
            keep_records.append((label, "moved", kind, ino, rel_path))
            warnings.append(
                f"WARNING: [{label}] a masked path was moved, it is now {rel_path}: "
                "still masked, but move it back (or update profile masks)"
            )

    # 2. Track explicitly masked paths by inode across parent-directory renames.
    wanted_inodes: dict[int, str] = {}
    for origin, kind, ino, rel_path in prev_records:
        candidate = host_root / rel_path
        if os.path.lexists(candidate):
            try:
                st = os.lstat(candidate)
            except OSError:
                st = None
            if st is not None and not stat.S_ISLNK(st.st_mode) and st.st_ino == ino:
                if origin == "moved":
                    follow(kind, ino, rel_path)
                continue
        wanted_inodes[ino] = kind

    if wanted_inodes:
        for cur_root, dirnames, filenames in os.walk(host_root, topdown=True, followlinks=False):
            cur_path = Path(cur_root)
            keep_sub: list[str] = []
            for dname in dirnames:
                if dname.lower() == ".git":
                    continue
                full_d = cur_path / dname
                try:
                    st = os.lstat(full_d)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode) or st.st_dev != root_dev:
                    continue
                rel_d = full_d.relative_to(host_root).as_posix()
                if wanted_inodes.get(st.st_ino) == "D":
                    follow("D", st.st_ino, rel_d)
                keep_sub.append(dname)
            dirnames[:] = keep_sub

            for fname in filenames:
                full_f = cur_path / fname
                try:
                    st = os.lstat(full_f)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                if wanted_inodes.get(st.st_ino) == "F":
                    rel_f = full_f.relative_to(host_root).as_posix()
                    follow("F", st.st_ino, rel_f)

    # 3. Single case-insensitive walk for directory/file name patterns.
    for cur_root, dirnames, filenames in os.walk(host_root, topdown=True, followlinks=False):
        cur_path = Path(cur_root)
        next_dirs: list[str] = []
        for dname in dirnames:
            full_d = cur_path / dname
            try:
                st = os.lstat(full_d)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or st.st_dev != root_dev:
                continue
            rel_d = full_d.relative_to(host_root).as_posix()
            if skip_targets and container_root and f"{container_root}/{rel_d}" in skip_targets:
                # Overridden by an unmasked extra mount (e.g. sandbox static_data): prune.
                continue
            if dname.lower() == ".git" and expose_host_git:
                # Never walk/mask .git internals when exposing host .git (ro or rw).
                continue
            if rel_d in dirs:
                # Already masked (explicit or moved): prune without descending.
                continue
            if _matches_any(dname, dir_name_pats):
                dirs.add(rel_d)
                continue
            next_dirs.append(dname)
        dirnames[:] = next_dirs

        for fname in filenames:
            full_f = cur_path / fname
            try:
                st = os.lstat(full_f)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if _matches_any(fname, file_name_pats):
                rel_f = full_f.relative_to(host_root).as_posix()
                files.add(rel_f)

    # 4. Explicit files and moved files.
    for rel in moved_files:
        if not _is_under(rel, dirs):
            files.add(rel)

    for raw_p in explicit_file_paths:
        rel = _norm_rel(raw_p)
        if not rel:
            continue
        if skip_targets and container_root:
            full_t = f"{container_root}/{rel}"
            if any(full_t == st or full_t.startswith(st + "/") for st in skip_targets):
                continue
        full_p = host_root / rel
        if not os.path.lexists(full_p):
            continue
        try:
            st = os.lstat(full_p)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            if not _is_under(rel, dirs):
                files.add(rel)
                path_files.append(rel)
        else:
            warnings.append(
                f"WARNING: [{label}] mask path '{rel}' is not a regular file, ignored"
            )

    # 5. Mask matching .pyc bytecode for masked .py files.
    pyc_additions: set[str] = set()
    for rel in files:
        if rel.endswith(".py"):
            pyc_additions.update(_host_pyc_for_py(host_root, rel))
    files.update(pyc_additions)

    # Remove any file that lives inside a masked dir.
    sorted_dirs = sorted(dirs)
    sorted_files = sorted(f for f in files if not _is_under(f, dirs))

    for p in sorted_dirs:
        _validate_safe_path(p, label)
    for p in sorted_files:
        _validate_safe_path(p, label)

    # 6. Read-only protection paths (only meaningful for rw mounts).
    ro_paths: list[str] = []
    ro_missing: list[tuple[str, str]] = []
    if is_rw:
        for raw_p in readonly_cfg_paths:
            rel = _norm_rel(raw_p)
            if not rel:
                continue
            _validate_safe_path(rel, label)
            full_p = host_root / rel
            if full_p.is_symlink():
                warnings.append(
                    f"WARNING: [{label}] readonly path '{rel}' is a symlink, not protected"
                )
            elif full_p.exists():
                if not _is_under(rel, dirs):
                    ro_paths.append(rel)
            else:
                ro_missing.append((label, rel))

    # 7. Record inodes for explicit dirs and files.
    new_records: list[tuple[str, str, str, int, str]] = list(keep_records)
    moved_dir_inos = {ino for (_r, _o, k, ino, _p) in keep_records if k == "D"}
    for rel in path_dirs:
        try:
            st = os.lstat(host_root / rel)
        except OSError:
            continue
        if st.st_ino not in moved_dir_inos:
            new_records.append((label, "conf", "D", st.st_ino, rel))
    for rel in path_files:
        try:
            st = os.lstat(host_root / rel)
        except OSError:
            continue
        new_records.append((label, "conf", "F", st.st_ino, rel))

    return sorted_dirs, sorted_files, sorted(set(ro_paths)), ro_missing, warnings, new_records


def _scan_repo(
    profile: Profile,
    repo: RepoConfig,
    prev_records: list[tuple[str, str, int, str]],
    *,
    skip_targets: set[str] | None = None,
) -> tuple[list[str], list[str], list[str], list[tuple[str, str]], list[str], list[tuple[str, str, str, int, str]]]:
    repo_name = repo.resolved_name()
    host_root = Path(repo.path).expanduser().resolve()
    eff = profile.effective_masks(repo)
    expose_host_git = profile.effective_git_mode() in ("host-ro", "host-rw")
    return _scan_host_dir(
        repo_name,
        host_root,
        eff,
        is_rw=(repo.mode == "rw"),
        expose_host_git=expose_host_git,
        prev_records=prev_records,
        container_root=repo.resolved_mount_path(),
        skip_targets=skip_targets,
    )


def _mount_should_mask(mount: MountConfig, host_root: Path) -> bool:
    if mount.apply_masks is not None:
        return mount.apply_masks
    return host_root.is_dir()


def _scan_extra_mount(
    profile: Profile,
    mount: MountConfig,
    host_root: Path,
    prev_records: list[tuple[str, str, int, str]],
    *,
    skip_targets: set[str] | None = None,
) -> tuple[list[str], list[str], list[str], list[tuple[str, str]], list[str], list[tuple[str, str, str, int, str]]]:
    eff = profile.effective_masks(None)
    if not any(d.lower() == ".git" for d in eff["dir_names"]):
        eff["dir_names"] = [".git", *eff["dir_names"]]
    eff["readonly_paths"] = [p for p in eff["readonly_paths"] if p not in (".git", ".git/hooks")]
    return _scan_host_dir(
        f"mount:{mount.resolved_target()}",
        host_root,
        eff,
        is_rw=(mount.mode == "rw"),
        expose_host_git=False,
        prev_records=prev_records,
        container_root=mount.resolved_target(),
        skip_targets=skip_targets,
    )


def _host_pyc_for_py(host_root: Path, rel_py: str) -> list[str]:
    """Return host-relative .pyc / __pycache__/*.pyc paths matching a .py file."""
    if not rel_py.endswith(".py"):
        return []
    out: list[str] = []
    rel_path = Path(rel_py)
    stem = rel_path.stem
    parent_host = host_root / rel_path.parent
    direct_pyc = parent_host / f"{stem}.pyc"
    if direct_pyc.is_file() and not direct_pyc.is_symlink():
        out.append(direct_pyc.relative_to(host_root).as_posix())
    pycache = parent_host / "__pycache__"
    if pycache.is_dir() and not pycache.is_symlink():
        for match in pycache.glob(f"{stem}.*.pyc"):
            if match.is_file() and not match.is_symlink():
                out.append(match.relative_to(host_root).as_posix())
    return out


def collect_repo_overlays(repo: RepoConfig) -> dict[str, Path]:
    """Return sorted {rel_path: host_file} for a repository's overlay_dir (fail-closed if missing)."""
    if not repo.overlay_dir.strip():
        return {}
    repo_name = repo.resolved_name()
    ov_root = Path(repo.overlay_dir).expanduser().resolve()
    if not ov_root.is_dir():
        raise MaskError(
            f"Repository '{repo_name}' overlay_dir does not exist or is not a directory: {ov_root}"
        )
    out: dict[str, Path] = {}
    for cur_root, _dirnames, filenames in os.walk(ov_root, topdown=True, followlinks=False):
        cur_path = Path(cur_root)
        for fname in sorted(filenames):
            full_f = cur_path / fname
            try:
                st = os.lstat(full_f)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            rel = full_f.relative_to(ov_root).as_posix()
            _validate_safe_path(rel, repo_name)
            out[rel] = full_f
    return dict(sorted(out.items()))


def _scan_unmasked_dir(
    label: str,
    host_root: Path,
    container_root: str,
    masked_dirs_set: set[str],
    masked_files_set: set[str],
    *,
    expose_host_git: bool,
    max_file_bytes: int,
    skip_targets: set[str] | None = None,
) -> list[str]:
    warnings: list[str] = []
    if not host_root.is_dir():
        return warnings
    root_dev = os.stat(host_root).st_dev

    for cur_root, dirnames, filenames in os.walk(host_root, topdown=True, followlinks=False):
        cur_path = Path(cur_root)
        next_dirs: list[str] = []
        for dname in dirnames:
            full_d = cur_path / dname
            try:
                st = os.lstat(full_d)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or st.st_dev != root_dev:
                continue
            if dname.lower() == ".git" and expose_host_git:
                continue
            rel_d = full_d.relative_to(host_root).as_posix()
            t_d = f"{container_root}/{rel_d}"
            if t_d in masked_dirs_set or (skip_targets and t_d in skip_targets):
                continue
            next_dirs.append(dname)
        dirnames[:] = next_dirs

        for fname in filenames:
            full_f = cur_path / fname
            try:
                st = os.lstat(full_f)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size == 0 or st.st_size > max_file_bytes:
                continue
            rel_f = full_f.relative_to(host_root).as_posix()
            target = f"{container_root}/{rel_f}"
            if target in masked_files_set:
                continue
            try:
                data = full_f.read_bytes()
            except OSError:
                continue
            if b"\x00" in data:
                continue
            if PRIVATE_KEY_RE.search(data):
                warnings.append(
                    f"WARNING: [{label}] private key in a file that is not masked: {rel_f}"
                )
    return warnings


def scan_unmasked_private_keys(
    profile: Profile,
    report: MaskReport,
    *,
    max_file_bytes: int = 2 * 1024 * 1024,
) -> list[str]:
    """Scan unmasked regular text files across repos and masked dir mounts for embedded private keys."""
    warnings: list[str] = []
    covered_targets: set[str] = set()
    for repo in profile.repos:
        if repo.overlay_dir.strip():
            ov_root = Path(repo.overlay_dir).expanduser().resolve()
            if ov_root.is_dir():
                for rel in collect_repo_overlays(repo):
                    covered_targets.add(f"{repo.resolved_mount_path()}/{rel}")
    for mount in profile.mounts:
        host_src = Path(mount.source).expanduser().resolve()
        if host_src.exists() and not _mount_should_mask(mount, host_src):
            covered_targets.add(mount.resolved_target())

    masked_dirs_set = set(report.dirs_masked)
    masked_files_set = set(report.files_masked) | covered_targets
    expose_host_git = profile.effective_git_mode() in ("host-ro", "host-rw")

    for repo in profile.repos:
        warnings.extend(
            _scan_unmasked_dir(
                repo.resolved_name(),
                Path(repo.path).expanduser().resolve(),
                repo.resolved_mount_path(),
                masked_dirs_set,
                masked_files_set,
                expose_host_git=expose_host_git,
                max_file_bytes=max_file_bytes,
                skip_targets=covered_targets,
            )
        )

    for mount in profile.mounts:
        host_root = Path(mount.source).expanduser().resolve()
        if host_root.is_dir() and _mount_should_mask(mount, host_root):
            warnings.extend(
                _scan_unmasked_dir(
                    f"mount:{mount.resolved_target()}",
                    host_root,
                    mount.resolved_target(),
                    masked_dirs_set,
                    masked_files_set,
                    expose_host_git=False,
                    max_file_bytes=max_file_bytes,
                )
            )

    return warnings


def generate_masks(
    profile: Profile,
    state_dir: Path,
    *,
    scan_keys: bool = False,
) -> MaskReport:
    """Generate compose.masks.yml, masks.list, readonly.missing, and masks.inodes."""
    profile.check()
    empty_dir, empty_file = _ensure_empty_sources(state_dir)

    inodes_path = state_dir / "masks.inodes"
    prev_by_repo = _load_inode_records(inodes_path)

    all_dirs: list[str] = []
    all_files: list[str] = []
    all_ro: list[str] = []
    all_ro_missing: list[tuple[str, str]] = []
    all_warnings: list[str] = []
    all_inodes: list[tuple[str, str, str, int, str]] = []
    mount_lines: list[str] = []

    explicit_override_targets: set[str] = set()
    resolved_mounts: list[tuple[MountConfig, Path, bool]] = []
    for mount in profile.mounts:
        host_src = Path(mount.source).expanduser().resolve()
        if not host_src.exists():
            raise MaskError(f"Extra mount source does not exist: {host_src}")
        should_mask = _mount_should_mask(mount, host_src)
        resolved_mounts.append((mount, host_src, should_mask))
        if not should_mask:
            explicit_override_targets.add(mount.resolved_target())

    repo_overlays: dict[str, dict[str, Path]] = {}
    for repo in profile.repos:
        ov_files = collect_repo_overlays(repo)
        repo_overlays[repo.resolved_name()] = ov_files
        croot = repo.resolved_mount_path()
        for rel in ov_files:
            explicit_override_targets.add(f"{croot}/{rel}")

    all_files_set: set[str] = set()

    def _emit_entries(
        host_root: Path,
        container_root: str,
        dirs: list[str],
        files: list[str],
        ro_paths: list[str],
    ) -> None:
        for rel in dirs:
            target = f"{container_root}/{rel}"
            if target in explicit_override_targets:
                continue
            all_dirs.append(target)
            mount_lines.append(
                f"  - {{type: bind, source: {_yaml_quote(str(empty_dir))}, "
                f"target: {_yaml_quote(target)}, read_only: true}}"
            )
        for rel in files:
            target = f"{container_root}/{rel}"
            if target in explicit_override_targets:
                continue
            if target not in all_files_set:
                all_files.append(target)
                all_files_set.add(target)
                mount_lines.append(
                    f"  - {{type: bind, source: {_yaml_quote(str(empty_file))}, "
                    f"target: {_yaml_quote(target)}, read_only: true}}"
                )
        for rel in ro_paths:
            src = str(host_root / rel)
            target = f"{container_root}/{rel}"
            if target in explicit_override_targets:
                continue
            all_ro.append(target)
            mount_lines.append(
                f"  - {{type: bind, source: {_yaml_quote(src)}, "
                f"target: {_yaml_quote(target)}, read_only: true}}"
            )

    def _mask_pyc_for_override(host_root: Path, container_root: str, rel_py: str) -> None:
        for pyc_rel in _host_pyc_for_py(host_root, rel_py):
            pyc_target = f"{container_root}/{pyc_rel}"
            if pyc_target in explicit_override_targets or pyc_target in all_files_set:
                continue
            all_files.append(pyc_target)
            all_files_set.add(pyc_target)
            mount_lines.append(
                f"  - {{type: bind, source: {_yaml_quote(str(empty_file))}, "
                f"target: {_yaml_quote(pyc_target)}, read_only: true}}"
            )

    for repo in profile.repos:
        repo_name = repo.resolved_name()
        host_root = Path(repo.path).expanduser().resolve()
        container_root = repo.resolved_mount_path()

        dirs, files, ro_paths, ro_missing, warnings, inode_recs = _scan_repo(
            profile,
            repo,
            prev_by_repo.get(repo_name, []),
            skip_targets=explicit_override_targets,
        )
        all_warnings.extend(warnings)
        all_ro_missing.extend(ro_missing)
        all_inodes.extend(inode_recs)
        _emit_entries(host_root, container_root, dirs, files, ro_paths)

        ov_files = repo_overlays.get(repo_name, {})
        for rel, full_ov in ov_files.items():
            if _is_under(rel, dirs):
                all_warnings.append(
                    f"WARNING: [{repo_name}] overlay file '{rel}' is inside masked directory; "
                    "exclude that directory from masks so the overlay is visible"
                )
                continue
            target = f"{container_root}/{rel}"
            all_ro.append(target)
            mount_lines.append(
                f"  - {{type: bind, source: {_yaml_quote(str(full_ov))}, "
                f"target: {_yaml_quote(target)}, read_only: true}}"
            )
            _mask_pyc_for_override(host_root, container_root, rel)

        # Also mask host .pyc for single-file [[mounts]] .py overlays inside this repo.
        croot_prefix = container_root.rstrip("/") + "/"
        for mount, _host_src, should_mask in resolved_mounts:
            if should_mask:
                continue
            mtarget = mount.resolved_target()
            if mtarget.startswith(croot_prefix) and mtarget.endswith(".py"):
                rel_py = mtarget[len(croot_prefix):]
                _mask_pyc_for_override(host_root, container_root, rel_py)

    for mount, host_src, should_mask in resolved_mounts:
        if not (should_mask and host_src.is_dir()):
            continue
        m_label = f"mount:{mount.resolved_target()}"
        dirs, files, ro_paths, ro_missing, warnings, inode_recs = _scan_extra_mount(
            profile,
            mount,
            host_src,
            prev_by_repo.get(m_label, []),
            skip_targets=explicit_override_targets,
        )
        all_warnings.extend(warnings)
        all_ro_missing.extend(ro_missing)
        all_inodes.extend(inode_recs)
        _emit_entries(host_src, mount.resolved_target(), dirs, files, ro_paths)

    compose_lines = ["# GENERATED by aivory.masks - do not edit"]
    if mount_lines:
        compose_lines.append("x-masks: &masks")
        compose_lines.extend(mount_lines)
    else:
        compose_lines.append("x-masks: &masks []")
    compose_lines.append("services:")
    for agent_id in profile.enabled_agents():
        compose_lines.append(f"  {agent_id}:")
        compose_lines.append("    volumes: *masks")

    masks_list_lines = (
        [f"D\t{p}" for p in all_dirs]
        + [f"F\t{p}" for p in all_files]
        + [f"R\t{p}" for p in all_ro]
    )
    ro_missing_lines = [f"{r}\t{p}" for r, p in all_ro_missing]
    inode_lines = [
        f"{r}\t{origin}\t{kind}\t{ino}\t{rel}"
        for r, origin, kind, ino, rel in all_inodes
    ]

    compose_masks_path = state_dir / "compose.masks.yml"
    masks_list_path = state_dir / "masks.list"
    readonly_missing_path = state_dir / "readonly.missing"

    _atomic_write(compose_masks_path, "\n".join(compose_lines) + "\n")
    _atomic_write(masks_list_path, ("\n".join(masks_list_lines) + "\n") if masks_list_lines else "")
    _atomic_write(readonly_missing_path, ("\n".join(ro_missing_lines) + "\n") if ro_missing_lines else "")
    _atomic_write(inodes_path, ("\n".join(inode_lines) + "\n") if inode_lines else "")

    report = MaskReport(
        dirs_masked=all_dirs,
        files_masked=all_files,
        readonly_paths=all_ro,
        readonly_missing=all_ro_missing,
        warnings=all_warnings,
        compose_masks_path=compose_masks_path,
        masks_list_path=masks_list_path,
        readonly_missing_path=readonly_missing_path,
    )
    if scan_keys:
        report.warnings.extend(scan_unmasked_private_keys(profile, report))
    return report


def check_created_readonly_paths(profile: Profile, state_dir: Path) -> list[str]:
    """Warn if any previously missing readonly path was created inside a repo."""
    ro_missing_path = state_dir / "readonly.missing"
    if not ro_missing_path.is_file():
        return []
    repos_by_name = {
        r.resolved_name(): Path(r.path).expanduser().resolve()
        for r in profile.repos
    }
    warnings: list[str] = []
    for line in ro_missing_path.read_text(encoding="utf-8").splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        repo_name, rel_path = parts
        host_root = repos_by_name.get(repo_name)
        if host_root is None:
            continue
        if os.path.lexists(host_root / rel_path):
            warnings.append(
                f"WARNING: [{repo_name}] this session created '{rel_path}', "
                "which coding agents or editors may load automatically outside the sandbox: "
                "review it before using them"
            )
    return warnings
