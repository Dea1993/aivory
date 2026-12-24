"""XDG paths and profile TOML CRUD operations."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .schema import Profile, profile_from_toml, profile_to_toml


def config_dir() -> Path:
    override = os.environ.get("AIVORY_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "aivory"


def state_dir(profile_name: str | None = None) -> Path:
    override = os.environ.get("AIVORY_STATE_DIR")
    if override:
        base = Path(override).expanduser()
    else:
        xdg = os.environ.get("XDG_STATE_HOME")
        root = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
        base = root / "aivory"
    return base / profile_name if profile_name else base


def profiles_dir() -> Path:
    return config_dir() / "profiles"


def configs_dir(profile_name: str | None = None) -> Path:
    base = config_dir() / "configs"
    return base / profile_name if profile_name else base


def _profile_path(name: str) -> Path:
    return profiles_dir() / f"{name}.toml"


def _active_path() -> Path:
    return config_dir() / "active"


def list_profiles() -> list[str]:
    pdir = profiles_dir()
    if not pdir.is_dir():
        return []
    return sorted(p.stem for p in pdir.glob("*.toml") if p.is_file())


def profile_exists(name: str) -> bool:
    return _profile_path(name).is_file()


def load_profile(name: str) -> Profile:
    path = _profile_path(name)
    if not path.is_file():
        raise FileNotFoundError(f"Profile '{name}' not found: {path}")
    profile = profile_from_toml(path.read_text(encoding="utf-8"))
    profile.check()
    return profile


def save_profile(profile: Profile) -> Path:
    profile.check()
    pdir = profiles_dir()
    pdir.mkdir(parents=True, exist_ok=True)
    os.chmod(pdir, 0o700)

    target = _profile_path(profile.name)
    content = profile_to_toml(profile)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{profile.name}.", suffix=".tmp", dir=pdir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def get_active_profile() -> str | None:
    path = _active_path()
    if not path.is_file():
        return None
    name = path.read_text(encoding="utf-8").strip()
    return name or None


def set_active_profile(name: str) -> None:
    if not profile_exists(name):
        raise FileNotFoundError(f"Profile '{name}' does not exist.")
    cdir = config_dir()
    cdir.mkdir(parents=True, exist_ok=True)
    os.chmod(cdir, 0o700)

    target = _active_path()
    fd, tmp_name = tempfile.mkstemp(prefix=".active.", suffix=".tmp", dir=cdir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(name + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def delete_profile(name: str) -> None:
    path = _profile_path(name)
    if not path.is_file():
        raise FileNotFoundError(f"Profile '{name}' not found: {path}")
    path.unlink()
    if get_active_profile() == name:
        active = _active_path()
        try:
            active.unlink()
        except FileNotFoundError:
            pass


# --- Wizard JSON drafts -------------------------------------------------------

def drafts_dir() -> Path:
    return config_dir() / "drafts"


def draft_path(name: str) -> Path:
    return drafts_dir() / f"{name}.json"


def load_draft(name: str) -> dict[str, Any] | None:
    path = draft_path(name)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def save_draft(name: str, state: dict[str, Any]) -> Path:
    ddir = drafts_dir()
    ddir.mkdir(parents=True, exist_ok=True)
    os.chmod(ddir, 0o700)

    target = draft_path(name)
    content = json.dumps(state, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=ddir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def delete_draft(name: str) -> None:
    try:
        draft_path(name).unlink()
    except FileNotFoundError:
        pass
