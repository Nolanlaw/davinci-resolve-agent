"""Run Phase 4 Resolve 21.2 probes against a task-owned headless profile."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from uuid import uuid4


sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
SPIKE = ROOT / "scripts/spikes/spike-resolve-212.py"
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts/mcp")]
from resolve_drx_tiered import resolve_drx_grade_tiered
from resolve_pro_212 import (apply_fusion_plan, build_fusion_plan, clip_effects, describe_grade, export_fusion_comp,
                             fusion_tools, import_fusion_comp, photo_album, sequence, timeline_ops,
                             verify_fusion_plan, verify_three_layers)
from resolve_recipes import export_frame_fixed

SPEC = importlib.util.spec_from_file_location("phase0_resolve_212", SPIKE)
spike = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(spike)

VIDEO_DIR = Path(os.environ.get("PHASE4_RESOLVE_FIXTURES") or ROOT / "fixtures" / "视频 [测试]").resolve()
VIDEOS = [VIDEO_DIR / name for name in ("01 口播.mp4", "02 花朵 [B-roll].mp4")]
MEDIA_TOOLS = Path(os.environ.get("CREATIVE_FFMPEG_DIR") or Path(shutil.which("ffmpeg") or ".").parent)
SOURCE_PREFS = ("config.dat", "dblist.conf")
LIBRARY = "Creative Agent Phase 4"
TIMELINE = "Phase 4 Isolated Timeline"
PROBES = (
    "resolve_clip_effects_212", "resolve_timeline_ops_212", "resolve_describe_grade_i18n",
    "resolve_fusion_comp_builder", "resolve_drx_grade_tiered", "resolve_export_frame_fixed",
    "resolve_verify_deliverable_3layer", "resolve_photo_album_212",
)


def required(value, message):
    if not value:
        raise RuntimeError(message)
    return value


def success(receipt):
    return required(receipt if receipt.get("ok") is True else None, json.dumps(spike.json_safe(receipt), ensure_ascii=False))


def phase4_exe():
    return spike.RESOLVE_EXE


def profile_paths():
    appdata = Path(os.environ["APPDATA"]) / "Blackmagic Design" / "DaVinci Resolve"
    prefs = appdata / "Preferences"
    guest = appdata / "Support" / "Resolve Project Library" / "Resolve Projects" / "Users" / "guest" / "User.db"
    return prefs, guest


def pinned_media_tools():
    ffmpeg = Path(os.environ.get("FFMPEG_BIN") or MEDIA_TOOLS / "ffmpeg.exe")
    ffprobe = Path(os.environ.get("FFPROBE_BIN") or MEDIA_TOOLS / "ffprobe.exe")
    for tool in (ffmpeg, ffprobe):
        resolved = tool.resolve()
        if resolved.is_relative_to((ROOT / "runtime/ffmpeg").resolve()):
            raise RuntimeError("Choose the Medium-IL FFmpeg and ffprobe")
        required(resolved.is_file(), f"Required media tool missing: {tool}")
        version = subprocess.check_output([str(resolved), "-version"], timeout=15,
                                          creationflags=subprocess.CREATE_NO_WINDOW).splitlines()[0]
        if not version.startswith(tool.stem.encode() + b" version 9.0.2"):
            raise RuntimeError("Expected the pinned FFmpeg/ffprobe 9.0.2 runtime")
    return str(ffmpeg.resolve()), str(ffprobe.resolve())


def create_live_dir(path):
    workspace = ROOT.resolve()
    absolute = Path(os.path.abspath(path))
    relative = absolute.relative_to(workspace)
    first = relative.parts[0].lower() if relative.parts else ""
    protected = {"", "upstream", "runtime", "fixtures", "evidence", "releases", "scripts", "tests", "docs"}
    if first in protected or first.startswith("."):
        raise ValueError("Choose a fresh work directory under the workspace")
    parent = workspace
    for component in relative.parts[:-1]:
        parent = parent / component
        parent.mkdir(exist_ok=True)
        if parent.is_symlink() or parent.is_junction():
            raise ValueError("Run directory parent is a link")
    absolute.mkdir()


def prepare_profile(out, user_prefs, guest_database):
    profile = out / "resolve-profile"
    prefs, support, logs = [profile / name for name in ("prefs", "support", "logs")]
    library = support / "Resolve Project Library"
    guest = library / "Resolve Projects" / "Users" / "guest"
    for directory in (prefs, logs, guest / "Projects"):
        directory.mkdir(parents=True)
    for name in ("config.dat", ".version"):
        shutil.copy2(user_prefs / name, prefs / name)
    shutil.copy2(guest_database, guest / "User.db")
    (prefs / "dblist.conf").write_bytes(
        (LIBRARY + ":" + str(library).replace(":", "") + ":*:::DISK\r\n").encode("utf-8"))
    return {**os.environ, "BMD_RESOLVE_CONFIG_DIR": str(prefs),
            "BMD_RESOLVE_SUPPORT_DIR": str(support), "BMD_RESOLVE_LOGS_DIR": str(logs)}


def clip_name(clip):
    return str(clip.GetName())


def select_h264_format(project):
    attempted = []
    for container in ("mp4", "mov"):
        codecs = (project.GetRenderCodecs(container) or {}).items()
        candidates = [(label, codec) for label, codec in codecs
                      if codec and re.search(r"h[ .]?264", f"{label} {codec}", re.I)]
        candidates.sort(key=lambda candidate: "nvidia" not in candidate[0].casefold())
        for label, codec in candidates:
            attempted.append(f"{container}/{label}")
            if project.SetCurrentRenderFormatAndCodec(container, codec):
                return container, codec
    raise RuntimeError(f"Resolve rejected all available MP4/MOV H.264 encoders: {attempted}")


class IsolatedProject:
    def __init__(self, app, out, files):
        self.app, self.out = app, out
        self.manager = required(app.GetProjectManager(), "No Resolve project manager")
        current = self.manager.GetCurrentDatabase() or {}
        if current.get("DbName") != LIBRARY:
            raise RuntimeError("Resolve connected to a different database: " + repr(current.get("DbName")))
        self.name = "Phase4_" + uuid4().hex[:12]
        self.project = required(self.manager.CreateProject(self.name), "Could not create the isolated project")
        for key, value in (("timelineResolutionWidth", "1920"), ("timelineResolutionHeight", "1080"),
                           ("timelineFrameRate", "24"), ("colorSpaceTimeline", "Rec.709 Gamma 2.4"),
                           ("colorSpaceOutput", "Rec.709 Gamma 2.4")):
            required(self.project.SetSetting(key, value), "Resolve rejected " + key)
        self.project.SetSetting("videoMonitoringUse444SDI", "0")
        self.files = files
        self.pool = self.project.GetMediaPool()
        imported = sequence(self.pool.ImportMedia([str(file) for file in files]))
        by_path = {os.path.normcase(os.path.normpath(clip.GetClipProperty("File Path"))): clip
                   for clip in imported}
        ordered = [by_path[os.path.normcase(os.path.normpath(str(file)))] for file in files]
        self.timeline = required(self.pool.CreateTimelineFromClips(TIMELINE, [
            {"mediaPoolItem": clip, "startFrame": 0, "endFrame": 47} for clip in ordered
        ]), "Could not create the timeline")
        required(self.project.SetCurrentTimeline(self.timeline), "Could not select the isolated timeline")
        self.clip_names = [clip_name(clip) for clip in ordered]
        required(self.manager.SaveProject(), "Could not save the initial project")

    def reopen(self):
        required(self.manager.SaveProject(), "Project save failed")
        required(self.manager.CloseProject(self.project), "Project close failed")
        self.project = required(self.manager.LoadProject(self.name), "Project reopen failed")
        self.pool = self.project.GetMediaPool()
        self.timeline = required(self.project.GetCurrentTimeline(), "Reopened project has no timeline")
        if self.timeline.GetName() != TIMELINE:
            raise RuntimeError("Reopen selected a different timeline")

    def clips(self, track="video", *, timeline=None):
        timeline = self.timeline if timeline is None else timeline
        all_items = [item for index in range(1, timeline.GetTrackCount(track) + 1)
                     for item in sequence(timeline.GetItemListInTrack(track, index))]
        return sorted(all_items, key=lambda item: item.GetStart())

    def effects(self):
        required(self.app.OpenPage("edit"), "Could not select the Edit page")
        catalog = success(clip_effects(self.app, "available", category="ofx"))["effects"]
        # Select a built-in Blur from the native catalog. An arbitrary third-party
        # effect could require an unrelated license or a modal interface.
        builtins = [entry for entry in catalog if re.search("gaussian|高斯|boxblur|盒式模糊", str(entry), re.I)]
        effect = required(builtins, "Native catalog did not list an eligible built-in blur")[0]["id"]
        clip = self.clips()[0]
        item = clip.GetUniqueId()
        added = success(clip_effects(self.app, "add", "ofx", item, effect_id=effect))
        initial = success(clip_effects(self.app, "list", "ofx", item))
        self.reopen()
        required(self.app.OpenPage("edit"), "Could not restore the Edit page")
        new_id = self.clips()[0].GetUniqueId()
        reopened = success(clip_effects(self.app, "list", "ofx", new_id))
        indices = [value["index"] for value in reopened["effects"] if value.get("id") == effect]
        required(indices, "Effects did not persist across project reopen")
        after = success(clip_effects(self.app, "delete", "ofx", new_id, indices=indices))
        if any(value.get("id") == effect for value in after["effects"]):
            raise RuntimeError("Deleted effect still appears in native readback")
        return {"ok": True, "available_count": len(catalog), "effect_id": effect, "added": added,
                "initial": initial, "reopened": reopened, "after_delete": after}

    def timeline_actions(self):
        required(self.app.OpenPage("edit"), "Could not select Edit for the timeline probe")
        first, second = self.clips()[:2]
        audio = required(self.clips("audio"), "Imported dialogue timeline has no audio clip")[0]
        modes = [mode for mode in sequence(self.timeline.GetNormalizeAudioModes())
                 if mode not in ("Sample Peak Program", "True Peak")]
        standard = next((mode for mode in modes if "1770" in mode or "R128" in mode), modes[0] if modes else None)
        required(standard, "No native loudness analysis standard returned")
        loudness = success(timeline_ops(self.app, "analyze_audio_levels",
                                       {"item_id": audio.GetUniqueId(), "standard": standard}))
        required(first.SetProperty("Opacity", 93.0), "Opacity setup was refused")
        copied = success(timeline_ops(self.app, "copy_attributes", {
            "item_id": first.GetUniqueId(), "target_item_ids": [second.GetUniqueId()], "options": {"opacity": True},
        }))
        opacity = float(second.GetProperty("Opacity"))
        if abs(opacity - 93.0) > 0.01:
            raise RuntimeError(f"CopyAttributes opacity readback was {opacity}")
        left_before = first.GetLeftOffset(False)
        right = int(first.GetRightOffset(False))
        trimmed = success(timeline_ops(self.app, "set_right_offset",
                                      {"item_id": first.GetUniqueId(), "offset": right + 1}))
        left_after = first.GetLeftOffset(False)
        if left_before is None or left_before != left_after:
            raise RuntimeError("Left offset changed while setting the right offset")
        # Restore the 1-frame trim so the timeline stays gap-free for Deliver DRC.
        success(timeline_ops(self.app, "set_right_offset",
                             {"item_id": first.GetUniqueId(), "offset": right}))
        silence = self.ripple_silence_on_copy()
        return {"ok": True, "audio": loudness, "copy_attributes": copied, "opacity": opacity,
                "left_offset_before": left_before, "left_offset_after": left_after, "trim": trimmed,
                "ripple_delete_silence": silence}

    def ripple_silence_on_copy(self):
        copy = required(self.timeline.DuplicateTimeline("Phase 4 R02 Silence Probe"),
                        "Could not duplicate the timeline for R02")

        def audio_ranges():
            return [(clip_name(item), item.GetStart(), item.GetEnd()) for item in self.clips("audio", timeline=copy)]

        try:
            required(self.project.SetCurrentTimeline(copy), "Could not select the R02 timeline copy")
            before = required(audio_ranges(), "The R02 timeline copy has no audio")
            try:
                result = timeline_ops(self.app, "ripple_delete_silence", {})
            except ValueError as error:
                return {"work_order": "R02", "ok": False, "callable": False, "error": str(error),
                        "audio_ranges_before": before, "audio_ranges_after": before}
            after = audio_ranges()
            return {"work_order": "R02", "callable": True, **result, "audio_ranges_before": before, "audio_ranges_after": after,
                    "audio_changed": before != after}
        finally:
            required(self.project.SetCurrentTimeline(self.timeline), "Could not restore the isolated timeline after R02")
            required(self.pool.DeleteTimelines([copy]), "Could not delete the R02 timeline copy")

    def albums(self):
        required(self.app.OpenPage("media"), "Could not select Media page for the album probe")
        from PIL import Image

        still = self.out / "phase4-still.png"
        Image.new("RGB", (240, 160), (80, 140, 195)).save(still)
        photos = required(sequence(self.pool.ImportMedia([str(still)])), "Could not import the album still")
        photo = photos[0].GetUniqueId()
        def attempt(action, params):
            try:
                return photo_album(self.app, action, params)
            except Exception as error:
                return {"ok": False, "native_action": action, "error": str(error)}

        listing = attempt("list", {})
        empty = attempt("create_empty", {"name": "Phase4 empty"})
        added = None
        if empty.get("ok"):
            added = attempt("add", {"photo_ids": [photo], "album_id": empty["album"]["id"]})
        from_photos = attempt("create_from_photos", {"name": "Phase4 from photo", "photo_ids": [photo]})
        after = attempt("list", {})
        results = [row for row in (listing, empty, added, from_photos, after) if row is not None]
        created = bool((added or {}).get("ok") or from_photos.get("ok"))
        reproduced = any(row.get("code") == "PHOTO_ALBUM_EMPTY_RETURN"
                         and str(row.get("reference", "")).endswith("/336") for row in results)
        return {"ok": created or reproduced, "album_with_photo_confirmed": created, "issue_336_reproduced": reproduced,
                "initial": listing, "create_empty": empty, "add": added, "create_from_photos": from_photos, "after": after}

    def localization(self):
        required(self.app.OpenPage("color"), "Could not select the Color page")
        clip = self.clips()[0]
        required(clip.SetCDL({"NodeIndex": "1", "Slope": "1.02 1.00 1.00", "Offset": "0 0 0",
                              "Power": "1 1 1", "Saturation": "1.01"}), "Native grade setup failed")
        grade = success(describe_grade(clip))
        localized = [tool for node in grade["nodes"] for tool in node["tools"]
                     if re.search(r"[\u3400-\u9fff]", str(tool["native_name"]))]
        confirmed = bool(localized) and all(tool["tool_id"] for tool in localized)
        return {"ok": confirmed, "localized_names": localized, "grade": grade,
                "error": None if confirmed else "Isolated host did not produce Chinese tool names mapped to canonical IDs"}

    def fusion(self):
        required(self.app.OpenPage("fusion"), "Could not select the Fusion page")
        clip = self.clips()[0]
        comp = clip.GetFusionCompByIndex(1) or required(clip.AddFusionComp(), "The clip did not accept a new Fusion composition")
        nodes = [{"id": "Phase4Title", "type": "TextPlus", "inputs": {"StyledText": '重开 "Phase 4"'}},
                 {"id": "Phase4Transform", "type": "Transform", "inputs": {"Size": 0.96}}]
        plan = build_fusion_plan(nodes, [{"source": "Phase4Title", "target": "Phase4Transform", "input": "Input"}])
        applied = success(apply_fusion_plan(comp, plan))
        comp_names_before = list(sequence(clip.GetFusionCompNameList()))
        before_tools = list(fusion_tools(comp))
        (self.out / "phase4-fusion.setting").write_text(plan["setting"], encoding="utf-8")

        def reopen_fusion_clip():
            self.reopen()
            required(self.app.OpenPage("fusion"), "Could not restore the Fusion page after reopen")
            return self.clips()[0]

        native_comp = self.out / "phase4-fusion.comp"
        export_fusion_comp(clip, native_comp)
        target = reopen_fusion_clip()
        attached_tools = verify_fusion_plan(import_fusion_comp(target, native_comp), plan)
        reopened_clip = reopen_fusion_clip()
        comp_names_after = list(sequence(reopened_clip.GetFusionCompNameList()))
        expected = {node["id"] for node in nodes}
        count = max(reopened_clip.GetFusionCompCount() or 0, len(comp_names_after))
        receipt = {"applied": applied, "before_tools": before_tools, "attached_tools": attached_tools,
                   "comp_names_before": comp_names_before, "comp_names_after": comp_names_after,
                   "comp_path": str(native_comp)}
        for index in range(1, count + 1):
            reopened = reopened_clip.GetFusionCompByIndex(index)
            if not reopened and index <= len(comp_names_after):
                reopened = reopened_clip.GetFusionCompByName(comp_names_after[index - 1])
            if reopened and expected <= fusion_tools(reopened).keys():
                return {"ok": True, **receipt, "reopened_tools": verify_fusion_plan(reopened, plan)}
        return {"ok": False, **receipt, "error": "No reopened Fusion composition contained the exported nodes"}

    def drx(self):
        required(self.app.OpenPage("color"), "Could not select Color for the DRX probe")
        path = self.out / "phase4-tier1.drx"
        encoded = success(resolve_drx_grade_tiered({"saturation": 67, "gain": {"master": 1.07}}, False,
                                                  output_drx_path=str(path)))
        if encoded["tier_audit"]["live_verified"] != ["gain", "saturation"]:
            raise RuntimeError("Unexpected DRX evidence tier")
        clip = self.clips()[1]
        graph = required(clip.GetNodeGraph(), "No native destination graph")
        before = success(describe_grade(clip))
        # Applying the generated DRX is an experimental native acceptance at this
        # surface. A refusal or unchanged readback is kept in the receipt.
        try:
            accepted = bool(graph.ApplyGradeFromDRX(str(path), 0))
            after = describe_grade(clip)
            self.reopen()
            required(self.app.OpenPage("color"), "Could not restore Color after reopening")
            reopened = describe_grade(self.clips()[1])
            return {"ok": accepted and bool(after.get("ok")) and before != after and reopened == after,
                    "encoded": encoded, "applied": accepted, "before": before, "after": after, "reopened": reopened}
        except Exception as error:
            return {"ok": False, "encoded": encoded, "error": str(error)}

    def frames(self):
        required(self.app.OpenPage("edit"), "Could not select Edit for frame export")
        playhead_before = self.timeline.GetCurrentTimecode()
        paths = [self.out / f"frame-{offset}.jpg" for offset in (0, 10)]
        frames = [success(export_frame_fixed(lambda: self.app, offset, path, max_dimension=640))
                  for offset, path in zip((0, 10), paths, strict=True)]
        playhead_after = self.timeline.GetCurrentTimecode()
        from PIL import Image, ImageChops

        with Image.open(paths[0]) as first, Image.open(paths[1]) as second:
            different = ImageChops.difference(first.convert("RGB"), second.convert("RGB")).getbbox() is not None
        drifted = not playhead_before or playhead_before != playhead_after
        return {"ok": different and not drifted, "playhead_before": playhead_before, "playhead_after": playhead_after,
                "playhead_drifted": drifted, "frames_differ": different, "frames": frames}

    def render(self):
        project = self.project
        required(project.SetCurrentTimeline(self.timeline), "Could not re-select isolated timeline for Deliver")
        required(self.app.OpenPage("deliver"), "Could not select Deliver")
        project.DeleteAllRenderJobs()
        required(not sequence(project.GetRenderJobList()), "Could not clear the isolated render queue")
        container, codec = select_h264_format(project)
        required(project.SetCurrentRenderMode(1), "Could not select single-clip rendering")
        active_format = project.GetCurrentRenderFormatAndCodec()
        required(project.SetRenderSettings({"SelectAllFrames": True, "TargetDir": str(self.out),
                 "CustomName": "phase4-delivery", "ExportVideo": True, "ExportAudio": True, "Quality": 18000,
                 "ColorSpaceTag": "Rec.709", "GammaTag": "Rec.709"}),
                 "Resolve rejected render settings")
        job = required(project.AddRenderJob(), "Could not queue the isolated render")
        queued_job = next((entry for entry in sequence(project.GetRenderJobList()) if entry.get("JobId") == job), {})
        output = self.out / f"phase4-delivery.{container}"
        directory, filename = queued_job.get("TargetDir"), queued_job.get("OutputFilename")
        queued_output = (Path(directory) / filename).resolve() if directory and filename else None
        receipt = {"job_id": job, "requested_format": container, "requested_codec": codec,
                   "active_format": active_format, "queued_job": queued_job,
                   "queued_output_path": str(queued_output) if queued_output else None, "output_path": str(output)}
        if queued_output != output.resolve():
            return {"ok": False, **receipt, "error": "Queued job did not target the expected MP4/MOV file"}
        required(project.StartRendering([job], False), "Could not start the isolated render")
        deadline = time.monotonic() + 300
        while project.IsRenderingInProgress():
            if time.monotonic() >= deadline:
                project.StopRendering()
                raise RuntimeError("Isolated render exceeded 300 seconds")
            time.sleep(0.5)
        status = project.GetRenderJobStatus(job) or {}
        receipt["render_status"] = status
        if status.get("JobStatus") not in ("Complete", "Completed") or not output.is_file() or output.stat().st_size == 0:
            candidates = sorted(self.out.glob("phase4-delivery*"))
            return {"ok": False, **receipt, "files": [path.name for path in candidates],
                    "error": "Resolve did not complete the expected MP4/MOV render"}
        drc = verify_three_layers("deliverable", media_path=str(output),
                                  profile={"name": "broadcast-rec709", "require_audio": True,
                                           "width": 1920, "height": 1080, "fps": 24})
        return {"ok": drc["passed"], **receipt, "drc": drc, "sha256": spike.sha256_file(output)}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def live(out, prefs, guest):
    if not spike.check_resolve_not_running():
        raise RuntimeError("Resolve.exe is already running")
    required(spike.check_firewall_rules() >= 8, "Expected the eight Resolve isolation firewall rules")
    create_live_dir(out)
    report = {"app": "resolve", "mode": "live", "started_at": utc_now(), "passed": False, "checks": {}}
    before = {name: spike.sha256_file(prefs / name) for name in SOURCE_PREFS}
    sources = {path: spike.sha256_file(path) for path in VIDEOS}
    copies = {}
    proc, app = None, None
    attached_ours = False
    try:
        env = prepare_profile(out, prefs, guest)
        for path in VIDEOS:
            copy = out / path.name
            shutil.copy2(path, copy)
            copies[copy] = spike.sha256_file(copy)
            if copies[copy] != sources[path]:
                raise RuntimeError("Input fixture copy failed SHA-256")
        if not spike.check_resolve_not_running():
            raise RuntimeError("Resolve started after the live preflight")
        proc = subprocess.Popen([str(phase4_exe()), "-nogui"], cwd=spike.RESOLVE_INSTALL, env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        report["pid"] = proc.pid
        app = spike.attach_resolve()
        database = app.GetProjectManager().GetCurrentDatabase() or {}
        if proc.poll() is not None or database.get("DbName") != LIBRARY:
            raise RuntimeError("Attached API does not belong to the isolated Resolve database")
        attached_ours = True
        version = app.GetVersionString()
        report["version"] = version
        report["database"] = spike.json_safe(database)
        required(re.match(r"21\.2(?:\.|$)", version), "Expected Resolve 21.2")
        project = IsolatedProject(app, out, list(copies))
        steps = [project.effects, project.timeline_actions, project.localization,
                 project.fusion, project.drx, project.frames, project.render, project.albums]
        for name, probe in zip(PROBES, steps, strict=True):
            start = time.perf_counter()
            try:
                result = probe()
            except Exception as error:
                result = {"ok": False, "error": f"{type(error).__name__}: {error}"}
            report["checks"][name] = {**spike.json_safe(result), "latency_ms": round((time.perf_counter() - start) * 1000, 3)}
        report["passed"] = all(result["ok"] for result in report["checks"].values())
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
    finally:
        if app and attached_ours:
            try:
                app.Quit()
            except Exception as error:
                report["quit_error"] = str(error)
                report["passed"] = False
        if proc:
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                report["quit_error"] = "Resolve did not exit after the API quit"
                report["passed"] = False
                try:
                    proc.terminate()
                    proc.wait(timeout=15)
                except (OSError, subprocess.TimeoutExpired) as error:
                    report["termination_error"] = str(error)
        after = {name: spike.sha256_file(prefs / name) for name in SOURCE_PREFS}
        source_after = {path: spike.sha256_file(path) for path in VIDEOS}
        copies_after = {path: spike.sha256_file(path) for path in copies}
        report["profile_guard"] = {"before": before, "after": after, "unchanged": before == after}
        report["sources"] = {str(path): {"before": value, "after": source_after[path]} for path, value in sources.items()}
        report["copies"] = {str(path): {"before": value, "after": copies_after[path]} for path, value in copies.items()}
        try:
            report["processes_zero"] = spike.check_resolve_not_running()
        except Exception as error:
            report["processes_zero"] = False
            report["shutdown_check_error"] = str(error)
        report["passed"] = report["passed"] and before == after and sources == source_after and copies == copies_after \
            and report["processes_zero"]
        report["finished_at"] = utc_now()
        with (out / "live-e2e-resolve.json").open("x", encoding="utf-8") as receipt:
            json.dump(report, receipt, indent=2, ensure_ascii=False, allow_nan=False)
            receipt.write("\n")
    return report["passed"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Inspect dependencies and print a plan without a host launch")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "runs/phase4-live-e2e-20261126/resolve")
    args = parser.parse_args()
    try:
        prefs, guest = profile_paths()
        files = [phase4_exe(), spike.RESOLVE_LIB, spike.RESOLVE_API / "Modules/DaVinciResolveScript.py",
                 *(prefs / name for name in (*SOURCE_PREFS, ".version")), guest, *VIDEOS, SPIKE,
                 ROOT / "scripts/mcp/resolve_pro_212.py", ROOT / "scripts/core/verify_engine.py"]
        missing = [str(path) for path in files if not path.is_file()]
        if missing:
            raise RuntimeError("Missing Resolve prerequisites: " + ", ".join(missing))
        ffmpeg, ffprobe = pinned_media_tools()
        out = Path(os.path.abspath(args.out_dir))
        if args.dry_run:
            print(json.dumps({"ok": True, "app": "resolve", "mode": "dry-run", "gui_started": False,
                              "out_dir": str(out), "dependencies": [str(path) for path in files],
                              "launch_args": [str(phase4_exe()), "-nogui"],
                              "profile_keys": ["BMD_RESOLVE_CONFIG_DIR", "BMD_RESOLVE_SUPPORT_DIR", "BMD_RESOLVE_LOGS_DIR"],
                              "protected_preferences": list(SOURCE_PREFS), "ffmpeg": ffmpeg, "ffprobe": ffprobe,
                              "jobs": list(PROBES)}, ensure_ascii=False))
            return 0
        os.environ["FFMPEG_BIN"], os.environ["FFPROBE_BIN"] = ffmpeg, ffprobe
        return 0 if live(out, prefs, guest) else 1
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
