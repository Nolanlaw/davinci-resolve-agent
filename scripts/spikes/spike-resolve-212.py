"""W0.3 Empirical Spike S3: DaVinci Resolve Studio 21.2.0.6 isolated headless (-nogui) API probe.

Strictly isolated:
- Copies Resolve Preferences (config.dat, .version) + guest User.db into a fresh run directory
  under E:/AI/creative-agent/runs/<run>/resolve-profile with its own disk database.
- Verifies all 8 persistent CreativeAgentResolveLocal-* firewall rules are active before launch.
- Verifies user's real AppData Resolve config.dat & dblist.conf SHA-256 before and after.
- Launches Resolve.exe -nogui (no GUI disruption), runs empirical probes on:
  1. Timeline.ExportFrame (frame_offset=0 & frame_offset=24, file + encodedString, playhead drift check,
     plus comparison against compute_offset_timecode fix vs ResolveMCP.exe tools_image.py:195 bug)
  2. TimelineItem node graph / describe_grade (GetNodeGraph, GetNumNodes, GetToolsInNode, SetCDL/GetCDL)
  3. TimelineItem Edit-page ResolveFX API (AddEffect / GetEffects / DeleteEffects / CopyAttributes)
  4. Resolve 21.2 PhotoAlbum API (GetPhotoAlbums / CreatePhotoAlbum / AddToPhotoAlbum)
- Calls resolve.Quit() cleanly and verifies process exit + untouched user preference hashes.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "mcp"))
from resolve_recipes import compute_offset_timecode, decode_timecode, timecode_rate  # noqa: E402

RESOLVE_INSTALL = Path(os.environ.get("RESOLVE_INSTALL_DIR", str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Blackmagic Design" / "DaVinci Resolve")))
RESOLVE_EXE = RESOLVE_INSTALL / "Resolve.exe"
RESOLVE_API = Path(os.environ.get(
    "RESOLVE_SCRIPT_API", "C:/ProgramData/Blackmagic Design/DaVinci Resolve/Support/Developer/Scripting"
))
RESOLVE_LIB = Path(os.environ.get("RESOLVE_SCRIPT_LIB", str(RESOLVE_INSTALL / "fusionscript.dll")))
FIXTURE_VIDEO = ROOT / "fixtures" / "public-flower.mp4"
FIXTURE_STILL = ROOT / "fixtures" / "照片 [测试]" / "canon-eos450d.cr2"


def sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def check_firewall_rules() -> int:
    cmd = [
        "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
        "@(Get-NetFirewallRule -Name 'CreativeAgentResolveLocal-*' -ErrorAction Stop | Where-Object { $_.Enabled -eq 'True' -and $_.Action -eq 'Block' }).Count",
    ]
    out = subprocess.check_output(cmd, text=True, timeout=15).strip()
    return int(out)


def check_resolve_not_running() -> bool:
    cmd = [
        "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
        "@(Get-Process -Name Resolve -ErrorAction SilentlyContinue).Count",
    ]
    return int(subprocess.check_output(cmd, text=True, timeout=10).strip()) == 0


def attach_resolve(timeout_sec: float = 90.0):
    modules_dir = str(RESOLVE_API / "Modules")
    if modules_dir not in sys.path:
        sys.path.insert(0, modules_dir)
    os.environ["RESOLVE_SCRIPT_API"] = str(RESOLVE_API)
    os.environ["RESOLVE_SCRIPT_LIB"] = str(RESOLVE_LIB)
    if hasattr(os, "add_dll_directory"):
        os.add_dll_directory(str(RESOLVE_INSTALL))
    import DaVinciResolveScript as dvr

    deadline = time.monotonic() + timeout_sec
    last_err = None
    while time.monotonic() < deadline:
        try:
            app = dvr.scriptapp("Resolve")
            if app is not None:
                return app
        except Exception as err:
            last_err = str(err)
        time.sleep(1.0)
    raise TimeoutError(f"Could not attach to headless Resolve within {timeout_sec}s (last_err={last_err})")


def safe_call(fn, *args, **kwargs):
    t0 = time.perf_counter()
    try:
        res = fn(*args, **kwargs)
        return {"ok": True, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2), "value": res}
    except Exception as err:
        return {"ok": False, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2), "error": f"{type(err).__name__}: {err}"}


def json_safe(obj):
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, dict):
        return {str(k): json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    return repr(obj)


def main() -> int:
    run_dir = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else (ROOT / "runs" / "phase0-spikes-20261126" / "resolve-212")
    run_dir.mkdir(parents=True, exist_ok=True)
    report_path = run_dir / "spike-resolve-212.json"

    report: dict = {
        "spike": "W0.3-S3-Resolve-21.2-Headless",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "run_dir": str(run_dir),
        "passed": False,
        "probes": {},
    }

    if not check_resolve_not_running():
        raise RuntimeError("Resolve.exe is already running; refusing to launch a competing instance.")

    fw_count = check_firewall_rules()
    report["firewall_local_rules_active"] = fw_count
    if fw_count < 8:
        raise RuntimeError(f"Expected 8 active CreativeAgentResolveLocal-* firewall rules, found {fw_count}")

    appdata_resolve = Path(os.environ["APPDATA"]) / "Blackmagic Design" / "DaVinci Resolve"
    user_config = appdata_resolve / "Preferences" / "config.dat"
    user_dblist = appdata_resolve / "Preferences" / "dblist.conf"
    before_hashes = {
        "config.dat": sha256_file(user_config),
        "dblist.conf": sha256_file(user_dblist),
    }
    report["user_prefs_before"] = before_hashes

    profile = run_dir / "resolve-profile"
    prefs = profile / "prefs"
    support = profile / "support"
    logs = profile / "logs"
    library = support / "Resolve Project Library"
    guest = library / "Resolve Projects" / "Users" / "guest"
    for d in (prefs, logs, guest / "Projects"):
        d.mkdir(parents=True, exist_ok=True)

    for fname in ("config.dat", ".version"):
        shutil.copy2(appdata_resolve / "Preferences" / fname, prefs / fname)
    shutil.copy2(
        appdata_resolve / "Support" / "Resolve Project Library" / "Resolve Projects" / "Users" / "guest" / "User.db",
        guest / "User.db",
    )
    (prefs / "dblist.conf").write_text(
        "Creative Agent Spike:" + str(library).replace(":", "") + ":*:::DISK\r\n",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["BMD_RESOLVE_CONFIG_DIR"] = str(prefs)
    env["BMD_RESOLVE_SUPPORT_DIR"] = str(support)
    env["BMD_RESOLVE_LOGS_DIR"] = str(logs)

    t_launch = time.perf_counter()
    proc = subprocess.Popen(
        [str(RESOLVE_EXE), "-nogui"],
        cwd=str(RESOLVE_INSTALL),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    report["pid"] = proc.pid
    resolve = None

    try:
        resolve = attach_resolve(timeout_sec=90.0)
        report["attach_elapsed_ms"] = round((time.perf_counter() - t_launch) * 1000, 2)
        report["product"] = resolve.GetProductName()
        report["version"] = resolve.GetVersionString()

        pm = resolve.GetProjectManager()
        db = pm.GetCurrentDatabase()
        report["database"] = json_safe(db)
        if (db or {}).get("DbName") != "Creative Agent Spike":
            raise RuntimeError(f"Isolated DB mismatch: {db!r}")

        proj_name = f"Spike212_{int(time.time())}"
        proj = pm.CreateProject(proj_name)
        if not proj:
            raise RuntimeError("Failed to create isolated project")
        proj.SetSetting("timelineResolutionWidth", "1280")
        proj.SetSetting("timelineResolutionHeight", "720")
        proj.SetSetting("timelineFrameRate", "24")

        pool = proj.GetMediaPool()
        media_inputs = [str(FIXTURE_VIDEO)]
        if FIXTURE_STILL.is_file():
            media_inputs.append(str(FIXTURE_STILL))
        imported = pool.ImportMedia(media_inputs) or []
        report["imported_count"] = len(imported)
        if not imported:
            raise RuntimeError("Failed to import fixture media")
        video_clip = next((c for c in imported if str(c.GetClipProperty("File Path")).lower().endswith(".mp4")), imported[0])

        tl = pool.CreateTimelineFromClips("Spike212_TL", [video_clip])
        if not tl:
            raise RuntimeError("Failed to create timeline from clip")
        proj.SetCurrentTimeline(tl)

        start_tc = tl.GetStartTimecode()
        fps = tl.GetSetting("timelineFrameRate")
        start_frame = tl.GetStartFrame()
        end_frame = tl.GetEndFrame()
        duration_frames = end_frame - start_frame
        playhead_before = tl.GetCurrentTimecode()

        # Probe 1: Timeline.ExportFrame (frame_offset=0 and offset=min(24, duration-1))
        offset_test = min(24, max(1, duration_frames - 1))
        frame0_path = run_dir / "export_frame_0.jpg"
        frame_off_path = run_dir / f"export_frame_{offset_test}.jpg"
        exp0 = safe_call(tl.ExportFrame, 0, {"outputType": "file", "filePath": str(frame0_path), "maxDimension": 640})
        exp_off = safe_call(tl.ExportFrame, offset_test, {"outputType": "file", "filePath": str(frame_off_path), "maxDimension": 640})
        exp_b64 = safe_call(tl.ExportFrame, offset_test, {"outputType": "encodedString", "encodedImageFormat": "jpg", "maxDimension": 320})
        playhead_after = tl.GetCurrentTimecode()

        b64_summary = dict(exp_b64)
        if exp_b64.get("ok") and isinstance(exp_b64.get("value"), dict):
            v = dict(exp_b64["value"])
            data_str = v.get("data") or v.get("image") or ""
            b64_summary["value"] = {k: (f"<len={len(val)}>" if isinstance(val, str) and len(val) > 120 else val) for k, val in v.items()}
            b64_summary["encoded_len"] = len(data_str) if isinstance(data_str, str) else 0

        report["probes"]["export_frame"] = {
            "start_timecode": start_tc,
            "fps": fps,
            "start_frame": start_frame,
            "end_frame": end_frame,
            "duration_frames": duration_frames,
            "playhead_before": playhead_before,
            "playhead_after": playhead_after,
            "playhead_drifted": playhead_before != playhead_after,
            "offset_tested": offset_test,
            "expected_offset_timecode_fixed": compute_offset_timecode(start_tc, offset_test, fps),
            "official_tools_image_bug_would_report": playhead_after,
            "frame0_file_call": json_safe(exp0),
            "frame0_file_bytes": frame0_path.stat().st_size if frame0_path.is_file() else 0,
            "frame_offset_file_call": json_safe(exp_off),
            "frame_offset_file_bytes": frame_off_path.stat().st_size if frame_off_path.is_file() else 0,
            "frame_offset_b64_call": json_safe(b64_summary),
            "frame0_vs_offset_sha256_differ": (
                sha256_file(frame0_path) != sha256_file(frame_off_path)
                if frame0_path.is_file() and frame_off_path.is_file() else None
            ),
        }

        # Probe 2: NodeGraph / describe_grade
        items = tl.GetItemListInTrack("video", 1) or []
        clip = items[0]
        graph_res = safe_call(clip.GetNodeGraph)
        node_probe: dict = {"get_node_graph_ok": graph_res["ok"]}
        if graph_res["ok"] and graph_res["value"] is not None:
            g = graph_res["value"]
            node_probe["num_nodes"] = safe_call(g.GetNumNodes)
            node_probe["node1_label_before"] = safe_call(g.GetNodeLabel, 1)
            node_probe["set_node1_label"] = safe_call(g.SetNodeLabel, 1, "Spike212_Balance")
            node_probe["node1_label_after"] = safe_call(g.GetNodeLabel, 1)
            node_probe["node1_tools_before"] = safe_call(g.GetToolsInNode, 1)
            node_probe["set_cdl"] = safe_call(clip.SetCDL, {
                "NodeIndex": "1", "Slope": "1.02 1.00 0.98",
                "Offset": "0.005 0.005 0.005", "Power": "1.01 1.01 1.01", "Saturation": "1.05"
            })
            node_probe["get_cdl"] = safe_call(clip.GetCDL, 1)
            node_probe["node1_tools_after"] = safe_call(g.GetToolsInNode, 1)
            node_probe["node1_enabled"] = safe_call(g.SetNodeEnabled, 1, True)
            node_probe["graph_methods_sample"] = sorted([m for m in dir(g) if not m.startswith("_")])
        report["probes"]["describe_grade_node_graph"] = json_safe(node_probe)

        # Probe 3: Edit-page ResolveFX API (AddEffect / GetEffects / DeleteEffects / CopyAttributes)
        fx_probe: dict = {
            "has_AddEffect": hasattr(clip, "AddEffect"),
            "has_GetEffects": hasattr(clip, "GetEffects"),
            "has_DeleteEffects": hasattr(clip, "DeleteEffects"),
            "has_CopyAttributes": hasattr(clip, "CopyAttributes"),
            "has_SetRightOffset": hasattr(clip, "SetRightOffset"),
            "has_AnalyzeAudioLevels": hasattr(clip, "AnalyzeAudioLevels"),
            "timeline_has_RippleDeleteSilence": hasattr(tl, "RippleDeleteSilence"),
            "project_has_PhotoAlbum_methods": [m for m in dir(proj) if "Photo" in m or "Album" in m],
            "clip_212_methods_found": [
                m for m in (
                    "AddEffect", "GetEffects", "DeleteEffects", "CopyAttributes",
                    "SetRightOffset", "AnalyzeAudioLevels", "GetVersionNameList",
                ) if hasattr(clip, m)
            ],
        }
        fx_probe["get_effects_initial"] = safe_call(clip.GetEffects) if hasattr(clip, "GetEffects") else None
        if hasattr(clip, "AddEffect"):
            # Try common ResolveFX name and also check return behavior
            fx_probe["add_effect_gaussian_blur"] = safe_call(clip.AddEffect, "Gaussian Blur")
            fx_probe["add_effect_film_grain"] = safe_call(clip.AddEffect, "Film Grain")
            fx_probe["get_effects_after_add"] = safe_call(clip.GetEffects) if hasattr(clip, "GetEffects") else None
            if fx_probe["get_effects_after_add"] and fx_probe["get_effects_after_add"].get("ok"):
                effs = fx_probe["get_effects_after_add"]["value"] or []
                fx_probe["effects_count_after_add"] = len(effs)
                if effs:
                    first_fx = effs[0]
                    fx_probe["effect_obj_methods"] = sorted([m for m in dir(first_fx) if not m.startswith("_")])
                    if hasattr(first_fx, "GetName"):
                        fx_probe["effect_0_name"] = safe_call(first_fx.GetName)
                    if hasattr(first_fx, "GetEnabled"):
                        fx_probe["effect_0_enabled"] = safe_call(first_fx.GetEnabled)
            if hasattr(clip, "DeleteEffects"):
                fx_probe["delete_effects"] = safe_call(clip.DeleteEffects)
                fx_probe["get_effects_after_delete"] = safe_call(clip.GetEffects)
        report["probes"]["edit_page_effects"] = json_safe(fx_probe)

        # Probe 4: Resolve 21.2 PhotoAlbum API (and verify community #336 report)
        photo_probe: dict = {
            "pool_photo_methods": [m for m in dir(pool) if "Photo" in m or "Album" in m],
            "project_photo_methods": [m for m in dir(proj) if "Photo" in m or "Album" in m],
            "resolve_photo_methods": [m for m in dir(resolve) if "Photo" in m or "Album" in m],
        }
        if hasattr(pool, "CreatePhotoAlbum"):
            photo_probe["pool_create_album"] = safe_call(pool.CreatePhotoAlbum, "SpikeAlbum")
        elif hasattr(proj, "CreatePhotoAlbum"):
            photo_probe["proj_create_album"] = safe_call(proj.CreatePhotoAlbum, "SpikeAlbum")
        if hasattr(pool, "GetPhotoAlbums"):
            photo_probe["pool_get_albums"] = safe_call(pool.GetPhotoAlbums)
        elif hasattr(proj, "GetPhotoAlbums"):
            photo_probe["proj_get_albums"] = safe_call(proj.GetPhotoAlbums)
        if hasattr(pool, "AddToPhotoAlbum"):
            photo_probe["pool_add_to_album_raw"] = safe_call(pool.AddToPhotoAlbum, [imported[-1]], "SpikeAlbum")
        elif hasattr(proj, "AddToPhotoAlbum"):
            photo_probe["proj_add_to_album_raw"] = safe_call(proj.AddToPhotoAlbum, [imported[-1]], "SpikeAlbum")
        report["probes"]["photo_album_212"] = json_safe(photo_probe)

        # Save, close, reopen round-trip check
        report["save_close_reopen"] = {
            "save": safe_call(pm.SaveProject),
            "close": safe_call(pm.CloseProject, proj),
        }
        reopened = pm.LoadProject(proj_name)
        if reopened:
            tl2 = reopened.GetTimelineByIndex(1)
            clip2 = (tl2.GetItemListInTrack("video", 1) or [None])[0] if tl2 else None
            report["save_close_reopen"]["reopen_ok"] = True
            report["save_close_reopen"]["reopen_cdl"] = json_safe(safe_call(clip2.GetCDL, 1) if clip2 else None)
            report["save_close_reopen"]["reopen_node1_label"] = json_safe(
                safe_call(clip2.GetNodeGraph().GetNodeLabel, 1) if clip2 else None
            )
            pm.CloseProject(reopened)
        else:
            report["save_close_reopen"]["reopen_ok"] = False

        report["passed"] = True
    finally:
        if resolve is not None:
            try:
                resolve.Quit()
            except Exception as err:
                report["quit_error"] = str(err)
        try:
            proc.wait(timeout=30)
            report["exit_code"] = proc.returncode
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            report["exit_code"] = proc.returncode
            report["forced_terminate"] = True

        after_hashes = {
            "config.dat": sha256_file(user_config),
            "dblist.conf": sha256_file(user_dblist),
        }
        report["user_prefs_after"] = after_hashes
        report["user_prefs_untouched"] = before_hashes == after_hashes
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print(json.dumps({
        "passed": report["passed"],
        "version": report.get("version"),
        "attach_elapsed_ms": report.get("attach_elapsed_ms"),
        "user_prefs_untouched": report.get("user_prefs_untouched"),
        "export_frame_ok": report["probes"].get("export_frame", {}).get("frame_offset_file_call", {}).get("ok"),
        "playhead_drifted": report["probes"].get("export_frame", {}).get("playhead_drifted"),
        "frames_differ": report["probes"].get("export_frame", {}).get("frame0_vs_offset_sha256_differ"),
        "report_path": str(report_path),
    }, ensure_ascii=False, indent=2))
    return 0 if report["passed"] and report.get("user_prefs_untouched") else 1


if __name__ == "__main__":
    raise SystemExit(main())
