"""AMD-focused Strata local inference hardware detection, setup, model selection, and lifecycle.

Currently targets AMD GPUs/APUs on Linux (e.g., RX 7800 XT `gfx1101` and
Ryzen AI 7 PRO 360 `gfx1150`). Uses Python stdlib only and never invokes `sudo`.
"""

from __future__ import annotations

import concurrent.futures
import grp
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Sequence

from .profiles import state_dir
from .schema import Profile

STRATA_INSTALL_URL = "https://github.com/Niko1221/Strata/releases/latest/download/install.sh"
_AMD_VENDOR_ID = "0x1002"
_VENDOR_NAMES = {
    "0x1002": "AMD",
    "0x10de": "NVIDIA",
    "0x8086": "Intel",
}


@dataclass(frozen=True)
class _GfxProfile:
    label: str
    support: str  # "supported" | "experimental" | "unknown"
    is_apu: bool
    env_overrides: dict[str, str]
    notes: tuple[str, ...]


_AMD_GFX_PROFILES: dict[str, _GfxProfile] = {
    "gfx1100": _GfxProfile(
        label="RDNA 3 (RX 7900 series)",
        support="supported",
        is_apu=False,
        env_overrides={},
        notes=("Discrete VRAM + system RAM MoE offloading supported.",),
    ),
    "gfx1101": _GfxProfile(
        label="RDNA 3 (RX 7800 XT / RX 7700 XT)",
        support="supported",
        is_apu=False,
        env_overrides={},
        notes=("Discrete VRAM + system RAM MoE offloading supported.",),
    ),
    "gfx1102": _GfxProfile(
        label="RDNA 3 (RX 7600 series)",
        support="supported",
        is_apu=False,
        env_overrides={},
        notes=("Discrete VRAM + system RAM MoE offloading supported.",),
    ),
    "gfx1150": _GfxProfile(
        label="RDNA 3.5 Strix Point APU (Ryzen AI 300 / Radeon 880M/890M)",
        support="experimental",
        is_apu=True,
        env_overrides={"STRATA_EXPERIMENTAL_GFX1150": "1"},
        notes=(
            "Experimental target: aivory sets STRATA_EXPERIMENTAL_GFX1150=1 automatically.",
            "Uses unified/GTT memory; Linux kernel >= 6.10 and adequate BIOS UMA/GTT size recommended.",
        ),
    ),
    "gfx1151": _GfxProfile(
        label="RDNA 3.5 Strix Halo APU (Ryzen AI Max)",
        support="supported",
        is_apu=True,
        env_overrides={},
        notes=("Large unified memory pool supported natively.",),
    ),
    "gfx1200": _GfxProfile(
        label="RDNA 4 (RX 9060 series)",
        support="supported",
        is_apu=False,
        env_overrides={},
        notes=("Discrete VRAM + system RAM MoE offloading supported.",),
    ),
    "gfx1201": _GfxProfile(
        label="RDNA 4 (RX 9070 series)",
        support="supported",
        is_apu=False,
        env_overrides={},
        notes=("Discrete VRAM + system RAM MoE offloading supported.",),
    ),
}


@dataclass
class AmdGpuInfo:
    card: str
    gfx_target: str
    name: str
    vendor_id: str = _AMD_VENDOR_ID
    vram_gb: float = 0.0
    gtt_gb: float = 0.0
    is_apu: bool = False
    support: str = "unknown"  # "supported" | "experimental" | "unknown"
    env_overrides: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


@dataclass
class AmdHardwareReport:
    gpus: list[AmdGpuInfo] = field(default_factory=list)
    non_amd_gpus: list[str] = field(default_factory=list)
    kfd_present: bool = False
    kfd_accessible: bool = False
    render_nodes: list[str] = field(default_factory=list)
    render_accessible: bool = False
    user_groups: list[str] = field(default_factory=list)
    missing_groups: list[str] = field(default_factory=list)
    kernel_version: str = ""
    ram_total_gb: float = 0.0
    ram_available_gb: float = 0.0
    disk_free_gb: float = 0.0
    disk_path: str = ""
    strata_bin: str | None = None
    strata_version: str = ""
    warnings: list[str] = field(default_factory=list)

    def recommended_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        for gpu in self.gpus:
            env.update(gpu.env_overrides)
        return env

    def primary_gpu(self) -> AmdGpuInfo | None:
        if not self.gpus:
            return None
        return max(self.gpus, key=lambda g: (g.vram_gb, g.gtt_gb))

    def effective_memory_budget_gb(self) -> tuple[float, float]:
        """Return (gpu_vram_or_gtt_gb, system_ram_gb) without double-counting APU shared RAM."""
        primary = self.primary_gpu()
        if primary is None:
            return 0.0, self.ram_total_gb
        if primary.is_apu:
            return max(primary.vram_gb, primary.gtt_gb), self.ram_total_gb
        return primary.vram_gb, self.ram_total_gb


@dataclass(frozen=True)
class ModelCandidate:
    family: str
    model: str
    arch: str
    min_vram_gb: float
    min_ram_gb: float
    disk_gb: float
    notes: str = ""


CURATED_MODELS: tuple[ModelCandidate, ...] = (
    # Qwen4-35B-A3B MoE (35B total / 3B active; Strata builds + PLE table)
    ModelCandidate(
        family="qwen4-35b-a3b",
        model="Compact",
        arch="Qwen4-35B-A3B MoE",
        min_vram_gb=12.0,
        min_ram_gb=20.0,
        disk_gb=18.0,
        notes="~12 GB VRAM tier + q4 PLE (11.5 GB); ideal for RX 7800 XT / 32 GB RAM & Strix Point.",
    ),
    ModelCandidate(
        family="qwen4-35b-a3b",
        model="Balanced",
        arch="Qwen4-35B-A3B MoE",
        min_vram_gb=16.0,
        min_ram_gb=28.0,
        disk_gb=24.9,
        notes="Higher quality 4-bit tier + q4 PLE; great on RX 7800 XT (16 GB) + 32 GB RAM.",
    ),
    ModelCandidate(
        family="qwen4-35b-a3b",
        model="Ultra",
        arch="Qwen4-35B-A3B MoE",
        min_vram_gb=24.0,
        min_ram_gb=44.0,
        disk_gb=35.0,
        notes="Highest quality tier; streams from RAM/SSD below 24 GB VRAM / 48 GB RAM.",
    ),
    ModelCandidate(
        family="qwen4-35b-a3b",
        model="GSQ-RCO-IQ3_S",
        arch="Qwen4-35B-A3B MoE",
        min_vram_gb=12.0,
        min_ram_gb=24.0,
        disk_gb=22.0,
        notes="Compact IQ3_S build with built-in PLE table.",
    ),
    # Qwen3.8-Flash-Next 125B MoE (large parameter count -> Q2/IQ2/IQ3 for 32-48 GB RAM)
    ModelCandidate(
        family="qwen",
        model="q2_0",
        arch="Qwen3.8-Flash-Next 125B MoE",
        min_vram_gb=12.0,
        min_ram_gb=28.0,
        disk_gb=35.0,
        notes="Leanest 125B MoE quant for 12–16 GB VRAM + 32 GB RAM.",
    ),
    ModelCandidate(
        family="qwen",
        model="iq2_xs",
        arch="Qwen3.8-Flash-Next 125B MoE",
        min_vram_gb=12.0,
        min_ram_gb=32.0,
        disk_gb=40.0,
        notes="Balanced 2-bit 125B MoE quant.",
    ),
    ModelCandidate(
        family="qwen",
        model="iq3_xxs",
        arch="Qwen3.8-Flash-Next 125B MoE",
        min_vram_gb=16.0,
        min_ram_gb=48.0,
        disk_gb=52.0,
        notes="Higher quality 3-bit 125B MoE quant (48 GB+ RAM or SSD streaming).",
    ),
    ModelCandidate(
        family="unsloth",
        model="ud-q4_k_xl",
        arch="Qwen3.8-Flash-Next 125B MoE",
        min_vram_gb=16.0,
        min_ram_gb=64.0,
        disk_gb=75.0,
        notes="Unsloth 4-bit dynamic 125B MoE (64 GB+ RAM or SSD streaming).",
    ),
    # Specialized 125B MoE variants
    ModelCandidate(
        family="coder",
        model="iq1_m",
        arch="Qwen3.8 Coder 125B MoE",
        min_vram_gb=10.0,
        min_ram_gb=24.0,
        disk_gb=26.0,
        notes="Pruned coding-focused 125B MoE pack for tighter RAM budgets.",
    ),
    ModelCandidate(
        family="swift",
        model="iq2_xs",
        arch="Qwen3.8 Swift 125B MoE",
        min_vram_gb=12.0,
        min_ram_gb=32.0,
        disk_gb=40.0,
        notes="Swift fine-tune of 125B MoE (shorter thinking budget).",
    ),
)


# --- Low-level hardware readers ----------------------------------------------

def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _read_bytes_gb(path: Path) -> float:
    raw = _read_text(path)
    if not raw:
        return 0.0
    try:
        val = int(raw, 0)
        return round(val / (1024 ** 3), 1)
    except ValueError:
        return 0.0


def gfx_target_from_kfd_version(raw: str | int) -> str:
    """Convert KFD `gfx_target_version` integer (e.g. 110001 -> 'gfx1101', 110500 -> 'gfx1150')."""
    try:
        ver = int(str(raw).strip())
    except ValueError:
        return ""
    if ver <= 0:
        return ""
    major = ver // 10000
    minor = (ver % 10000) // 100
    step = ver % 100
    return f"gfx{major}{minor}{step}"


def _parse_kfd_nodes(kfd_nodes_dir: Path) -> list[dict[str, str]]:
    """Return list of GPU property dicts parsed from KFD topology nodes."""
    nodes: list[dict[str, str]] = []
    if not kfd_nodes_dir.is_dir():
        return nodes
    try:
        children = sorted(kfd_nodes_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return nodes
    for node_dir in children:
        props_file = node_dir / "properties"
        text = _read_text(props_file)
        if not text:
            continue
        props: dict[str, str] = {}
        for line in text.splitlines():
            parts = line.split()
            if len(parts) == 2:
                props[parts[0]] = parts[1]
        gfx = gfx_target_from_kfd_version(props.get("gfx_target_version", "0"))
        if not gfx:
            continue
        props["gfx_target"] = gfx
        nodes.append(props)
    return nodes


def _parse_rocminfo_targets(run_fn: Callable[..., subprocess.CompletedProcess[str]]) -> list[str]:
    try:
        proc = run_fn(
            ["rocminfo"],
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    targets: list[str] = []
    for m in re.finditer(r"\b(gfx[0-9a-fA-F]{3,5})\b", proc.stdout):
        t = m.group(1).lower()
        if t not in targets:
            targets.append(t)
    return targets


def _read_meminfo(meminfo_path: Path) -> tuple[float, float]:
    text = _read_text(meminfo_path)
    total_kb = 0
    avail_kb = 0
    for line in text.splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                total_kb = int(parts[1])
        elif line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                avail_kb = int(parts[1])
    return round(total_kb / (1024 ** 2), 1), round(avail_kb / (1024 ** 2), 1)


def _current_user_groups() -> list[str]:
    names: list[str] = []
    try:
        gids = set(os.getgroups())
        gids.add(os.getegid())
    except OSError:
        return names
    for gid in sorted(gids):
        try:
            names.append(grp.getgrgid(gid).gr_name)
        except KeyError:
            continue
    return names


def _free_disk_gb(target_path: Path, disk_usage_fn: Callable[[Path], Any]) -> tuple[float, str]:
    probe = target_path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = disk_usage_fn(probe)
        return round(usage.free / (1024 ** 3), 1), str(target_path)
    except OSError:
        return 0.0, str(target_path)


def _parse_kernel_major_minor(kernel_version: str) -> tuple[int, int]:
    m = re.match(r"^(\d+)\.(\d+)", kernel_version.strip())
    if not m:
        return (0, 0)
    return int(m.group(1)), int(m.group(2))


def find_strata_binary(
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    search_paths: Sequence[Path] | None = None,
) -> str | None:
    found = which_fn("strata")
    if found:
        return found
    candidates = (
        list(search_paths)
        if search_paths is not None
        else [
            Path.home() / ".local" / "bin" / "strata",
            Path.home() / ".strata" / "bin" / "strata",
        ]
    )
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _get_strata_version(
    strata_bin: str,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    try:
        proc = run_fn(
            [strata_bin, "--version"],
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    out = (proc.stdout or proc.stderr).strip().splitlines()
    return out[0].strip() if out else ""


def _build_amd_gpu_info(
    card: str,
    gfx_target: str,
    vram_gb: float,
    gtt_gb: float,
) -> AmdGpuInfo:
    prof = _AMD_GFX_PROFILES.get(gfx_target)
    if prof is not None:
        return AmdGpuInfo(
            card=card,
            gfx_target=gfx_target,
            name=prof.label,
            vram_gb=vram_gb,
            gtt_gb=gtt_gb,
            is_apu=prof.is_apu,
            support=prof.support,
            env_overrides=dict(prof.env_overrides),
            notes=list(prof.notes),
        )
    return AmdGpuInfo(
        card=card,
        gfx_target=gfx_target or "unknown",
        name=f"AMD GPU ({gfx_target or 'unknown target'})",
        vram_gb=vram_gb,
        gtt_gb=gtt_gb,
        is_apu=False,
        support="unknown",
        env_overrides={},
        notes=["Unclassified AMD gfx target; verify support in Strata AMD_HIP.md."],
    )


def detect_amd_hardware(
    *,
    drm_dir: Path = Path("/sys/class/drm"),
    kfd_nodes_dir: Path = Path("/sys/class/kfd/kfd/topology/nodes"),
    kfd_dev: Path = Path("/dev/kfd"),
    dri_dir: Path = Path("/dev/dri"),
    meminfo_path: Path = Path("/proc/meminfo"),
    cache_dir: Path | None = None,
    kernel_version: str | None = None,
    user_groups: list[str] | None = None,
    access_fn: Callable[[Path, int], bool] = os.access,
    disk_usage_fn: Callable[[Path], Any] = shutil.disk_usage,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    which_fn: Callable[[str], str | None] = shutil.which,
    strata_search_paths: Sequence[Path] | None = None,
) -> AmdHardwareReport:
    """Detect AMD GPUs/APUs, KFD/render access, groups, memory, disk, and Strata CLI."""
    report = AmdHardwareReport()
    report.kernel_version = kernel_version if kernel_version is not None else platform.release()
    report.ram_total_gb, report.ram_available_gb = _read_meminfo(meminfo_path)
    target_cache = cache_dir if cache_dir is not None else (Path.home() / ".cache" / "strata")
    report.disk_free_gb, report.disk_path = _free_disk_gb(target_cache, disk_usage_fn)

    report.user_groups = list(user_groups) if user_groups is not None else _current_user_groups()
    group_set = set(report.user_groups)
    report.missing_groups = [g for g in ("render", "video") if g not in group_set]

    report.kfd_present = kfd_dev.exists()
    report.kfd_accessible = report.kfd_present and access_fn(kfd_dev, os.R_OK | os.W_OK)

    if dri_dir.is_dir():
        try:
            rnodes = sorted(
                p for p in dri_dir.iterdir() if p.name.startswith("renderD")
            )
        except OSError:
            rnodes = []
        report.render_nodes = [str(p) for p in rnodes]
        report.render_accessible = any(access_fn(p, os.R_OK | os.W_OK) for p in rnodes)

    kfd_nodes = _parse_kfd_nodes(kfd_nodes_dir)
    kfd_by_render_minor: dict[str, dict[str, str]] = {}
    for node in kfd_nodes:
        rmin = node.get("drm_render_minor")
        if rmin:
            kfd_by_render_minor[rmin] = node

    amd_cards: list[tuple[str, float, float, str]] = []
    if drm_dir.is_dir():
        try:
            entries = sorted(drm_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for card_dir in entries:
            if not re.match(r"^card\d+$", card_dir.name):
                continue
            dev_dir = card_dir / "device"
            vendor = _read_text(dev_dir / "vendor").lower()
            if not vendor:
                continue
            if vendor == _AMD_VENDOR_ID:
                vram_gb = _read_bytes_gb(dev_dir / "mem_info_vram_total")
                gtt_gb = _read_bytes_gb(dev_dir / "mem_info_gtt_total")
                render_minor = ""
                drm_sub = dev_dir / "drm"
                if drm_sub.is_dir():
                    try:
                        for sub in drm_sub.iterdir():
                            if sub.name.startswith("renderD") and sub.name[7:].isdigit():
                                render_minor = sub.name[7:]
                                break
                    except OSError:
                        pass
                amd_cards.append((card_dir.name, vram_gb, gtt_gb, render_minor))
            else:
                vname = _VENDOR_NAMES.get(vendor, vendor)
                report.non_amd_gpus.append(f"{card_dir.name} ({vname})")

    # Map AMD DRM cards to KFD gfx_target_version (by render minor, then order, then rocminfo).
    rocminfo_targets: list[str] | None = None
    for idx, (card_name, vram_gb, gtt_gb, rminor) in enumerate(amd_cards):
        gfx = ""
        if rminor and rminor in kfd_by_render_minor:
            gfx = kfd_by_render_minor[rminor].get("gfx_target", "")
        elif idx < len(kfd_nodes):
            gfx = kfd_nodes[idx].get("gfx_target", "")
        else:
            if rocminfo_targets is None:
                rocminfo_targets = _parse_rocminfo_targets(run_fn)
            if idx < len(rocminfo_targets):
                gfx = rocminfo_targets[idx]
        report.gpus.append(_build_amd_gpu_info(card_name, gfx, vram_gb, gtt_gb))

    # Fallback if KFD exposed AMD GPU targets without DRM card entries.
    if not report.gpus and kfd_nodes:
        for idx, node in enumerate(kfd_nodes):
            report.gpus.append(_build_amd_gpu_info(f"kfd{idx}", node.get("gfx_target", ""), 0.0, 0.0))

    # Strata CLI detection.
    report.strata_bin = find_strata_binary(which_fn=which_fn, search_paths=strata_search_paths)
    if report.strata_bin:
        report.strata_version = _get_strata_version(report.strata_bin, run_fn=run_fn)

    # Diagnostic warnings.
    if not report.gpus:
        if report.non_amd_gpus:
            report.warnings.append(
                f"No AMD GPU detected (found {', '.join(report.non_amd_gpus)}). "
                "aivory strata currently supports AMD GPUs/APUs only."
            )
        else:
            report.warnings.append("No AMD GPU detected under /sys/class/drm or /sys/class/kfd.")
    else:
        if not report.kfd_present:
            report.warnings.append(
                "/dev/kfd is missing. Ensure the amdgpu kernel driver is loaded and ROCm/KFD is enabled."
            )
        elif not report.kfd_accessible:
            report.warnings.append(
                "/dev/kfd is not read/writable by your user."
            )
        if report.render_nodes and not report.render_accessible:
            report.warnings.append(
                "No /dev/dri/renderD* device is read/writable by your user."
            )
        if report.missing_groups:
            joined = ",".join(report.missing_groups)
            report.warnings.append(
                f"User is missing group(s): {', '.join(report.missing_groups)}. "
                f"Run: sudo usermod -aG {joined} $USER  (then log out and back in)."
            )
        kmaj, kmin = _parse_kernel_major_minor(report.kernel_version)
        if any(g.gfx_target == "gfx1150" for g in report.gpus) and (kmaj, kmin) < (6, 10) and (kmaj, kmin) != (0, 0):
            report.warnings.append(
                f"Kernel {report.kernel_version} detected for gfx1150 (Strix Point); kernel >= 6.10 is recommended."
            )
        elif any(g.support == "supported" for g in report.gpus) and (kmaj, kmin) < (6, 8) and (kmaj, kmin) != (0, 0):
            report.warnings.append(
                f"Kernel {report.kernel_version} detected; kernel >= 6.8 is recommended for RDNA 3/4 amdgpu."
            )
        if report.disk_free_gb and report.disk_free_gb < 30.0:
            report.warnings.append(
                f"Low free disk space at {report.disk_path} ({report.disk_free_gb:.1f} GB free); "
                "MoE models typically need 20–50+ GB."
            )

    return report


# --- Model discovery & sizing -------------------------------------------------

def probe_strata_plan(
    strata_bin: str,
    family: str,
    model: str,
    context: str,
    *,
    env: dict[str, str] | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any] | None:
    """Query `strata launch --plan --output json` for live hardware fit data."""
    cmd = [strata_bin, "launch"]
    if family.strip():
        cmd.extend(["--family", family.strip()])
    cmd.extend([
        "--model", model,
        "--context", context,
        "--plan",
        "--output", "json",
    ])
    try:
        proc = run_fn(
            cmd,
            env=env,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


_PLAN_CACHE_TTL_SECONDS = 86400


def _plan_cache_path() -> Path:
    return state_dir() / "strata-plan-cache.json"


def _load_plan_cache(path: Path, ttl_seconds: int = _PLAN_CACHE_TTL_SECONDS) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    now = time.time()
    out: dict[str, dict[str, Any]] = {}
    for key, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        ts = entry.get("ts")
        plan = entry.get("plan")
        if isinstance(ts, (int, float)) and isinstance(plan, dict) and (now - ts) <= ttl_seconds:
            out[str(key)] = {"ts": float(ts), "plan": plan}
    return out


def _save_plan_cache(path: Path, entries: dict[str, dict[str, Any]]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(entries, ensure_ascii=False) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".strata-plan-cache.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    except OSError:
        pass


def _plan_cache_key(hw: AmdHardwareReport, cand: ModelCandidate, context: str) -> str:
    primary = hw.primary_gpu()
    gfx = primary.gfx_target if primary else "none"
    vram = primary.vram_gb if primary else 0.0
    return "|".join([
        hw.strata_version or "unknown",
        context.lower(),
        gfx,
        f"{vram:.1f}",
        f"{hw.ram_total_gb:.1f}",
        cand.family.lower(),
        cand.model.lower(),
    ])


def _total_memory_budget_gb(hw: AmdHardwareReport) -> float:
    gpu_mem, ram_gb = hw.effective_memory_budget_gb()
    primary = hw.primary_gpu()
    if primary is not None and primary.is_apu:
        return ram_gb
    return gpu_mem + ram_gb


def _pick_best_warning(warnings: list[str]) -> str:
    """Prefer specific memory/SSD warnings over generic 'may run slower.' lines."""
    for w in warnings:
        low = w.lower()
        if any(tok in low for tok in ("ssd", "gib", "ram", "vram", "tier c")):
            return w
    return warnings[0] if warnings else ""


def evaluate_model_fit(
    hw: AmdHardwareReport,
    candidate: ModelCandidate,
    *,
    context: str = "32k",
    plan_data: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Return (fit_status, reason) in {'fits', 'tight', 'ssd-stream', 'too-large'}."""
    if isinstance(plan_data, dict):
        inner = plan_data.get("plan") if isinstance(plan_data.get("plan"), dict) else plan_data
        err = plan_data.get("error") or inner.get("error")
        if err:
            return "too-large", str(err).strip()
        if plan_data.get("ok") is False:
            return "too-large", str(
                plan_data.get("reason")
                or inner.get("reason")
                or plan_data.get("summary")
                or inner.get("summary")
                or "Rejected by strata --plan"
            ).strip()

        raw_warnings = inner.get("warnings")
        if not isinstance(raw_warnings, list):
            raw_warnings = plan_data.get("warnings")
        warnings = [str(w).strip() for w in raw_warnings if str(w).strip()] if isinstance(raw_warnings, list) else []
        best_warning = _pick_best_warning(warnings)

        settings = inner.get("settings") if isinstance(inner.get("settings"), dict) else {}
        tier = str(inner.get("tier") or plan_data.get("tier") or settings.get("tier") or "").strip().upper()
        summary = str(inner.get("summary") or plan_data.get("summary") or inner.get("reason") or plan_data.get("reason") or "").strip()
        detail = summary or best_warning

        if warnings:
            if any(("ssd" in w.lower() or "tier c" in w.lower()) for w in warnings):
                return "ssd-stream", best_warning

        total_mem = _total_memory_budget_gb(hw)
        primary = hw.primary_gpu()
        mem_kind = "unified RAM" if (primary is not None and primary.is_apu) else "VRAM+RAM"
        exceeds_mem = total_mem > 0 and candidate.disk_gb > total_mem * 0.92
        is_positive = (
            (plan_data.get("ok") is True)
            or (plan_data.get("fits") is True)
        )
        if exceeds_mem and is_positive:
            extra_note = best_warning
            if not extra_note:
                drafting = str(inner.get("drafting") or "").strip()
                if drafting.lower().startswith("drafting:"):
                    drafting = drafting.split(":", 1)[1].strip()
                extra_note = drafting
            base_msg = f"~{candidate.disk_gb:.1f} GB exceeds {total_mem:.1f} GB {mem_kind} (SSD paging)"
            return "ssd-stream", f"{base_msg}; {extra_note}" if extra_note else base_msg

        if warnings:
            return "tight", best_warning

        if "fits" in plan_data:
            if plan_data["fits"]:
                if tier == "C":
                    return "ssd-stream", detail or "Strata --plan tier C (SSD streaming)"
                return "fits", detail or "Verified by strata --plan"
            if tier == "C":
                return "ssd-stream", detail or "Strata --plan tier C (SSD streaming)"
            return "too-large", detail or "Rejected by strata --plan"
        if plan_data.get("ok") is True:
            if tier == "C":
                return "ssd-stream", detail or "Strata --plan tier C (SSD streaming)"
            drafting = str(inner.get("drafting") or "").strip()
            if drafting.lower().startswith("drafting:"):
                drafting = drafting.split(":", 1)[1].strip()
            if drafting:
                return "fits", f"Fits in VRAM+RAM; {drafting}"
            return "fits", detail or "Fits in VRAM+RAM (strata --plan)"
        status_raw = str(inner.get("status") or plan_data.get("status") or "").lower()
        if status_raw in ("ok", "fits", "ready"):
            return ("ssd-stream" if tier == "C" else "fits"), detail or "Verified by strata --plan"
        if status_raw in ("tight", "warn", "warning"):
            return "tight", detail or "Tight fit per strata --plan"
        if status_raw in ("ssd", "ssd-stream", "ssd_stream", "stream"):
            return "ssd-stream", detail or "SSD streaming per strata --plan"
        if status_raw in ("error", "too-large", "too_large", "unsupported"):
            return "too-large", detail or "Too large per strata --plan"
        if tier in ("A", "B"):
            return "fits", detail or f"Strata --plan tier {tier}"
        if tier == "C":
            return "ssd-stream", detail or "Strata --plan tier C (SSD streaming)"

    gpu_mem, ram_gb = hw.effective_memory_budget_gb()
    primary = hw.primary_gpu()
    ctx_overhead = 0.0
    if context.lower() in ("64k", "65536"):
        ctx_overhead = 4.0
    elif context.lower() in ("128k", "131072"):
        ctx_overhead = 8.0
    elif context.lower() in ("256k", "262144"):
        ctx_overhead = 14.0

    need_ram = candidate.min_ram_gb + ctx_overhead
    if hw.disk_free_gb > 0 and hw.disk_free_gb < candidate.disk_gb:
        return "too-large", f"needs ~{candidate.disk_gb:.0f} GB disk ({hw.disk_free_gb:.1f} GB free)"

    if primary is not None and primary.is_apu:
        total_need = need_ram
        if ram_gb >= total_need * 1.15:
            return "fits", f"APU unified RAM {ram_gb:.1f} GB >= ~{total_need:.0f} GB"
        if ram_gb >= total_need * 0.85:
            return "tight", f"APU unified RAM {ram_gb:.1f} GB close to ~{total_need:.0f} GB"
        if hw.disk_free_gb >= candidate.disk_gb and ram_gb >= 16.0:
            return "ssd-stream", f"exceeds {ram_gb:.1f} GB RAM (~{total_need:.0f} GB); runs via SSD paging"
        return "too-large", f"needs ~{total_need:.0f} GB unified RAM ({ram_gb:.1f} GB total)"

    if ram_gb < need_ram * 0.85:
        if hw.disk_free_gb >= candidate.disk_gb and ram_gb >= 16.0:
            return "ssd-stream", f"exceeds {ram_gb:.1f} GB RAM (~{need_ram:.0f} GB); runs via SSD paging (slower)"
        return "too-large", f"needs ~{need_ram:.0f} GB RAM ({ram_gb:.1f} GB total)"
    if gpu_mem > 0 and gpu_mem < candidate.min_vram_gb:
        return "tight", f"VRAM {gpu_mem:.1f} GB < ideal {candidate.min_vram_gb:.0f} GB (more RAM offloading)"
    if ram_gb < need_ram * 1.1:
        return "tight", f"RAM {ram_gb:.1f} GB close to ~{need_ram:.0f} GB"
    return "fits", f"VRAM {gpu_mem:.1f} GB + RAM {ram_gb:.1f} GB"


def list_strata_models(
    hw: AmdHardwareReport,
    *,
    family: str | None = None,
    context: str = "32k",
    use_plan: bool = True,
    refresh: bool = False,
    cache_path: Path | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[tuple[ModelCandidate, str, str]]:
    """Return list of (candidate, fit_status, reason) sized against detected AMD hardware."""
    env = strata_env_for_hardware(hw)
    candidates: list[ModelCandidate] = []
    for cand in CURATED_MODELS:
        if family:
            fam_match = cand.family.lower() == family.lower()
            arch_match = family.lower() in cand.arch.lower()
            if not (fam_match or arch_match):
                continue
        candidates.append(cand)

    plans_by_idx: dict[int, dict[str, Any] | None] = {}
    if use_plan and hw.strata_bin and candidates:
        cpath = cache_path if cache_path is not None else _plan_cache_path()
        cache = _load_plan_cache(cpath)
        missing: list[tuple[int, ModelCandidate, str]] = []
        for idx, cand in enumerate(candidates):
            ckey = _plan_cache_key(hw, cand, context)
            if not refresh and ckey in cache:
                plans_by_idx[idx] = cache[ckey]["plan"]
            else:
                missing.append((idx, cand, ckey))

        if missing:
            cache_dirty = False
            max_workers = min(8, len(missing))
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_map = {
                    executor.submit(
                        probe_strata_plan,
                        hw.strata_bin,
                        cand.family,
                        cand.model,
                        context,
                        env=env,
                        run_fn=run_fn,
                    ): (idx, ckey)
                    for idx, cand, ckey in missing
                }
                for fut in concurrent.futures.as_completed(future_map):
                    idx, ckey = future_map[fut]
                    try:
                        plan = fut.result()
                    except Exception:
                        plan = None
                    plans_by_idx[idx] = plan
                    if isinstance(plan, dict):
                        cache[ckey] = {"ts": time.time(), "plan": plan}
                        cache_dirty = True
            if cache_dirty:
                _save_plan_cache(cpath, cache)

    results: list[tuple[ModelCandidate, str, str]] = []
    for idx, cand in enumerate(candidates):
        plan = plans_by_idx.get(idx)
        enriched = cand
        if isinstance(plan, dict):
            inner = plan.get("plan") if isinstance(plan.get("plan"), dict) else plan
            model_info = inner.get("model") if isinstance(inner.get("model"), dict) else {}
            dl_info = inner.get("download") if isinstance(inner.get("download"), dict) else {}
            real_gb = model_info.get("model_gb")
            if not isinstance(real_gb, (int, float)):
                real_gb = dl_info.get("gb")
            real_title = str(model_info.get("title") or "").strip()
            real_fam = str(model_info.get("family") or "").strip()
            updates: dict[str, Any] = {}
            if isinstance(real_gb, (int, float)) and real_gb > 0:
                updates["disk_gb"] = float(real_gb)
            if real_title:
                updates["arch"] = real_title
            if real_fam and not cand.family:
                updates["family"] = real_fam
            if updates:
                enriched = replace(cand, **updates)
        status, reason = evaluate_model_fit(hw, enriched, context=context, plan_data=plan)
        results.append((enriched, status, reason))
    return results


def format_models_table(
    hw: AmdHardwareReport,
    *,
    family: str | None = None,
    context: str = "32k",
    use_plan: bool = True,
    refresh: bool = False,
    cache_path: Path | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    primary = hw.primary_gpu()
    lines = ["AMD hardware budget for Strata:"]
    if primary:
        mem_label = (
            f"GTT/VRAM {max(primary.vram_gb, primary.gtt_gb):.1f} GB (APU)"
            if primary.is_apu
            else f"VRAM {primary.vram_gb:.1f} GB"
        )
        lines.append(
            f"  GPU   : {primary.name} [{primary.gfx_target}] ({mem_label})"
        )
    else:
        lines.append("  GPU   : (no AMD GPU detected)")
    lines.append(f"  RAM   : {hw.ram_total_gb:.1f} GB total ({hw.ram_available_gb:.1f} GB available)")
    lines.append(f"  Disk  : {hw.disk_free_gb:.1f} GB free at {hw.disk_path}")
    lines.append(f"  Ctx   : {context}")
    lines.append("")
    lines.append(f"{'MODEL':<15} {'FAMILY':<15} {'ARCHITECTURE':<32} {'FIT':<11} {'DISK':>6}  NOTES")
    rows = list_strata_models(
        hw,
        family=family,
        context=context,
        use_plan=use_plan,
        refresh=refresh,
        cache_path=cache_path,
        run_fn=run_fn,
    )
    if not rows:
        lines.append(f"  (no candidate models matching '{family}')")
    else:
        for cand, fit, reason in rows:
            fam_disp = cand.family or "-"
            lines.append(
                f"{cand.model:<15} {fam_disp:<15} {cand.arch:<32} {fit:<11} {cand.disk_gb:>5.1f}G  {reason}"
            )
        lines.append("")
        lines.append("Select a model for your active profile:")
        lines.append(f"  aivory strata use qwen4-35b-a3b Balanced --context {context}   # Qwen4-35B-A3B MoE")
        lines.append(f"  aivory strata use qwen q2_0 --context {context}                # Qwen3.8-Flash-Next 125B MoE")
        lines.append("  aivory strata use --preset <NAME>                      # use a saved Strata preset")
        lines.append("  strata launch                                          # browse Strata's full interactive catalog")
    return "\n".join(lines)


def list_strata_presets(
    *,
    strata_bin: str | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    bin_path = strata_bin if strata_bin is not None else find_strata_binary()
    if not bin_path:
        raise RuntimeError("Strata CLI is not installed. Run `aivory strata setup` first.")
    proc = run_fn(
        [bin_path, "launch", "--list-presets"],
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    out = (proc.stdout or proc.stderr).strip()
    if proc.returncode != 0:
        raise RuntimeError(out or f"`strata launch --list-presets` exited with code {proc.returncode}.")
    return out or "(no saved Strata presets)"


# --- Doctor & setup (rootless, never runs sudo) -------------------------------

def format_amd_doctor_report(hw: AmdHardwareReport, *, port: int = 8080) -> str:
    lines = ["Strata AMD Hardware & Setup Report"]
    lines.append(f"  Kernel        : {hw.kernel_version or 'unknown'}")
    lines.append(f"  RAM           : {hw.ram_total_gb:.1f} GB total ({hw.ram_available_gb:.1f} GB available)")
    lines.append(f"  Disk free     : {hw.disk_free_gb:.1f} GB ({hw.disk_path})")
    if hw.gpus:
        lines.append("  AMD GPUs      :")
        for g in hw.gpus:
            mem = (
                f"vram={g.vram_gb:.1f}GB gtt={g.gtt_gb:.1f}GB (APU)"
                if g.is_apu
                else f"vram={g.vram_gb:.1f}GB"
            )
            lines.append(f"    - {g.card}: {g.name} [{g.gfx_target}] support={g.support} {mem}")
            for note in g.notes:
                lines.append(f"      * {note}")
    else:
        lines.append("  AMD GPUs      : (none detected)")
    if hw.non_amd_gpus:
        lines.append(f"  Other GPUs    : {', '.join(hw.non_amd_gpus)} (not supported yet; AMD only)")

    lines.append(
        f"  /dev/kfd      : {'present, accessible' if hw.kfd_accessible else ('present, NOT accessible' if hw.kfd_present else 'missing')}"
    )
    if hw.render_nodes:
        lines.append(
            f"  render nodes  : {', '.join(hw.render_nodes)} ({'accessible' if hw.render_accessible else 'NOT accessible'})"
        )
    else:
        lines.append("  render nodes  : (none)")
    lines.append(
        f"  groups        : {', '.join(hw.user_groups) or '(none)'}"
        + (f" (missing: {', '.join(hw.missing_groups)})" if hw.missing_groups else "")
    )
    rec_env = hw.recommended_env()
    if rec_env:
        env_str = " ".join(f"{k}={v}" for k, v in sorted(rec_env.items()))
        lines.append(f"  auto env      : {env_str}")
    lines.append(
        f"  strata CLI    : {hw.strata_bin} ({hw.strata_version or 'version unknown'})"
        if hw.strata_bin
        else "  strata CLI    : not installed (run `aivory strata setup`)"
    )
    reachable = is_strata_reachable(port, timeout=0.5)
    lines.append(
        f"  local server  : {'reachable' if reachable else 'not running'} (127.0.0.1:{port})"
    )
    if hw.warnings:
        lines.append("")
        lines.append("Warnings:")
        for w in hw.warnings:
            lines.append(f"  - {w}")
    return "\n".join(lines)


def run_strata_setup(
    *,
    assume_yes: bool = False,
    dry_run: bool = False,
    hw: AmdHardwareReport | None = None,
    download_fn: Callable[[str], bytes] | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    which_fn: Callable[[str], str | None] = shutil.which,
    strata_search_paths: Sequence[Path] | None = None,
) -> int:
    """Run AMD pre-flight checks, install/update Strata rootlessly, and verify post-install."""
    report = hw if hw is not None else detect_amd_hardware(which_fn=which_fn, strata_search_paths=strata_search_paths)
    print(format_amd_doctor_report(report))
    print("")

    if dry_run:
        print("Dry run — would perform:")
        print(f"  1. Download {STRATA_INSTALL_URL}")
        print("  2. Execute `sh <tmp_install.sh>` as your current user (no sudo)")
        print("  3. Verify `strata --version` and show AMD post-install env overrides")
        rec_env = report.recommended_env()
        if rec_env:
            env_str = " ".join(f"{k}={v}" for k, v in sorted(rec_env.items()))
            print(f"  4. Auto-apply env when launching Strata: {env_str}")
        return 0

    if not assume_yes:
        if not sys.stdin.isatty():
            print(
                "aivory: refusing to run Strata installer non-interactively without --yes (use --dry-run to preview).",
                file=sys.stderr,
            )
            return 1
        try:
            answer = input(f"Download and run Strata installer from {STRATA_INSTALL_URL}? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            return 1
        if answer not in ("y", "yes"):
            print("Aborted.")
            return 1

    print(f"aivory: downloading {STRATA_INSTALL_URL}...", file=sys.stderr)
    try:
        if download_fn is not None:
            script_bytes = download_fn(STRATA_INSTALL_URL)
        else:
            req = urllib.request.Request(STRATA_INSTALL_URL, headers={"User-Agent": "aivory"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                script_bytes = resp.read()
    except Exception as exc:
        print(f"aivory: failed to download Strata installer: {exc}", file=sys.stderr)
        return 1

    fd, tmp_script = tempfile.mkstemp(prefix="aivory-strata-install-", suffix=".sh")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(script_bytes)
        os.chmod(tmp_script, 0o700)
        proc = run_fn(["sh", tmp_script], check=False)
        if proc.returncode != 0:
            print("aivory: Strata installer exited with an error.", file=sys.stderr)
            return proc.returncode
    finally:
        try:
            os.unlink(tmp_script)
        except OSError:
            pass

    # Post-install verification
    new_bin = find_strata_binary(which_fn=which_fn, search_paths=strata_search_paths)
    if not new_bin:
        print(
            "aivory: installer finished, but `strata` binary was not found on PATH "
            "or in ~/.local/bin / ~/.strata/bin. Open a new shell or update PATH.",
            file=sys.stderr,
        )
        return 1

    ver = _get_strata_version(new_bin, run_fn=run_fn)
    print("")
    print(f"Strata installed: {new_bin} ({ver or 'version unknown'})")
    rec_env = report.recommended_env()
    if rec_env:
        env_str = " ".join(f"{k}={v}" for k, v in sorted(rec_env.items()))
        print(f"AMD post-install note: aivory will automatically pass `{env_str}` when launching Strata.")
    print("Next steps:")
    print("  aivory strata models                   # check models matching your VRAM/RAM")
    print("  aivory strata use <family> <model>     # save selection into active profile")
    print("  aivory opencode --strata               # launch OpenCode against local Strata")
    return 0


# --- Server lifecycle ---------------------------------------------------------

def strata_env_for_hardware(hw: AmdHardwareReport) -> dict[str, str]:
    env = dict(os.environ)
    env.update(hw.recommended_env())
    return env


def _pid_file() -> Path:
    return state_dir() / "strata.pid"


def _log_file() -> Path:
    return state_dir() / "strata.log"


def is_strata_reachable(port: int, timeout: float = 1.0) -> bool:
    url = f"http://127.0.0.1:{port}/v1/models"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 0) < 500
    except (urllib.error.URLError, OSError, TimeoutError):
        return False


def query_strata_models(port: int, timeout: float = 2.0) -> list[str]:
    url = f"http://127.0.0.1:{port}/v1/models"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError, ValueError):
        return []
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    ids: list[str] = []
    for entry in items:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"].strip():
            ids.append(entry["id"].strip())
    return ids


def build_strata_launch_cmd(strata_bin: str, profile: Profile) -> list[str]:
    cmd = [
        strata_bin,
        "launch",
        "--no-tui",
        "--yes",
        "--access", "local",
        "--port", str(profile.strata.port),
    ]
    if profile.strata.preset.strip():
        cmd.extend(["--preset", profile.strata.preset.strip()])
    else:
        if profile.strata.family.strip():
            cmd.extend(["--family", profile.strata.family.strip()])
        if profile.strata.model.strip():
            cmd.extend(["--model", profile.strata.model.strip()])
        if profile.strata.context.strip():
            cmd.extend(["--context", profile.strata.context.strip()])
    cmd.extend(profile.strata.extra_args)
    return cmd


def _tail_text(path: Path, max_lines: int = 20) -> str:
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-max_lines:])


def start_strata(
    profile: Profile,
    *,
    wait_seconds: int = 600,
    hw: AmdHardwareReport | None = None,
    popen_fn: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    reachable_fn: Callable[[int], bool] = is_strata_reachable,
) -> None:
    port = profile.strata.port
    if reachable_fn(port):
        print(f"aivory: Strata is already reachable on 127.0.0.1:{port}.")
        return

    report = hw if hw is not None else detect_amd_hardware()
    if not report.strata_bin:
        raise RuntimeError(
            "Strata CLI is not installed. Run `aivory strata setup` first."
        )

    sroot = state_dir()
    sroot.mkdir(parents=True, exist_ok=True)
    log_path = _log_file()
    pid_path = _pid_file()

    cmd = build_strata_launch_cmd(report.strata_bin, profile)
    env = strata_env_for_hardware(report)
    rec_env = report.recommended_env()
    if rec_env:
        env_info = " ".join(f"{k}={v}" for k, v in sorted(rec_env.items()))
        print(f"aivory: starting Strata with AMD env override: {env_info}", file=sys.stderr)
    print(f"aivory: launching {' '.join(cmd)} (log: {log_path})", file=sys.stderr)

    log_offset = log_path.stat().st_size if log_path.is_file() else 0

    def _flush_new_log(offset: int) -> tuple[int, bool]:
        if not log_path.is_file():
            return offset, False
        try:
            with log_path.open("rb") as rf:
                rf.seek(offset)
                chunk = rf.read()
        except OSError:
            return offset, False
        if not chunk:
            return offset, False
        sys.stderr.write(chunk.decode("utf-8", errors="replace"))
        sys.stderr.flush()
        return offset + len(chunk), True

    with log_path.open("ab") as logf:
        proc = popen_fn(
            cmd,
            env=env,
            stdout=logf,
            stderr=logf,
            start_new_session=True,
        )
    pid_path.write_text(f"{proc.pid}\n", encoding="utf-8")

    now = time.monotonic()
    deadline = now + wait_seconds
    hard_deadline = now + max(wait_seconds, 1800)
    exited_zero_deadline: float | None = None
    while time.monotonic() < deadline:
        log_offset, got_progress = _flush_new_log(log_offset)
        if got_progress and proc.poll() is None:
            deadline = min(hard_deadline, time.monotonic() + wait_seconds)
        if reachable_fn(port):
            log_offset, _ = _flush_new_log(log_offset)
            if proc.poll() is not None:
                try:
                    pid_path.unlink()
                except OSError:
                    pass
                print(f"aivory: Strata ready on 127.0.0.1:{port}.")
            else:
                print(f"aivory: Strata ready on 127.0.0.1:{port} (pid {proc.pid}).")
            return
        if proc.poll() is not None:
            log_offset, _ = _flush_new_log(log_offset)
            try:
                pid_path.unlink()
            except OSError:
                pass
            if proc.returncode != 0:
                tail = _tail_text(log_path)
                detail = f"\n{tail}" if tail else ""
                raise RuntimeError(
                    f"Strata exited early with code {proc.returncode}.{detail}"
                )
            # `strata launch --no-tui --yes` daemonizes and exits 0; allow a brief grace window.
            if exited_zero_deadline is None:
                exited_zero_deadline = min(hard_deadline, time.monotonic() + min(wait_seconds, 15))
            if time.monotonic() >= exited_zero_deadline:
                tail = _tail_text(log_path)
                detail = f"\n{tail}" if tail else ""
                raise RuntimeError(
                    f"Strata launcher exited with code 0, but 127.0.0.1:{port} is not reachable.{detail}"
                )
        time.sleep(0.5)

    _flush_new_log(log_offset)
    tail = _tail_text(log_path)
    detail = f"\n{tail}" if tail else ""
    raise RuntimeError(
        f"Timed out waiting for Strata on 127.0.0.1:{port} after {wait_seconds}s.{detail}"
    )


def ensure_strata_running(profile: Profile) -> None:
    if not is_strata_reachable(profile.strata.port):
        start_strata(profile)


def stop_strata(
    profile: Profile,
    *,
    strata_bin: str | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    kill_fn: Callable[[int, int], None] = os.kill,
    reachable_fn: Callable[[int], bool] = is_strata_reachable,
) -> None:
    bin_path = strata_bin if strata_bin is not None else find_strata_binary()
    if bin_path:
        stop_cmd = [bin_path, "launch", "--stop"]
        if profile.strata.preset.strip():
            stop_cmd.extend(["--preset", profile.strata.preset.strip()])
        try:
            run_fn(
                stop_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    pid_path = _pid_file()
    if pid_path.is_file():
        raw_pid = _read_text(pid_path)
        if raw_pid.isdigit() and reachable_fn(profile.strata.port):
            pid = int(raw_pid)
            try:
                kill_fn(pid, signal.SIGTERM)
            except OSError:
                pass
        try:
            pid_path.unlink()
        except OSError:
            pass
    print("aivory: Strata stop requested.")


def format_strata_status(profile: Profile) -> str:
    port = profile.strata.port
    reachable = is_strata_reachable(port, timeout=0.5)
    models = query_strata_models(port, timeout=1.0) if reachable else []
    bin_path = find_strata_binary()
    pid_path = _pid_file()
    pid_text = _read_text(pid_path) if pid_path.is_file() else "-"
    lines = [
        f"profile    : {profile.name}",
        f"enabled    : {'yes' if profile.strata.enabled else 'no'}",
        f"port       : {port}",
        *(
            [f"preset     : {profile.strata.preset}"]
            if profile.strata.preset.strip()
            else []
        ),
        f"family     : {profile.strata.family or '-'}",
        f"model      : {profile.strata.model or '-'}",
        f"context    : {profile.strata.context or '-'}",
        f"auto_start : {'yes' if profile.strata.auto_start else 'no'}",
        f"strata CLI : {bin_path or 'not installed'}",
        f"server     : {'reachable' if reachable else 'stopped'} (127.0.0.1:{port})",
        f"loaded     : {', '.join(models) if models else '-'}",
        f"pid file   : {pid_text}",
        f"log file   : {_log_file()}",
    ]
    return "\n".join(lines)


def open_strata_monitor(
    *,
    port: int = 8080,
    web: bool = False,
    strata_bin: str | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    popen_fn: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
    which_fn: Callable[[str], str | None] = shutil.which,
    reachable_fn: Callable[[int], bool] = is_strata_reachable,
) -> int:
    url = f"http://127.0.0.1:{port}"
    if not reachable_fn(port):
        print(
            f"aivory: Strata is not running on {url}. "
            "Start it with `aivory strata up` or `aivory opencode --strata`.",
            file=sys.stderr,
        )
        return 1

    if web:
        print(f"Strata web dashboard: {url}")
        if which_fn("xdg-open"):
            popen_fn(
                ["xdg-open", url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        return 0

    bin_path = strata_bin if strata_bin is not None else find_strata_binary(which_fn=which_fn)
    if not bin_path:
        raise RuntimeError("Strata CLI is not installed. Run `aivory strata setup` first.")
    proc = run_fn([bin_path, "monitor", "--url", url], check=False)
    return int(proc.returncode)
