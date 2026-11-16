"""Attach a local tracked matte as an editable Fusion graph, save, reopen, and render it."""
import argparse
import json
from pathlib import Path
import runpy
import subprocess
import time


ROOT = Path(__file__).resolve().parents[3]
RUNTIME = runpy.run_path(str(ROOT / "scripts/resolve-runtime.py"))
require = RUNTIME["require"]


def source_dimensions(path):
    probe = subprocess.check_output([RUNTIME["tool"]("ffprobe"), "-v", "error", "-select_streams", "v:0",
                                     "-show_entries", "stream=width,height", "-of", "json", str(path)])
    stream = json.loads(probe)["streams"][0]
    return int(stream["width"]), int(stream["height"])


def named_tool(comp, registry, name):
    node = require(comp.AddTool(registry), f"add {registry}")
    node.SetAttrs({"TOOLS_Name": name})
    return node


def connect(node, port, source):
    require(node.ConnectInput(port, source), f"connect {node.GetAttrs()['TOOLS_Name']}.{port}")


def graph(comp, sequence, width, height, frames):
    source = require(comp.FindTool("MediaIn1"), "source MediaIn")
    output = require(comp.FindTool("MediaOut1"), "MediaOut")
    loader = named_tool(comp, "Loader", "TrackedMatteSequence")
    loader.SetInput("Clip", str(sequence), -32768)
    loader.SetInput("GlobalIn", 0)
    loader.SetInput("GlobalOut", frames - 1)
    custom = named_tool(comp, "Custom", "ApplySubjectAlpha")
    connect(custom, "Image1", source)
    connect(custom, "Image2", loader)
    for channel, expr in {"RedExpression": "r1*a2", "GreenExpression": "g1*a2",
                          "BlueExpression": "b1*a2", "AlphaExpression": "a2"}.items():
        custom.SetInput(channel, expr)
        require(custom.GetInput(channel) == expr, f"native {channel} readback")
    background = named_tool(comp, "Background", "ReviewBackground")
    for port, value in {"UseFrameFormatSettings": 0, "Width": width, "Height": height,
                        "TopLeftRed": 0.14, "TopLeftGreen": 0.29,
                        "TopLeftBlue": 0.42, "TopLeftAlpha": 1}.items():
        background.SetInput(port, value)
    merge = named_tool(comp, "Merge", "ReviewSubjectComposite")
    connect(merge, "Background", background)
    connect(merge, "Foreground", custom)
    connect(output, "Input", merge)


def read_graph(item):
    comp = next((candidate for i in range(1, item.GetFusionCompCount() + 1)
                 if (candidate := item.GetFusionCompByIndex(i)) and candidate.FindTool("TrackedMatteSequence")), None)
    require(comp, "saved Fusion graph with tracked matte")
    result = {}
    for name in ("TrackedMatteSequence", "ApplySubjectAlpha", "ReviewBackground", "ReviewSubjectComposite", "MediaOut1"):
        node = require(comp.FindTool(name), f"saved Fusion node {name}")
        ports = {}
        for obj in node.GetInputList().values():
            connected = obj.GetConnectedOutput()
            if connected:
                ports[obj.GetAttrs()["INPS_ID"]] = connected.GetTool().GetAttrs()["TOOLS_Name"]
        result[name] = {"type": node.GetAttrs()["TOOLS_RegID"], "connections": ports}
        if name == "TrackedMatteSequence":
            result[name]["clip"] = node.GetInput("Clip", -32768)
            result[name]["global_out"] = node.GetInput("GlobalOut")
        if name == "ApplySubjectAlpha":
            result[name]["alpha_expression"] = node.GetInput("AlphaExpression")
    return result


def render(project, folder):
    codec = require((project.GetRenderCodecs("mp4") or {}).get("H.264 NVIDIA"), "H.264 NVIDIA encoder")
    require(project.SetCurrentRenderFormatAndCodec("mp4", codec), "render codec")
    require(project.SetCurrentRenderMode(1), "single clip render")
    require(project.SetRenderSettings({"SelectAllFrames": True, "TargetDir": str(folder),
                                       "CustomName": "subject-review", "ExportVideo": True,
                                       "ExportAudio": False, "Quality": 18000}), "output settings")
    job = require(project.AddRenderJob(), "new render job")
    require(project.StartRendering([job], False), "native Fusion render")
    until = time.monotonic() + 180
    while project.IsRenderingInProgress():
        if time.monotonic() >= until:
            raise TimeoutError(f"Native render {job} remains active")
        time.sleep(0.5)
    state = project.GetRenderJobStatus(job) or {}
    output = folder / "subject-review.mp4"
    require(state.get("JobStatus") in ("Complete", "Completed") and output.is_file()
            and output.stat().st_size > 0, f"native render output: {state}")
    return {"job_id": job, "file": str(output), "status": state.get("JobStatus")}


def apply(args, report):
    manifest = json.loads((args.sequence / "matte.json").read_text(encoding="utf8"))
    count = len(manifest["frames"])
    if count < 2 or any(not (args.sequence / f"matte-{i:06d}.png").is_file() for i in range(count)):
        raise ValueError("The tracker manifest must have a complete zero-based matte sequence")
    if manifest["start"] != 0.0:
        raise ValueError("Use a shot file trimmed to the first tracking frame")
    source_path = Path(manifest["input"]).resolve(strict=True)
    width, height = source_dimensions(source_path)
    RUNTIME["setup"]()
    import DaVinciResolveScript as api
    app = require(api.scriptapp("Resolve"), "Studio scripting connection")
    manager = require(app.GetProjectManager(), "project manager")
    require((manager.GetCurrentDatabase() or {}).get("DbName") == args.library, "requested test library")
    active = manager.GetCurrentProject()
    require(not active or active.GetName() == "Untitled Project", "close any other active project")
    require(args.project not in (manager.GetProjectListInCurrentFolder() or []), "a new project name")
    project = require(manager.CreateProject(args.project), "new native project")
    try:
        for key, value in {"timelineFrameRate": str(manifest["fps"]).removesuffix(".0"),
                           "timelineResolutionWidth": str(width), "timelineResolutionHeight": str(height)}.items():
            require(project.SetSetting(key, value), key)
        pool = project.GetMediaPool()
        media = require(pool.ImportMedia([str(source_path)]), "source file")[0]
        timeline = require(pool.CreateEmptyTimeline("Tracked subject isolation"), "new timeline")
        require(app.OpenPage("edit"), "Resolve edit page")
        require(project.SetCurrentTimeline(timeline), "current trial timeline")
        item = require(pool.AppendToTimeline([{"mediaPoolItem": media, "startFrame": 0, "endFrame": count,
                                               "mediaType": 1, "trackIndex": 1, "recordFrame": timeline.GetStartFrame()}]), "trim source")[0]
        require(int(item.GetDuration()) == count, "source trim frame count")
        comp = require(item.AddFusionComp(), "native Fusion composition")
        comp.Lock()
        try:
            graph(comp, (args.sequence / "matte-000000.png").resolve(), width, height, count)
        finally:
            comp.Unlock()
        read_graph(item)
        native_comp = args.out / "subject-isolation.comp"
        item.ExportFusionComp(str(native_comp), 1)
        require(native_comp.is_file(), "export the editable .comp")
        require(manager.SaveProject(), "save the native timeline")
        require(manager.CloseProject(project), "close the source timeline")
        project = require(manager.LoadProject(args.project), "reopen and attach the serialized graph")
        require(app.OpenPage("fusion"), "activate the target Fusion page")
        item = project.GetCurrentTimeline().GetItemListInTrack("video", 1)[0]
        require(item.ImportFusionComp(str(native_comp)), "attach the native composition from disk")
        before = read_graph(item)
        require(manager.SaveProject(), "save the imported native graph")
        require(manager.CloseProject(project), "close the updated project")
        project = require(manager.LoadProject(args.project), "reopen exact working project")
        require(app.OpenPage("fusion"), "activate Fusion after reopening")
        saved = project.GetCurrentTimeline().GetItemListInTrack("video", 1)[0]
        after = read_graph(saved)
        report["before"] = before
        report["reopened"] = after
        expected = {"ApplySubjectAlpha": {"Image1": "MediaIn1", "Image2": "TrackedMatteSequence"},
                    "ReviewSubjectComposite": {"Background": "ReviewBackground", "Foreground": "ApplySubjectAlpha"},
                    "MediaOut1": {"Input": "ReviewSubjectComposite"}}
        for name, ports in expected.items():
            require(all(after[name]["connections"].get(port) == source for port, source in ports.items()),
                    f"restored Fusion connections for {name}")
        require(before["ApplySubjectAlpha"]["alpha_expression"] == after["ApplySubjectAlpha"]["alpha_expression"] == "a2",
                "restored tracked matte alpha expression")
        require(manager.ExportProject(args.project, str(args.out / "subject-isolation.drp")), "export DRP")
        report.update({"frames": count, "graph_after_reopen": after, "render": render(project, args.out)})
    finally:
        if not project.IsRenderingInProgress():
            manager.CloseProject(project)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sequence", type=Path, help="Folder from track-subject-matte.py")
    parser.add_argument("out", type=Path, help="New output folder")
    parser.add_argument("--library", required=True)
    parser.add_argument("--project", required=True, help="Name of a new project in the named library")
    args = parser.parse_args()
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=False)
    report = {"passed": False}
    try:
        apply(args, report)
        report["passed"] = True
    except Exception as exc:
        report["error"] = str(exc)
        raise
    finally:
        (args.out / "fusion-receipt.json").write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
