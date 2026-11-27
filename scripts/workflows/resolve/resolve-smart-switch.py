"""Run native Resolve Studio SmartSwitch on synced camera files or an uncut multicam timeline."""
import argparse
import json
from pathlib import Path
import runpy
import sys
import time


ROOT = Path(__file__).resolve().parents[3]


def one_timeline(project, name):
    matches = [t for index in range(1, project.GetTimelineCount() + 1)
               if (t := project.GetTimelineByIndex(index)).GetName() == name]
    if len(matches) != 1:
        raise ValueError(f"Choose one existing timeline named {name!r}")
    return matches[0]


def cuts(timeline, track):
    return [{"name": item.GetName(), "start": item.GetStart(), "end": item.GetEnd()}
            for item in timeline.GetItemListInTrack("video", track) or []]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, help="Existing project in the local working library")
    parser.add_argument("--library", default="Creative Agent Production")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--timeline", help="Duplicate an uncut timeline with camera audio")
    inputs.add_argument("--camera", action="append", type=Path,
                        help="Source file with timecode and an isolated speaker track, repeated per angle")
    parser.add_argument("--output-timeline", required=True)
    parser.add_argument("--track", type=int, default=1)
    parser.add_argument("--camera-fps", type=float, default=24.0)
    parser.add_argument("--minimum-edit-seconds", type=float, default=1.0)
    wide = parser.add_mutually_exclusive_group()
    wide.add_argument("--wide-angle", help="Exact Resolve angle display name, for example 'Angle 3'")
    wide.add_argument("--auto-wide", action="store_true", help="Ask Resolve to detect the wide camera")
    parser.add_argument("--wide-frequency", choices=("low", "medium", "high"), default="medium")
    parser.add_argument("--drp", type=Path, required=True)
    args = parser.parse_args()
    if args.track <= 0 or not 0.5 <= args.minimum_edit_seconds <= 10:
        parser.error("Enter a video track number and an edit duration from 0.5 to 10 seconds")
    if args.camera and (len(set(p.resolve() for p in args.camera)) < 2 or args.track != 1
                        or not 0 < args.camera_fps <= 120 or any(not p.is_file() for p in args.camera)):
        parser.error("Supply at least two camera files, their frame rate and video track 1")
    if args.drp.suffix.lower() != ".drp" or args.drp.exists():
        parser.error("Choose a new .drp output path")

    setup = runpy.run_path(str(ROOT / "scripts/production-resolve.py"))
    require = setup["require"]
    setup["setup"]()
    import DaVinciResolveScript as dvr

    app = require(dvr.scriptapp("Resolve"), "attach to the local Resolve instance")
    manager = app.GetProjectManager()
    db = manager.GetCurrentDatabase() or {}
    require(db.get("DbType") == "Disk" and db.get("DbName") == args.library, "select the named disk library")
    active = manager.GetCurrentProject()
    if active and active.GetName() not in (args.project, "Untitled Project"):
        raise RuntimeError(f"Resolve is working on {active.GetName()!r}; use the intended project instance")
    project = require(manager.LoadProject(args.project), "open the working project")
    if any(project.GetTimelineByIndex(i).GetName() == args.output_timeline
           for i in range(1, project.GetTimelineCount() + 1)):
        raise ValueError("Output timeline already exists")
    if args.camera:
        pool = project.GetMediaPool()
        camera_items = require(pool.ImportMedia([str(p.resolve()) for p in args.camera]), "import the camera files")
        if len(camera_items) != len(args.camera):
            raise RuntimeError("Resolve did not import all cameras")
        multicam = require(pool.CreateMulticamClip(camera_items, {
            "name": args.output_timeline + " Cameras", "frameRate": args.camera_fps,
            "angleSyncMode": app.MULTICAM_ANGLE_SYNC_TIMECODE,
            "multicamAudioMode": app.MULTICAM_AUDIO_ALL, "createBinForSourceClips": False,
        }), "create timecode-synced multicam with camera audio")[0]
        timeline = require(pool.CreateTimelineFromClips(args.output_timeline, [multicam]), "create multicam timeline")
        source = None
        before = cuts(timeline, args.track)
    else:
        source = one_timeline(project, args.timeline)
        before = cuts(source, args.track)
        if len(before) != 1:
            raise ValueError("Use a single uncut multicam clip on the selected video track")
        require(project.SetCurrentTimeline(source), "select the source timeline")
        timeline = require(source.DuplicateTimeline(args.output_timeline), "duplicate source timeline")
    require(len(before) == 1, "the new timeline contains one uncut multicam clip")
    require(project.SetCurrentTimeline(timeline), "select the duplicate")
    require(app.OpenPage("edit"), "select the native Edit page")
    item = timeline.GetItemListInTrack("video", args.track)[0]
    action = item.PerformMulticamSmartSwitch
    require(callable(action), "SmartSwitch available in Resolve Studio")
    settings = {"minEditDuration": args.minimum_edit_seconds}
    if args.wide_angle or args.auto_wide:
        settings.update(isAutoDetectWideAngle=args.auto_wide, isUseWideAngleForIntroOutro=True,
                        isUseWideAngleForSilence=True,
                        wideAngleFrequency=getattr(app, f"SMART_SWITCH_WIDE_ANGLE_FREQ_{args.wide_frequency.upper()}"))
        if args.wide_angle:
            settings["wideAngleID"] = args.wide_angle
    else:
        settings["analysisMode"] = app.SMART_SWITCH_ANALYSIS_MODE_AUDIO_ONLY
    require(action(settings), "native SmartSwitch")
    deadline = time.monotonic() + 40
    after = cuts(timeline, args.track)
    while len(after) <= 1 and time.monotonic() < deadline:
        time.sleep(.4)
        after = cuts(timeline, args.track)
    if len(after) <= 1 or len({row["name"] for row in after}) <= 1:
        raise RuntimeError("No angle change was detected. Check camera speech separation and sync.")
    if args.wide_angle and not any(row["name"].endswith(f" - {args.wide_angle}") for row in after):
        raise RuntimeError("The requested wide angle does not appear in the edited timeline")
    if (after[0]["start"] != before[0]["start"] or after[-1]["end"] != before[0]["end"]
            or any(a["end"] != b["start"] for a, b in zip(after, after[1:]))):
        raise RuntimeError("Switching changed the clip's bounds")
    if source is not None and cuts(source, args.track) != before:
        raise RuntimeError("The original timeline changed")

    require(manager.SaveProject(), "save the working project")
    require(manager.CloseProject(project), "close the project")
    reopened = require(manager.LoadProject(args.project), "reopen the saved project")
    actual = cuts(one_timeline(reopened, args.output_timeline), args.track)
    if actual != after:
        raise RuntimeError(f"Saved cuts differ after reopening: {actual}")
    args.drp.parent.mkdir(parents=True, exist_ok=True)
    require(manager.ExportProject(args.project, str(args.drp.resolve())), "export the editable project")
    require(manager.CloseProject(reopened), "close the verified project")
    print(json.dumps({"host": app.GetVersionString(), "project": args.project,
                      "source_timeline": args.timeline, "timeline": args.output_timeline,
                      "track": args.track, "settings": settings, "cuts": actual, "reopened": True,
                      "drp": str(args.drp.resolve())}, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError) as error:
        sys.exit(str(error))
