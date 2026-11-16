"""Detect full-width flicker and banding in short, mostly static acceptance shots.

Compare each frame to both neighbors at 160px wide. This is a targeted
check for transient broad horizontal corruption, not a generic video grader.
"""
import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
FFMPEG = (Path(os.environ["FFMPEG_BIN"]) / "ffmpeg.exe" if os.environ.get("FFMPEG_BIN") else shutil.which("ffmpeg") or "ffmpeg")

def deltas(a,b,c,w,h):
    strengths=[]
    for y in range(h):
        i=y*w*3
        count=0
        for j in range(i,i+w*3,3):
            x,old,new=(m[j] for m in (b,a,c))
            if min(abs(x-old),abs(x-new))>=14 and abs(old-new)<14:
                count+=1
        strengths.append(count/w)
    return max(strengths), sum(x>.60 for x in strengths)

def inspect(file):
    w,h=160,96
    raw=subprocess.check_output([str(FFMPEG),"-nostdin","-v","error","-xerror","-i",str(file),
        "-an","-vf",f"scale={w}:{h}:flags=area","-pix_fmt","rgb24","-f","rawvideo","-"],timeout=80)
    view=memoryview(raw)
    n=w*h*3
    frames=[view[i:i+n] for i in range(0,len(raw),n)]
    anomalies=[]
    for i in range(1,len(frames)-1):
        peak,rows=deltas(*frames[i-1:i+2],w,h)
        if rows>=3 and peak>.72:
            anomalies.append({"frame":i,"at_s":round(i/24,3),"row_coverage":round(peak,2),"rows":rows})
    return {"file":str(file),"frames":len(frames),"anomalies":anomalies}

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("input",nargs="+",type=Path)
    p.add_argument("--report",type=Path)
    args=p.parse_args()
    report=[inspect(x.resolve()) for x in args.input]
    if args.report: args.report.write_text(json.dumps(report,indent=2),encoding="utf8")
    print(json.dumps([{"file":Path(r["file"]).name,"frames":r["frames"],"count":len(r["anomalies"]),
          "examples":r["anomalies"][:5]} for r in report],indent=2))
