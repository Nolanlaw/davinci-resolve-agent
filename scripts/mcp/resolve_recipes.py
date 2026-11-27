"""Typed MCP entry points for the local Resolve workflows."""

from fractions import Fraction
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Annotated, Literal

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
WORKFLOWS = SCRIPTS / "workflows" / "resolve"


def path_arg(value):
    return str(Path(value).absolute())


def cli(script, args, *, extra_python_paths=(), read_receipt=None, lease=None):
    env = os.environ.copy()
    env.pop("PYTHONHOME", None)
    if extra_python_paths:
        prior = env.get("PYTHONPATH")
        env["PYTHONPATH"] = os.pathsep.join([*map(str, extra_python_paths), *([prior] if prior else [])])
    command = [sys._base_executable, "-B", "-X", "utf8", str(script), *map(str, args)]
    options = dict(cwd=ROOT, env=env, stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace")
    if lease is None:
        completed = subprocess.run(command, capture_output=True, **options)
    else:
        deadline = time.monotonic() + 600
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options) as process:
            try:
                while True:
                    lease.check_active()
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Subject matte workflow exceeded its leased execution budget")
                    try:
                        stdout, stderr = process.communicate(timeout=0.25)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                completed = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
    payload = None
    stdout = completed.stdout.strip()
    if stdout:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            payload = stdout
    if read_receipt and read_receipt.is_file():
        payload = json.loads(read_receipt.read_text(encoding="utf-8"))
    if completed.returncode:
        return {
            "ok": False, "exit_code": completed.returncode,
            "error": completed.stderr.strip() or f"{script.name} exited with code {completed.returncode}",
            "result": payload,
        }
    if isinstance(payload, dict):
        return {"ok": True, **payload}
    return {"ok": True, "result": payload}


def timecode_rate(timecode, fps, drop_frame):
    match = re.fullmatch(r"(\d+(?:\.\d+)?|\d+/\d+)(?:\s*(DF|NDF))?", str(fps).strip(), re.I)
    if not match:
        raise ValueError("Supply a positive frame rate such as 24, 25, or 29.97")
    rate = Fraction(match[1])
    nominal = round(rate)
    if not 1 <= nominal <= 100:
        raise ValueError("Unsupported nominal timecode frame rate")
    if drop_frame is None:
        drop_frame = (match[2] or "").upper() == "DF" or ";" in timecode
    if drop_frame and rate not in (Fraction("29.97"), Fraction(30000, 1001),
                                   Fraction("59.94"), Fraction(60000, 1001)):
        raise ValueError("Drop-frame timecode requires a 29.97 or 59.94 frame rate")
    return nominal, nominal // 15 if drop_frame else 0


def decode_timecode(timecode, nominal, dropped):
    match = re.fullmatch(r"([0-9]{2}):([0-9]{2}):([0-9]{2})[:;]([0-9]{2})", timecode)
    if not match:
        raise ValueError("Timecode must use HH:MM:SS:FF or HH:MM:SS;FF")
    hours, minutes, seconds, frames = map(int, match.groups())
    if hours >= 24 or minutes >= 60 or seconds >= 60 or frames >= nominal:
        raise ValueError("Timecode field is out of range")
    if dropped and minutes % 10 and seconds == 0 and frames < dropped:
        raise ValueError("Timecode names a skipped drop-frame label")
    total_minutes = hours * 60 + minutes
    return ((total_minutes * 60 + seconds) * nominal + frames
            - dropped * (total_minutes - total_minutes // 10))


def compute_offset_timecode(start_timecode, frame_offset, fps, drop_frame=None):
    """Add a signed frame count to a SMPTE label modulo 24 hours."""
    if type(frame_offset) is not int:
        raise ValueError("frame_offset must be an integer")
    nominal, dropped = timecode_rate(start_timecode, fps, drop_frame)
    frames = decode_timecode(start_timecode, nominal, dropped) + frame_offset
    frames %= nominal * 86400 - dropped * 1296
    if dropped:
        ten_minutes, remainder = divmod(frames, nominal * 600 - dropped * 9)
        extra_minutes = max(0, (remainder - dropped) // (nominal * 60 - dropped))
        frames += dropped * (ten_minutes * 9 + extra_minutes)
    seconds, frames = divmod(frames, nominal)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    separator = ";" if dropped else ":"
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{separator}{frames:02d}"


def export_frame_fixed(get_resolve, frame_offset=None, output_path=None,
                       image_format="jpg", max_dimension=2048):
    try:
        app = get_resolve()
    except Exception as error:
        return {"ok": False, "code": "resolve_unavailable", "error": str(error)}
    if not app:
        return {"ok": False, "code": "resolve_unavailable", "error": "No running Resolve connection"}
    try:
        manager = app.GetProjectManager()
        project = manager.GetCurrentProject() if manager else None
        timeline = project.GetCurrentTimeline() if project else None
        if not timeline:
            return {"ok": False, "code": "timeline_unavailable", "error": "Open a Resolve timeline"}
        start = timeline.GetStartTimecode()
        fps = timeline.GetSetting("timelineFrameRate")
        nominal, dropped = timecode_rate(start, fps, None)
        if frame_offset is None:
            current = timeline.GetCurrentTimecode()
            frame_offset = (decode_timecode(current, nominal, dropped)
                            - decode_timecode(start, nominal, dropped)) % (nominal * 86400 - dropped * 1296)
        label = compute_offset_timecode(start, frame_offset, fps)
        options = {"maxDimension": max_dimension}
        if output_path:
            path = path_arg(output_path)
            if os.path.lexists(path):
                raise ValueError("Choose a new output path")
            options.update(outputType="file", filePath=path)
        else:
            options.update(outputType="encodedString", encodedImageFormat=image_format)
        result = timeline.ExportFrame(frame_offset, options) or {}
        if not result.get("success"):
            return {"ok": False, "code": "export_frame_failed", "error": result.get("error") or "Resolve ExportFrame failed"}
        return {**result, "ok": True, "timecode": label, "frame_offset": frame_offset,
                **({"output_path": path} if output_path else {"image_format": image_format})}
    except Exception as error:
        return {"ok": False, "code": "export_frame_failed", "error": str(error)}


def register_local_recipes(mcp, get_resolve=lambda: None):
    """Register the offline and native recipes on the existing compound server."""
    if getattr(mcp, "_creative_recipes_registered", False):
        return
    from pydantic import Field

    PATH = Annotated[str, Field(strict=True, min_length=1)]
    FRAME = Annotated[int, Field(strict=True)]
    POSITIVE_INT = Annotated[int, Field(strict=True, gt=0)]
    NONNEGATIVE_INT = Annotated[int, Field(strict=True, ge=0)]
    FINITE = Annotated[float, Field(strict=True, allow_inf_nan=False)]
    DB = Annotated[float, Field(strict=True, ge=-100, le=15)]

    @mcp.tool()
    def resolve_rank_wide_camera(cameras: Annotated[list[PATH], Field(min_length=2)],
                                 model: PATH, samples: Annotated[int, Field(strict=True, ge=6, le=100)] = 12) -> dict:
        """Rank synchronized camera views with a local YuNet ONNX model."""
        return cli(WORKFLOWS / "rank-wide-camera.py",
                   [*(path_arg(camera) for camera in cameras), "--model", path_arg(model), "--samples", samples])

    @mcp.tool()
    def resolve_smart_switch(project: PATH, output_timeline: PATH, drp: PATH, timeline: PATH | None = None,
                             cameras: Annotated[list[PATH], Field(min_length=2)] | None = None,
                             library: PATH = "Creative Agent Production", track: POSITIVE_INT = 1,
                             camera_fps: Annotated[float, Field(strict=True, gt=0, le=120)] = 24.0,
                             minimum_edit_seconds: Annotated[float, Field(strict=True, ge=0.5, le=10)] = 1.0,
                             wide_angle: PATH | None = None, auto_wide: bool = False,
                             wide_frequency: Literal["low", "medium", "high"] = "medium") -> dict:
        """Create and export a smart-switched timeline in a running Resolve session."""
        if (timeline is None) == (cameras is None) or (wide_angle and auto_wide):
            raise ValueError("Supply either timeline or cameras, and at most one wide-angle selection")
        args = ["--project", project, "--output-timeline", output_timeline, "--library", library,
                "--drp", path_arg(drp), "--track", track, "--camera-fps", camera_fps,
                "--minimum-edit-seconds", minimum_edit_seconds, "--wide-frequency", wide_frequency]
        if timeline:
            args.append(f"--timeline={timeline}")
        else:
            for camera in cameras:
                args.extend(["--camera", path_arg(camera)])
        if wide_angle:
            args.append(f"--wide-angle={wide_angle}")
        if auto_wide:
            args.append("--auto-wide")
        return cli(WORKFLOWS / "resolve-smart-switch.py", args)

    @mcp.tool()
    def resolve_edit_clip_drp(source: PATH, output: PATH, timeline: PATH, start: FRAME,
                              track: POSITIVE_INT = 1, angle: POSITIVE_INT | None = None,
                              volume_keys: Annotated[list[tuple[FRAME, DB]], Field(min_length=1)] | None = None) -> dict:
        """Change a multicam angle or volume keyframes in a new DRP without starting Resolve."""
        if (angle is None) == (volume_keys is None):
            raise ValueError("Supply exactly one of angle or volume_keys")
        args = [path_arg(source), path_arg(output), f"--timeline={timeline}", "--track", track, "--start", start]
        args.extend(["--angle", angle] if angle is not None else ["--volume-keys", json.dumps(volume_keys)])
        return cli(WORKFLOWS / "edit-resolve-clip.py", args)

    @mcp.tool()
    def resolve_track_subject_matte(input: PATH, output: PATH, model: PATH, box: tuple[FINITE, FINITE, FINITE, FINITE],
                                    fps: Annotated[float, Field(strict=True, ge=1, le=240)], frames: POSITIVE_INT,
                                    from_seconds: Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)] = 0.0,
                                    device: Literal["cuda", "cpu"] = "cuda",
                                    operation_key: PATH | None = None, use_daemon: bool = False) -> dict:
        """Track a subject with an installed SAM 2 model and write a new matte sequence."""
        x1, y1, x2, y2 = box
        if not (0 <= x1 < x2 <= 1000 and 0 <= y1 < y2 <= 1000):
            raise ValueError("box must be an ordered rectangle within 0–1000")
        runtime = ROOT / "runtime" / "resolve"
        ffmpeg = ROOT / "runtime/ffmpeg/ffmpeg-9.0.2-essentials_build/bin/ffmpeg.exe"
        args = [path_arg(input), path_arg(output), "--model", path_arg(model), "--box", *box,
                "--fps", fps, "--frames", frames, "--from-seconds", from_seconds, "--device", device]
        if ffmpeg.is_file():
            args.extend(["--ffmpeg", str(ffmpeg)])
        def track(lease=None):
            return cli(WORKFLOWS / "track-subject-matte.py", args, lease=lease,
                       extra_python_paths=(runtime / "sam2" / "src", runtime / "sam2-deps"))

        if use_daemon:
            if not operation_key:
                raise ValueError("use_daemon requires operation_key")
            from resolve_pro_212 import run_matte_with_daemon

            return run_matte_with_daemon(operation_key, {
                "sources": [path_arg(input), path_arg(model)],
                "payload": {"operation": "track_subject_matte", "output": path_arg(output),
                            "box": list(box), "fps": fps, "frames": frames,
                            "from_seconds": from_seconds, "device": device},
            }, track)
        return track()

    @mcp.tool()
    def resolve_apply_subject_matte(sequence: PATH, out: PATH, library: PATH, project: PATH) -> dict:
        """Apply a tracked matte in a new Resolve Fusion project and return its native receipt."""
        receipt = Path(path_arg(out)) / "fusion-receipt.json"
        return cli(WORKFLOWS / "apply-subject-matte.py",
                   [path_arg(sequence), path_arg(out), f"--library={library}", f"--project={project}"],
                   read_receipt=receipt)

    @mcp.tool()
    def resolve_render_vst_stem(plugin: PATH, source: PATH | None = None, out: PATH | None = None,
                                preset: PATH | None = None, list_parameters: bool = False) -> dict:
        """List a local VST3 plugin's parameters or render a new 24-bit WAV stem."""
        args = [path_arg(plugin)]
        if list_parameters:
            if any((source, out, preset)):
                raise ValueError("Parameter listing takes only a plugin path")
            args.append("--list")
        else:
            if not source or not out:
                raise ValueError("Supply source and out for a rendered stem")
            args.extend(["--source", path_arg(source), "--out", path_arg(out)])
            if preset:
                args.extend(["--preset", path_arg(preset)])
        return cli(WORKFLOWS / "render-vst-stem.py", args)

    @mcp.tool()
    def resolve_verify_render(inputs: Annotated[list[PATH], Field(min_length=1)],
                              mode: Literal["check", "assemble"] = "check", report: PATH | None = None,
                              out: PATH | None = None, cuts: list[NONNEGATIVE_INT] | None = None,
                              color_mode: Literal["auto", "sdr", "hdr10-pq", "hdr-hlg"] = "auto",
                              allow_hdr: bool = False) -> dict:
        """Inspect rendered frames for anomalies or assemble three independent render attempts."""
        args = [path_arg(path) for path in inputs]
        if mode == "check":
            if out or cuts or allow_hdr or color_mode != "auto":
                raise ValueError("Assembly parameters require mode=assemble")
            if report:
                target = path_arg(report)
                if os.path.lexists(target):
                    raise ValueError("Choose a new frame report path")
                args.extend(["--report", target])
            return cli(SCRIPTS / "check-resolve-frames.py", args)
        if len(inputs) < 3 or not out or not cuts or report:
            raise ValueError("Assembly needs at least three renders, out, and a list of cuts")
        args.extend(["--out", path_arg(out), "--cuts", ",".join(map(str, cuts)), "--color-mode", color_mode])
        if allow_hdr:
            args.append("--allow-hdr")
        return cli(SCRIPTS / "assemble-verified-render.py", args)

    @mcp.tool()
    def resolve_export_frame_fixed(frame_offset: NONNEGATIVE_INT | None = None, output_path: PATH | None = None,
                                    image_format: Literal["jpg", "png"] = "jpg",
                                    max_dimension: NONNEGATIVE_INT = 2048) -> dict:
        """Export a timeline frame using a zero-based offset and return that frame's actual timecode."""
        return export_frame_fixed(get_resolve, frame_offset, output_path, image_format, max_dimension)

    from resolve_drx_tiered import resolve_drx_grade_tiered
    from resolve_pro_212 import register_pro_recipes

    register_pro_recipes(mcp, get_resolve)
    mcp.tool()(resolve_drx_grade_tiered)
    mcp._creative_recipes_registered = True
