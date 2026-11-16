"""Collect completed native render jobs for a verified, saved Resolve timeline."""
import json
import runpy
import sys
import time
import math
from pathlib import Path

if len(sys.argv) != 8 or sys.argv[1] in ("--help", "-h"):
    print("Usage: render-candidates.py LIBRARY OUT PROJECT TIMELINE STEM ATTEMPTS captions|no-captions")
    sys.exit(0 if "--help" in sys.argv or "-h" in sys.argv else 2)
library = sys.argv[1]
root, out = Path(__file__).resolve().parents[3], Path(sys.argv[2]).resolve()
out.mkdir(parents=True,exist_ok=True)
name,timeline_name,stem=sys.argv[3:6]
n=int(sys.argv[6])
is_captions=sys.argv[7]=="captions"
if not 1 <= n <= 12:
    raise ValueError("Choose 1 to 12 native render attempts")
ns=runpy.run_path(str(root/"scripts/resolve-runtime.py"))
ns["setup"]()
import DaVinciResolveScript as d
req=ns["require"]; app=req(d.scriptapp("Resolve"),"Resolve")
pm=app.GetProjectManager()
req((pm.GetCurrentDatabase() or {}).get("DbName")==library,"isolated library")
active=pm.GetCurrentProject()
req(not active or active.GetName() in ("Untitled Project", name), "target project or empty active project")
proj=req(pm.LoadProject(name),"load saved QA project")
tl=next(proj.GetTimelineByIndex(i) for i in range(1,proj.GetTimelineCount()+1)
        if proj.GetTimelineByIndex(i).GetName()==timeline_name)
req(proj.SetCurrentTimeline(tl),"select target timeline")
codec_label="H.264 NVIDIA"
codec=(proj.GetRenderCodecs("mp4") or {}).get(codec_label)
req(proj.SetCurrentRenderFormatAndCodec("mp4",codec),"H.264 NVIDIA")
req(proj.SetCurrentRenderMode(1),"single output")
width,height=int(tl.GetSetting("timelineResolutionWidth")),int(tl.GetSetting("timelineResolutionHeight"))
fps=float(tl.GetSetting("timelineFrameRate"))
seconds=(tl.GetEndFrame()-tl.GetStartFrame())/fps
jobs={}
report=out/"native-render-jobs.json"
def save():
    report.write_text(json.dumps(jobs,ensure_ascii=False,indent=2),encoding="utf8")
req(not report.exists(), "new native render receipt")
for attempt in range(1,n+1):
    output=f"{stem}-{attempt:02d}"
    file=out/f"{output}.mp4"
    req(not file.exists(),f"new output {file.name}")
    req(proj.SetRenderSettings({"ExportVideo":True,"ExportAudio":True,"ExportSubtitle":is_captions,
        "SubtitleFormat":"BurnIn","SelectAllFrames":True,"TargetDir":str(out),"CustomName":output,
        "FormatWidth":width,"FormatHeight":height,"Quality":14000}),"render settings")
    job=req(proj.AddRenderJob(),"queue exact job")
    jobs[output]={"id":job,"path":str(file)}
    save()
    req(proj.StartRendering([job],False),"start isolated job")
    end=time.monotonic()+max(100,math.ceil(seconds*4))
    while proj.IsRenderingInProgress() and time.monotonic()<end: time.sleep(.25)
    status=proj.GetRenderJobStatus(job)
    jobs[output]["status"]=status
    save()
    if proj.IsRenderingInProgress(): raise TimeoutError(f"Native job still in progress {job}")
    req(status.get("JobStatus")=="Complete" and file.is_file() and file.stat().st_size>0,
        f"native output {job}: {status}")
pm.SaveProject()
pm.CloseProject(proj)
print(json.dumps({"complete":sum(v["status"].get("JobStatus")=="Complete" for v in jobs.values()),"receipt":str(report)}))
