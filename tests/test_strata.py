"""Unit tests for Step 4: AMD-focused Strata detector, installer, model picker, and lifecycle."""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

from aivory.cli import main as cli_main
from aivory.profiles import load_profile, save_profile, set_active_profile
from aivory.schema import RepoConfig, StrataConfig, default_profile
from aivory.strata import (
    build_strata_launch_cmd,
    detect_amd_hardware,
    evaluate_model_fit,
    format_amd_doctor_report,
    format_models_table,
    gfx_target_from_kfd_version,
    is_strata_reachable,
    list_strata_models,
    open_strata_monitor,
    query_strata_models,
    run_strata_setup,
    start_strata,
    stop_strata,
)

_DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])


def _seed_drm_and_kfd(
    root: Path,
    *,
    vendor: str,
    vram_gb: int,
    gtt_gb: int,
    gfx_kfd_version: str | None,
    render_minor: str = "128",
    ram_total_gb: int = 64,
    ram_avail_gb: int = 48,
    create_kfd: bool = True,
) -> dict[str, Path]:
    drm = root / "drm"
    dev = drm / "card0" / "device"
    (dev / "drm" / f"renderD{render_minor}").mkdir(parents=True)
    (dev / "vendor").write_text(vendor + "\n", encoding="utf-8")
    (dev / "mem_info_vram_total").write_text(str(vram_gb * (1024 ** 3)) + "\n", encoding="utf-8")
    (dev / "mem_info_gtt_total").write_text(str(gtt_gb * (1024 ** 3)) + "\n", encoding="utf-8")

    kfd_nodes = root / "kfd_nodes"
    if gfx_kfd_version is not None:
        node0 = kfd_nodes / "0"
        node0.mkdir(parents=True)
        (node0 / "properties").write_text("gfx_target_version 0\n", encoding="utf-8")
        node1 = kfd_nodes / "1"
        node1.mkdir(parents=True)
        (node1 / "properties").write_text(
            f"gfx_target_version {gfx_kfd_version}\ndrm_render_minor {render_minor}\n",
            encoding="utf-8",
        )

    kfd_dev = root / "dev" / "kfd"
    dri_dir = root / "dev" / "dri"
    dri_dir.mkdir(parents=True)
    (dri_dir / f"renderD{render_minor}").write_text("", encoding="utf-8")
    if create_kfd:
        kfd_dev.write_text("", encoding="utf-8")

    meminfo = root / "meminfo"
    meminfo.write_text(
        f"MemTotal: {ram_total_gb * 1024 * 1024} kB\n"
        f"MemAvailable: {ram_avail_gb * 1024 * 1024} kB\n",
        encoding="utf-8",
    )
    return {
        "drm_dir": drm,
        "kfd_nodes_dir": kfd_nodes,
        "kfd_dev": kfd_dev,
        "dri_dir": dri_dir,
        "meminfo_path": meminfo,
        "cache_dir": root / "cache",
    }


class TestAmdDetectionAndModels(unittest.TestCase):
    def test_gfx_target_conversion(self) -> None:
        self.assertEqual(gfx_target_from_kfd_version(110001), "gfx1101")
        self.assertEqual(gfx_target_from_kfd_version("110500"), "gfx1150")
        self.assertEqual(gfx_target_from_kfd_version("110501"), "gfx1151")
        self.assertEqual(gfx_target_from_kfd_version("120001"), "gfx1201")
        self.assertEqual(gfx_target_from_kfd_version("0"), "")
        self.assertEqual(gfx_target_from_kfd_version("invalid"), "")

    def test_rx7800xt_gfx1101_supported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed_drm_and_kfd(
                Path(tmp),
                vendor="0x1002",
                vram_gb=16,
                gtt_gb=32,
                gfx_kfd_version="110001",
                ram_total_gb=64,
                ram_avail_gb=50,
            )
            hw = detect_amd_hardware(
                **paths,
                kernel_version="6.12.1",
                user_groups=["andrea", "render", "video"],
                access_fn=lambda _p, _m: True,
                disk_usage_fn=lambda _p: _DiskUsage(500 * 1024**3, 100 * 1024**3, 400 * 1024**3),
                which_fn=lambda _cmd: None,
                strata_search_paths=[],
            )
            self.assertEqual(len(hw.gpus), 1)
            gpu = hw.gpus[0]
            self.assertEqual(gpu.gfx_target, "gfx1101")
            self.assertEqual(gpu.support, "supported")
            self.assertFalse(gpu.is_apu)
            self.assertEqual(gpu.vram_gb, 16.0)
            self.assertEqual(hw.recommended_env(), {})
            self.assertEqual(hw.missing_groups, [])
            self.assertEqual(hw.warnings, [])
            self.assertEqual(hw.effective_memory_budget_gb(), (16.0, 64.0))

            rows = list_strata_models(hw, use_plan=False)
            by_key = {(c.family, c.model): st for c, st, _ in rows}
            self.assertEqual(by_key[("qwen4-35b-a3b", "Compact")], "fits")
            self.assertEqual(by_key[("qwen4-35b-a3b", "Balanced")], "fits")
            self.assertEqual(by_key[("qwen", "q2_0")], "fits")
            self.assertEqual(by_key[("unsloth", "ud-q4_k_xl")], "tight")

            report = format_amd_doctor_report(hw, port=19999)
            self.assertIn("gfx1101", report)
            self.assertIn("RX 7800 XT", report)

            # Match real user RX 7800 XT (16 GB VRAM + 31.2 GB RAM)
            paths_31 = _seed_drm_and_kfd(
                Path(tmp) / "p31",
                vendor="0x1002",
                vram_gb=16,
                gtt_gb=16,
                gfx_kfd_version="110001",
                ram_total_gb=31,
                ram_avail_gb=19,
            )
            hw31 = detect_amd_hardware(
                **paths_31,
                kernel_version="7.3.10",
                user_groups=["andrea", "render", "video"],
                access_fn=lambda _p, _m: True,
                disk_usage_fn=lambda _p: _DiskUsage(1024 * 1024**3, 14 * 1024**3, 1010 * 1024**3),
                which_fn=lambda _cmd: None,
                strata_search_paths=[],
            )
            table31 = format_models_table(hw31, context="32k", use_plan=False)
            self.assertIn("Qwen4-35B-A3B MoE", table31)
            self.assertIn("qwen4-35b-a3b", table31)
            self.assertIn("Compact", table31)
            self.assertIn("Balanced", table31)
            self.assertIn("Qwen3.8-Flash-Next 125B MoE", table31)
            self.assertIn("ssd-stream", table31)
            rows31 = {(c.family, c.model): st for c, st, _ in list_strata_models(hw31, use_plan=False)}
            self.assertEqual(rows31[("qwen4-35b-a3b", "Compact")], "fits")
            self.assertIn(rows31[("qwen4-35b-a3b", "Balanced")], ("fits", "tight"))
            self.assertEqual(rows31[("qwen4-35b-a3b", "Ultra")], "ssd-stream")

    def test_ryzen_ai_360_pro_gfx1150_experimental(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed_drm_and_kfd(
                Path(tmp),
                vendor="0x1002",
                vram_gb=2,
                gtt_gb=16,
                gfx_kfd_version="110500",
                ram_total_gb=32,
                ram_avail_gb=22,
            )
            hw = detect_amd_hardware(
                **paths,
                kernel_version="6.9.5",
                user_groups=["andrea", "render", "video"],
                access_fn=lambda _p, _m: True,
                disk_usage_fn=lambda _p: _DiskUsage(500 * 1024**3, 100 * 1024**3, 200 * 1024**3),
                which_fn=lambda _cmd: None,
                strata_search_paths=[],
            )
            self.assertEqual(len(hw.gpus), 1)
            gpu = hw.gpus[0]
            self.assertEqual(gpu.gfx_target, "gfx1150")
            self.assertEqual(gpu.support, "experimental")
            self.assertTrue(gpu.is_apu)
            self.assertEqual(hw.recommended_env(), {"STRATA_EXPERIMENTAL_GFX1150": "1"})
            self.assertTrue(any("kernel >= 6.10" in w for w in hw.warnings))
            self.assertEqual(hw.effective_memory_budget_gb(), (16.0, 32.0))

            table = format_models_table(hw, context="32k", use_plan=False)
            self.assertIn("gfx1150", table)
            self.assertIn("APU", table)
            self.assertIn("coder", table)

    def test_missing_groups_and_kfd_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed_drm_and_kfd(
                Path(tmp),
                vendor="0x1002",
                vram_gb=16,
                gtt_gb=32,
                gfx_kfd_version="110001",
                create_kfd=False,
            )
            hw = detect_amd_hardware(
                **paths,
                kernel_version="6.12.0",
                user_groups=["andrea"],
                access_fn=lambda _p, _m: False,
                disk_usage_fn=lambda _p: _DiskUsage(100 * 1024**3, 85 * 1024**3, 15 * 1024**3),
                which_fn=lambda _cmd: None,
                strata_search_paths=[],
            )
            self.assertFalse(hw.kfd_present)
            self.assertEqual(hw.missing_groups, ["render", "video"])
            self.assertTrue(any("usermod -aG render,video" in w for w in hw.warnings))
            self.assertTrue(any("/dev/kfd is missing" in w for w in hw.warnings))
            self.assertTrue(any("Low free disk space" in w for w in hw.warnings))

    def test_non_amd_gpu_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed_drm_and_kfd(
                Path(tmp),
                vendor="0x10de",
                vram_gb=12,
                gtt_gb=0,
                gfx_kfd_version=None,
                create_kfd=False,
            )
            hw = detect_amd_hardware(
                **paths,
                kernel_version="6.12.0",
                user_groups=["andrea"],
                access_fn=lambda _p, _m: False,
                disk_usage_fn=lambda _p: _DiskUsage(100 * 1024**3, 10 * 1024**3, 90 * 1024**3),
                which_fn=lambda _cmd: None,
                strata_search_paths=[],
            )
            self.assertEqual(hw.gpus, [])
            self.assertEqual(hw.non_amd_gpus, ["card0 (NVIDIA)"])
            self.assertTrue(any("AMD GPUs/APUs only" in w for w in hw.warnings))

    def test_plan_json_and_setup_dry_run_and_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = _seed_drm_and_kfd(
                root,
                vendor="0x1002",
                vram_gb=16,
                gtt_gb=16,
                gfx_kfd_version="110500",
                ram_total_gb=32,
            )
            fake_bin = root / "strata"
            fake_bin.write_text("#!/bin/sh\necho strata 0.2.20\n", encoding="utf-8")
            os.chmod(fake_bin, 0o755)

            plan_cmds: list[list[str]] = []

            def fake_run(cmd, **_kw):
                if "--version" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, "strata 0.2.44\n", "")
                if "--plan" in cmd:
                    plan_cmds.append(list(cmd))
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        json.dumps({"fits": True, "summary": "OK via mock plan"}),
                        "",
                    )
                return subprocess.CompletedProcess(cmd, 0, "", "")

            hw = detect_amd_hardware(
                **paths,
                kernel_version="6.12.0",
                user_groups=["andrea", "render", "video"],
                access_fn=lambda _p, _m: True,
                disk_usage_fn=lambda _p: _DiskUsage(500 * 1024**3, 100 * 1024**3, 400 * 1024**3),
                run_fn=fake_run,
                which_fn=lambda cmd: str(fake_bin) if cmd == "strata" else None,
            )
            cpath = root / "plan-cache.json"
            rows = list_strata_models(
                hw, family="coder", context="32k", use_plan=True, cache_path=cpath, run_fn=fake_run
            )
            self.assertTrue(all(st == "fits" and "mock plan" in reason for _, st, reason in rows))

            # Verify --family qwen4-35b-a3b is explicitly passed for Qwen4-35B-A3B entries
            plan_cmds.clear()
            list_strata_models(
                hw, family="qwen4-35b-a3b", context="128k", use_plan=True, cache_path=cpath, run_fn=fake_run
            )
            self.assertTrue(plan_cmds)
            self.assertTrue(all("--family" in c and "qwen4-35b-a3b" in c for c in plan_cmds))
            first_count = len(plan_cmds)

            # Second call hits cache -> zero calls to run_fn
            plan_cmds.clear()
            cached_rows = list_strata_models(
                hw, family="qwen4-35b-a3b", context="128k", use_plan=True, cache_path=cpath, run_fn=fake_run
            )
            self.assertEqual(len(plan_cmds), 0)
            self.assertEqual(
                [c.model for c, _, _ in cached_rows],
                ["Compact", "Balanced", "Ultra", "GSQ-RCO-IQ3_S"],
            )

            # refresh=True bypasses cache -> re-probes all 4 entries
            plan_cmds.clear()
            list_strata_models(
                hw,
                family="qwen4-35b-a3b",
                context="128k",
                use_plan=True,
                refresh=True,
                cache_path=cpath,
                run_fn=fake_run,
            )
            self.assertEqual(len(plan_cmds), first_count)

            # Verify probe_strata_plan omits --family when empty
            from aivory.strata import probe_strata_plan
            plan_cmds.clear()
            probe_strata_plan(str(fake_bin), "", "Balanced", "128k", run_fn=fake_run)
            self.assertEqual(len(plan_cmds), 1)
            self.assertNotIn("--family", plan_cmds[0])

            # Real Strata 0.2.44 schema_version=1 JSON payloads
            balanced_payload = {
                "schema_version": 1,
                "ok": True,
                "plan": {
                    "warnings": [],
                    "model": {
                        "title": "Qwen Qwen4-35B-A3B Balanced",
                        "family": "qwen4-35b-a3b",
                        "model": "Balanced",
                        "model_gb": 24.9,
                    },
                    "download": {"gb": 24.9},
                    "drafting": "Drafting: MTP sidecar (on; --mtp off turns it off)",
                },
            }
            ultra_ssd_payload = {
                "schema_version": 1,
                "ok": True,
                "plan": {
                    "warnings": [
                        "Mistral 5 Nano NemoChonk-Nano-95B-A7B Ultra: may run slower.",
                        "NemoChonk-Nano-95B-A7B Ultra: part read from the SSD (slow): 10.0 GiB of 42.2 GiB of experts, the rest in video memory and RAM.",
                    ],
                    "model": {
                        "title": "Mistral 5 Nano NemoChonk-Nano-95B-A7B Ultra",
                        "family": "nemochonk",
                        "model": "Ultra",
                        "model_gb": 52.5,
                    },
                    "download": {"gb": 52.4},
                    "drafting": "Drafting: off (--mtp on turns it on)",
                },
            }
            qwen4_ultra_ok = {
                "schema_version": 1,
                "ok": True,
                "plan": {
                    "warnings": [],
                    "model": {
                        "title": "Qwen Qwen4-35B-A3B Ultra",
                        "family": "qwen4-35b-a3b",
                        "model": "Ultra",
                        "model_gb": 28.1,
                    },
                    "download": {"gb": 28.1},
                    "drafting": "Drafting: MTP sidecar (on)",
                },
            }
            qwen125_q2_ok = {
                "schema_version": 1,
                "ok": True,
                "plan": {
                    "warnings": [],
                    "model": {
                        "title": "Qwen3.8-Flash-Next Q2_0",
                        "family": "qwen",
                        "model": "q2_0",
                        "model_gb": 66.4,
                    },
                    "download": {"gb": 66.4},
                    "drafting": "Drafting: DFlash2",
                },
            }

            def real_plan_run(cmd, **_kw):
                if "--model" in cmd and "Balanced" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(balanced_payload), "")
                if "--model" in cmd and "Ultra" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(ultra_ssd_payload), "")
                return subprocess.CompletedProcess(cmd, 1, "", "not mocked")

            real_rows = list_strata_models(
                hw,
                family="qwen4-35b-a3b",
                context="128k",
                use_plan=True,
                refresh=True,
                cache_path=root / "real-cache.json",
                run_fn=real_plan_run,
            )
            by_model = {c.model: (c, st, reason) for c, st, reason in real_rows}
            b_cand, b_fit, b_note = by_model["Balanced"]
            self.assertEqual(b_fit, "fits")
            self.assertEqual(b_cand.disk_gb, 24.9)
            self.assertEqual(b_cand.arch, "Qwen Qwen4-35B-A3B Balanced")
            self.assertIn("MTP sidecar", b_note)
            u_cand, u_fit, u_note = by_model["Ultra"]
            self.assertEqual(u_fit, "ssd-stream")
            self.assertEqual(u_cand.disk_gb, 52.5)
            self.assertEqual(u_cand.arch, "Mistral 5 Nano NemoChonk-Nano-95B-A7B Ultra")
            self.assertIn("10.0 GiB", u_note)

            # Physical memory budget check:
            # 1. RX 7800 XT (16 GB VRAM + 31.2 GB RAM = 47.2 GB total)
            d_paths = _seed_drm_and_kfd(
                root / "rx7800",
                vendor="0x1002",
                vram_gb=16,
                gtt_gb=16,
                gfx_kfd_version="110001",
                ram_total_gb=31,
                ram_avail_gb=19,
            )
            hw_rx = detect_amd_hardware(
                **d_paths,
                kernel_version="7.3.10",
                user_groups=["andrea", "render", "video"],
                access_fn=lambda _p, _m: True,
                disk_usage_fn=lambda _p: _DiskUsage(1024 * 1024**3, 14 * 1024**3, 1010 * 1024**3),
                run_fn=fake_run,
                which_fn=lambda cmd: str(fake_bin) if cmd == "strata" else None,
            )

            def rx_plan_run(cmd, **_kw):
                if "Balanced" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(balanced_payload), "")
                if "Ultra" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(qwen4_ultra_ok), "")
                if "q2_0" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(qwen125_q2_ok), "")
                return subprocess.CompletedProcess(cmd, 1, "", "not mocked")

            rx_rows = list_strata_models(
                hw_rx,
                context="128k",
                use_plan=True,
                refresh=True,
                cache_path=root / "rx-cache.json",
                run_fn=rx_plan_run,
            )
            rx_map = {(c.family, c.model): (st, note) for c, st, note in rx_rows}
            self.assertEqual(rx_map[("qwen4-35b-a3b", "Balanced")][0], "fits")
            self.assertEqual(rx_map[("qwen4-35b-a3b", "Ultra")][0], "fits")
            self.assertEqual(rx_map[("qwen", "q2_0")][0], "ssd-stream")
            self.assertIn("exceeds", rx_map[("qwen", "q2_0")][1])

            # 2. APU (32 GB unified RAM -> must NOT double-count GTT + RAM)
            apu_fit, apu_note = evaluate_model_fit(
                hw,
                replace_cand := by_model["Balanced"][0],
                context="32k",
                plan_data={
                    "schema_version": 1,
                    "ok": True,
                    "plan": {"warnings": [], "model": {"model_gb": 35.0}},
                },
            )
            self.assertEqual(apu_fit, "fits" if replace_cand.disk_gb <= 32.0 * 0.92 else "ssd-stream")
            # Directly verify with disk_gb=35.0 on the 32 GB APU
            from dataclasses import replace as dc_replace
            apu_fit2, apu_note2 = evaluate_model_fit(
                hw,
                dc_replace(replace_cand, disk_gb=35.0),
                context="32k",
                plan_data={"schema_version": 1, "ok": True, "plan": {"warnings": []}},
            )
            self.assertEqual(apu_fit2, "ssd-stream")
            self.assertIn("unified RAM", apu_note2)

            # Fallback heuristic when plan_data is None
            fit, _ = evaluate_model_fit(hw, rows[0][0], context="32k", plan_data=None)
            self.assertIn(fit, ("fits", "tight", "ssd-stream", "too-large"))

            # dry-run setup
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = run_strata_setup(dry_run=True, hw=hw)
            self.assertEqual(rc, 0)
            self.assertIn("Dry run", out.getvalue())
            self.assertIn("STRATA_EXPERIMENTAL_GFX1150=1", out.getvalue())

            # --yes setup with mocked downloader & runner
            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2), contextlib.redirect_stderr(out2):
                rc2 = run_strata_setup(
                    assume_yes=True,
                    hw=hw,
                    download_fn=lambda _url: b"#!/bin/sh\nexit 0\n",
                    run_fn=fake_run,
                    which_fn=lambda cmd: str(fake_bin) if cmd == "strata" else None,
                )
            self.assertEqual(rc2, 0)
            self.assertIn("Strata installed:", out2.getvalue())
            self.assertIn("STRATA_EXPERIMENTAL_GFX1150=1", out2.getvalue())


class TestStrataLifecycleAndCli(unittest.TestCase):
    def test_http_reachability_query_start_stop(self) -> None:
        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = json.dumps({"data": [{"id": "qwen-moe-q2"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _fmt: str, *_args: object) -> None:
                return

        srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            self.assertTrue(is_strata_reachable(port))
            self.assertEqual(query_strata_models(port), ["qwen-moe-q2"])
        finally:
            srv.shutdown()
            srv.server_close()

        prof = default_profile("stlife", repos=[RepoConfig(path="/tmp/app", name="app")])
        prof.strata = StrataConfig(
            enabled=True,
            port=19876,
            family="qwen",
            model="q2_0",
            context="32k",
            extra_args=["--threads", "8"],
        )
        cmd = build_strata_launch_cmd("/usr/bin/strata", prof)
        self.assertEqual(
            cmd,
            [
                "/usr/bin/strata", "launch", "--no-tui", "--yes", "--access", "local",
                "--port", "19876", "--family", "qwen", "--model", "q2_0", "--context", "32k", "--threads", "8",
            ],
        )

        prof_preset = default_profile("stpre", repos=[RepoConfig(path="/tmp/app", name="app")])
        prof_preset.strata = StrataConfig(enabled=True, port=8080, preset="Office")
        self.assertEqual(
            build_strata_launch_cmd("/usr/bin/strata", prof_preset),
            ["/usr/bin/strata", "launch", "--no-tui", "--yes", "--access", "local", "--port", "8080", "--preset", "Office"],
        )

        prof_nofam = default_profile("stnf", repos=[RepoConfig(path="/tmp/app", name="app")])
        prof_nofam.strata = StrataConfig(enabled=True, port=8080, model="Balanced", context="32k")
        self.assertEqual(
            build_strata_launch_cmd("/usr/bin/strata", prof_nofam),
            ["/usr/bin/strata", "launch", "--no-tui", "--yes", "--access", "local", "--port", "8080", "--model", "Balanced", "--context", "32k"],
        )

        with tempfile.TemporaryDirectory() as tmp:
            old_state = os.environ.get("AIVORY_STATE_DIR")
            os.environ["AIVORY_STATE_DIR"] = str(Path(tmp) / "state")
            try:
                fake_proc = mock.MagicMock()
                fake_proc.pid = 43210
                fake_proc.poll.return_value = None
                fake_hw = mock.MagicMock()
                fake_hw.strata_bin = "/usr/bin/strata"
                fake_hw.recommended_env.return_value = {"STRATA_EXPERIMENTAL_GFX1150": "1"}

                calls = {"n": 0}

                def fake_reach(_port: int) -> bool:
                    calls["n"] += 1
                    return calls["n"] >= 2

                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    start_strata(
                        prof,
                        wait_seconds=5,
                        hw=fake_hw,
                        popen_fn=lambda *_a, **_kw: fake_proc,
                        reachable_fn=fake_reach,
                    )
                self.assertIn("Strata ready", out.getvalue())
                self.assertTrue((Path(tmp) / "state" / "strata.pid").is_file())

                with (
                    mock.patch("os.kill") as mkill,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    stop_strata(
                        prof,
                        strata_bin="/usr/bin/strata",
                        run_fn=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, "", ""),
                        kill_fn=mkill,
                        reachable_fn=lambda _p: True,
                    )
                    mkill.assert_called_once()
                self.assertFalse((Path(tmp) / "state" / "strata.pid").exists())

                # Daemonizing launcher exits 0 -> start_strata succeeds and removes exited launcher PID
                daemon_proc = mock.MagicMock()
                daemon_proc.pid = 55555
                daemon_proc.poll.return_value = 0
                daemon_proc.returncode = 0
                d_calls = {"n": 0}

                def daemon_reach(_port: int) -> bool:
                    d_calls["n"] += 1
                    return d_calls["n"] >= 2

                out_d = io.StringIO()
                with contextlib.redirect_stdout(out_d), contextlib.redirect_stderr(out_d):
                    start_strata(
                        prof,
                        wait_seconds=5,
                        hw=fake_hw,
                        popen_fn=lambda *_a, **_kw: daemon_proc,
                        reachable_fn=daemon_reach,
                    )
                self.assertIn("Strata ready", out_d.getvalue())
                self.assertFalse((Path(tmp) / "state" / "strata.pid").exists())

                # Launcher exits non-zero -> RuntimeError raised immediately
                fail_proc = mock.MagicMock()
                fail_proc.pid = 66666
                fail_proc.poll.return_value = 2
                fail_proc.returncode = 2
                with self.assertRaises(RuntimeError):
                    with contextlib.redirect_stderr(io.StringIO()):
                        start_strata(
                            prof,
                            wait_seconds=5,
                            hw=fake_hw,
                            popen_fn=lambda *_a, **_kw: fail_proc,
                            reachable_fn=lambda _p: False,
                        )

                # Progress written to strata.log is streamed live to stderr
                stream_proc = mock.MagicMock()
                stream_proc.pid = 77777
                stream_proc.poll.return_value = None

                def writing_popen(_cmd, stdout=None, **_kw):
                    stdout.write(b"Loading the model... 15 s\n")
                    stdout.flush()
                    return stream_proc

                s_calls = {"n": 0}

                def stream_reach(_port: int) -> bool:
                    s_calls["n"] += 1
                    return s_calls["n"] >= 2

                err_stream = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_stream):
                    start_strata(
                        prof,
                        wait_seconds=5,
                        hw=fake_hw,
                        popen_fn=writing_popen,
                        reachable_fn=stream_reach,
                    )
                self.assertIn("Loading the model... 15 s", err_stream.getvalue())

                # Silent hung launcher still times out after wait_seconds
                hang_proc = mock.MagicMock()
                hang_proc.pid = 88888
                hang_proc.poll.return_value = None
                with self.assertRaises(RuntimeError) as ctx_to:
                    with contextlib.redirect_stderr(io.StringIO()):
                        start_strata(
                            prof,
                            wait_seconds=1,
                            hw=fake_hw,
                            popen_fn=lambda *_a, **_kw: hang_proc,
                            reachable_fn=lambda _p: False,
                        )
                self.assertIn("Timed out", str(ctx_to.exception))
            finally:
                if old_state is None:
                    os.environ.pop("AIVORY_STATE_DIR", None)
                else:
                    os.environ["AIVORY_STATE_DIR"] = old_state

    def test_cli_strata_subcommands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            old_cfg = os.environ.get("AIVORY_CONFIG_DIR")
            old_state = os.environ.get("AIVORY_STATE_DIR")
            os.environ["AIVORY_CONFIG_DIR"] = str(root / "cfg")
            os.environ["AIVORY_STATE_DIR"] = str(root / "state")
            try:
                p = default_profile("scli", repos=[RepoConfig(path=str(repo), name="app")])
                save_profile(p)
                set_active_profile("scli")

                def run_cli(argv: list[str]) -> tuple[int, str]:
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                        rc = cli_main(argv)
                    return rc, buf.getvalue()

                rc, out = run_cli(["strata", "use", "coder", "q2_0", "--context", "64k", "--port", "8088"])
                self.assertEqual(rc, 0, out)
                loaded = load_profile("scli")
                self.assertTrue(loaded.strata.enabled)
                self.assertEqual(loaded.strata.preset, "")
                self.assertEqual(loaded.strata.family, "coder")
                self.assertEqual(loaded.strata.model, "q2_0")
                self.assertEqual(loaded.strata.context, "64k")
                self.assertEqual(loaded.strata.port, 8088)

                # 1-arg model without family (e.g. Qwen4-35B-A3B Balanced)
                rc, out = run_cli(["strata", "use", "Balanced", "--context", "32k"])
                self.assertEqual(rc, 0, out)
                loaded = load_profile("scli")
                self.assertEqual(loaded.strata.family, "")
                self.assertEqual(loaded.strata.model, "Balanced")
                self.assertEqual(loaded.strata.preset, "")

                # --preset form
                rc, out = run_cli(["strata", "use", "--preset", "Office", "--port", "8085"])
                self.assertEqual(rc, 0, out)
                loaded = load_profile("scli")
                self.assertEqual(loaded.strata.preset, "Office")
                self.assertEqual(loaded.strata.port, 8085)

                rc, out = run_cli(["strata", "status"])
                self.assertEqual(rc, 0, out)
                self.assertIn("8085", out)
                self.assertIn("Office", out)

                with mock.patch("aivory.strata.list_strata_presets", return_value="Office"):
                    rc, out = run_cli(["strata", "presets"])
                    self.assertEqual(rc, 0, out)
                    self.assertIn("Office", out)

                rc, out = run_cli(["strata", "doctor"])
                self.assertEqual(rc, 0, out)
                self.assertIn("Strata AMD Hardware", out)

                rc, out = run_cli(["strata", "models", "--family", "qwen", "--no-plan"])
                self.assertEqual(rc, 0, out)
                self.assertIn("qwen", out)

                with mock.patch("aivory.strata.format_models_table", return_value="ok-refresh") as m_fmt:
                    rc, out = run_cli(["strata", "models", "--refresh"])
                    self.assertEqual(rc, 0, out)
                    self.assertIn("ok-refresh", out)
                    self.assertTrue(m_fmt.call_args.kwargs["refresh"])
                    self.assertTrue(m_fmt.call_args.kwargs["use_plan"])

                # open_strata_monitor unit checks
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc = open_strata_monitor(port=8085, reachable_fn=lambda _p: False)
                self.assertEqual(rc, 1)
                self.assertIn("not running", err_buf.getvalue())

                tui_cmds: list[list[str]] = []

                def fake_tui_run(cmd, **_kw):
                    tui_cmds.append(list(cmd))
                    return subprocess.CompletedProcess(cmd, 0)

                rc = open_strata_monitor(
                    port=8085,
                    web=False,
                    strata_bin="/usr/bin/strata",
                    run_fn=fake_tui_run,
                    reachable_fn=lambda _p: True,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(tui_cmds, [["/usr/bin/strata", "monitor", "--url", "http://127.0.0.1:8085"]])

                popen_cmds: list[list[str]] = []
                web_buf = io.StringIO()
                with contextlib.redirect_stdout(web_buf):
                    rc = open_strata_monitor(
                        port=8085,
                        web=True,
                        which_fn=lambda cmd: "/usr/bin/xdg-open" if cmd == "xdg-open" else None,
                        popen_fn=lambda cmd, **_kw: popen_cmds.append(list(cmd)),
                        reachable_fn=lambda _p: True,
                    )
                self.assertEqual(rc, 0)
                self.assertIn("http://127.0.0.1:8085", web_buf.getvalue())
                self.assertEqual(popen_cmds, [["xdg-open", "http://127.0.0.1:8085"]])

                # CLI `aivory strata monitor` and `monitor --web`
                with mock.patch("aivory.strata.open_strata_monitor", return_value=0) as m_mon:
                    rc, _ = run_cli(["strata", "monitor"])
                    self.assertEqual(rc, 0)
                    self.assertEqual(m_mon.call_args.kwargs, {"port": 8085, "web": False})
                    rc, _ = run_cli(["strata", "monitor", "--web"])
                    self.assertEqual(rc, 0)
                    self.assertEqual(m_mon.call_args.kwargs, {"port": 8085, "web": True})

                rc, out = run_cli(["strata", "setup", "--dry-run"])
                self.assertEqual(rc, 0, out)
                self.assertIn("Dry run", out)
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
