"""Render the named timeline's current Fairlight mix to 24-bit PCM on this host."""
import argparse
import json
from pathlib import Path
import runpy
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[3]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--timeline", required=True)
    parser.add_argument("--library", default="Creative Agent Production")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    target = args.out.resolve()
    if target.suffix.lower() != ".wav" or target.exists():
        parser.error("Choose a new .wav path")

    helpers = runpy.run_path(str(ROOT / "scripts/production-resolve.py"))
    helpers["setup"]()
    import DaVinciResolveScript as dvr
    require = helpers["require"]
    app = require(dvr.scriptapp("Resolve"), "attach to the native host")
    manager = app.GetProjectManager()
    library = manager.GetCurrentDatabase() or {}
    require(library.get("DbType") == "Disk" and library.get("DbName") == args.library, "matching local library")
    active = manager.GetCurrentProject()
    if active and active.GetName() not in ("Untitled Project", args.project):
        raise RuntimeError(f"The active project is {active.GetName()!r}")
    project = require(manager.LoadProject(args.project), "open target project")
    names = [t for i in range(1, project.GetTimelineCount() + 1)
             if (t := project.GetTimelineByIndex(i)).GetName() == args.timeline]
    require(len(names) == 1, "one timeline with the requested name")
    timeline = names[0]
    require(not project.IsRenderingInProgress(), "render queue idle")
    require(project.SetCurrentTimeline(timeline), "select timeline")
    require(app.OpenPage("deliver"), "select the native Deliver page")
    target.parent.mkdir(parents=True, exist_ok=True)
    # On 21.2 switch ExportVideo off before configuring the audio-only format.
    require(project.SetRenderSettings({"SelectAllFrames": True, "TargetDir": str(target.parent),
            "CustomName": target.stem, "ExportVideo": False, "ExportAudio": True,
            "AudioFormat": "wav", "AudioCodec": "lpcm", "AudioBitDepth": 24, "AudioSampleRate": 48000}),
            "configure audio-only PCM")
    project.SetCurrentRenderFormatAndCodec("wav", "lpcm")
    require(project.SetCurrentRenderMode(1), "single output")
    job = require(project.AddRenderJob(), "queue the selected timeline")
    print(json.dumps({"native_job": job, "target": str(target), "state": "queued"}), file=sys.stderr, flush=True)
    require(project.StartRendering([job], False), "start the assigned PCM job")
    seconds = (timeline.GetEndFrame() - timeline.GetStartFrame()) / float(timeline.GetSetting("timelineFrameRate"))
    deadline = time.monotonic() + max(90, seconds * 3)
    while project.IsRenderingInProgress() and time.monotonic() < deadline:
        time.sleep(.35)
    status = project.GetRenderJobStatus(job)
    require(status.get("JobStatus") == "Complete" and target.is_file(), f"PCM render {job}: {status}")
    ffprobe, ffmpeg = (helpers["BIN"] / (name + ".exe") for name in ("ffprobe", "ffmpeg"))
    media = json.loads(subprocess.check_output([str(ffprobe), "-v", "error", "-show_streams", "-of", "json", str(target)]))
    streams = media["streams"]
    require(len(streams) == 1 and streams[0]["codec_name"] == "pcm_s24le" and streams[0]["sample_rate"] == "48000",
            "render matches the 24-bit / 48 kHz PCM contract")
    subprocess.run([str(ffmpeg), "-nostdin", "-v", "error", "-xerror", "-i", str(target), "-f", "null", "-"],
                   check=True, timeout=max(90, seconds * 3))
    print(json.dumps({"output": str(target), "job": job, "channels": streams[0]["channels"],
                      "sample_rate": 48000, "bits_per_sample": 24, "duration": streams[0]["duration"]}, indent=2))


if __name__ == "__main__":
    main()
