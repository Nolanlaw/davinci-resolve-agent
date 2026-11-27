"""Verify a native Resolve grade and inspect Fusion tool inputs in a disposable library."""
from __future__ import annotations

import argparse
import json
import runpy
import sys
import traceback
from pathlib import Path

helpers = runpy.run_path(str(Path(__file__).with_name("production-resolve.py")))
require, setup, render = (helpers[x] for x in ("require", "setup", "render"))
LIBRARY = helpers["LIBRARY"]


def exercise(run, source, drx, report):
    setup()
    import DaVinciResolveScript as script

    app = require(script.scriptapp("Resolve"), "connect to app")
    pm = require(app.GetProjectManager(), "project manager")
    db = pm.GetCurrentDatabase()
    require(db.get("DbName") == LIBRARY, f"expected isolated library, got {db}")
    name = "LocalImage-" + run.name
    require(name not in (pm.GetProjectListInCurrentFolder() or []), "unique test project")
    project = require(pm.CreateProject(name), "create local image test project")
    for key, value in {"timelineFrameRate": "24", "timelineResolutionWidth": "1280",
                       "timelineResolutionHeight": "720", "colorScienceMode": "davinciYRGB"}.items():
        require(project.SetSetting(key, value), key)
    pool = project.GetMediaPool()
    media = require(pool.ImportMedia([str(source)]), "load source clip")[0]
    timeline = require(pool.CreateTimelineFromClips("Local Image Tools", [media]), "create timeline")
    item = require(timeline.GetItemListInTrack("video", 1), "get editable timeline clip")[0]
    render(project, timeline, run, "before", report, codec_label="H.264 NVIDIA")
    require(app.OpenPage("color"), "Color page")
    graph = require(item.GetNodeGraph(), "Color node graph")
    require(graph.ApplyGradeFromDRX(str(drx), 0), "apply local grade")
    node_count = graph.GetNumNodes()
    require(node_count > 0, "grade node count")
    label = "Local window"
    require(graph.SetNodeLabel(1, label), "label local correction")
    report["color_before_close"] = {"labels": [graph.GetNodeLabel(n) for n in range(1, node_count+1)],
                                    "tools": [graph.GetToolsInNode(n) for n in range(1, node_count+1)]}
    require(pm.SaveProject(), "save local project")
    require(pm.CloseProject(project), "close local project")
    reopened = require(pm.LoadProject(name), "reopen local project")
    timeline = require(reopened.GetCurrentTimeline(), "reopen graded timeline")
    item = require(timeline.GetItemListInTrack("video", 1), "reopen graded clip")[0]
    graph = require(item.GetNodeGraph(), "reopen grade graph")
    require(graph.GetNodeLabel(1) == label, "reread grade node label")
    report["color_after_open"] = {"labels": [graph.GetNodeLabel(n) for n in range(1, graph.GetNumNodes()+1)],
                                   "tools": [graph.GetToolsInNode(n) for n in range(1, graph.GetNumNodes()+1)]}
    require(report["color_after_open"] == report["color_before_close"], "same persisted grading graph")
    require(pm.ExportProject(name, str(run / "local-image.drp")), "export editable DRP")
    render(reopened, timeline, run, "after", report, codec_label="H.264 NVIDIA")
    if not report.get("probe_fusion"):
        pm.CloseProject(reopened)
        return
    require(app.OpenPage("fusion"), "Fusion page")
    comp = require(item.AddFusionComp(), "create disposable Fusion comp")
    found = {}
    for tool_id in ("CornerPositioner", "PlanarTracker", "CustomTool", "Loader", "Merge", "Ellipse", "ColorCorrector"):
        tool = comp.AddTool(tool_id)
        if tool:
            found[tool_id] = {val.GetAttrs().get("INPS_ID"): val.GetAttrs().get("INPS_DataType")
                              for val in tool.GetInputList().values()}
    report["fusion_inputs"] = found
    require("CornerPositioner" in found, "native corner positioning tool")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("source", type=Path)
    parser.add_argument("drx", type=Path)
    parser.add_argument("--probe-fusion", action="store_true")
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    report = {"renders": {}, "passed": False, "probe_fusion": args.probe_fusion}
    rc = 0
    try:
        exercise(out, args.source.resolve(strict=True), args.drx.resolve(strict=True), report)
        report["passed"] = True
    except Exception as exc:
        report["error"] = str(exc)
        traceback.print_exc()
        rc = 1
    finally:
        (out / "local-image-result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return rc


if __name__ == "__main__":
    sys.exit(main())
