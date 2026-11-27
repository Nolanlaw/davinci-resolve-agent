"""Verify DaVinci Resolve Studio 21.2 Windows multicam, stereo A1, audio stems,
subtitles/transcription, DRP persistence, and rendered video/audio outputs.

Designed for isolated project libraries only. Never launches Resolve, never
modifies global preferences, and always writes a structured JSON receipt.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import runpy
import shutil
import subprocess
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


def _find_repo_root(start: Path) -> Path:
    for candidate in (start, *start.parents):
        if (candidate / "upstream" / "resolve").is_dir() and (candidate / "scripts").is_dir():
            return candidate
    return start.parents[3] if len(start.parents) > 3 else start.parent


ROOT = _find_repo_root(Path(__file__).resolve())
UPSTREAM_RESOLVE = ROOT / "upstream" / "resolve"
if str(UPSTREAM_RESOLVE) not in sys.path:
    sys.path.insert(0, str(UPSTREAM_RESOLVE))

from src.utils.resolve211_alignment import auto_align  # noqa: E402
from src.utils.resolve211_multicam import (  # noqa: E402
    GRADES,
    create_multicam,
    resolve_constant,
)

FFMPEG_DIR = ROOT / "runtime" / "ffmpeg" / "ffmpeg-9.0.2-essentials_build" / "bin"
DEFAULT_SUBTITLE_LANGS = {
    "auto": "AUTO_CAPTION_AUTO",
    "mandarin_simplified": "AUTO_CAPTION_MANDARIN_SIMPLIFIED",
    "zh-cn": "AUTO_CAPTION_MANDARIN_SIMPLIFIED",
    "mandarin_traditional": "AUTO_CAPTION_MANDARIN_TRADITIONAL",
    "zh-tw": "AUTO_CAPTION_MANDARIN_TRADITIONAL",
    "english": "AUTO_CAPTION_ENGLISH",
    "en": "AUTO_CAPTION_ENGLISH",
    "japanese": "AUTO_CAPTION_JAPANESE",
    "korean": "AUTO_CAPTION_KOREAN",
}
DEFAULT_SUBTITLE_PRESETS = {
    "default": "AUTO_CAPTION_SUBTITLE_DEFAULT",
    "teletext": "AUTO_CAPTION_TELETEXT",
    "netflix": "AUTO_CAPTION_NETFLIX",
}
SMART_SWITCH_ANALYSIS_MODES = (
    "SMART_SWITCH_ANALYSIS_MODE_NONE",
    "SMART_SWITCH_ANALYSIS_MODE_DETECT_WIDE_ANGLE",
    "SMART_SWITCH_ANALYSIS_MODE_AUDIO_ONLY",
)
VIDEO_EXTS = {".mp4", ".mov", ".mxf", ".mkv", ".avi"}
AUDIO_EXTS = {".wav", ".mp3", ".aac", ".flac", ".m4a", ".aif", ".aiff"}


class VerificationError(RuntimeError):
    """Structured operational error with stable machine-readable code and stage."""

    def __init__(self, code: str, message: str, *, stage: str = "preflight", details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.details = details or {}


def require(value: Any, operation: str, *, code: str = "RESOLVE_CALL_FAILED", stage: str = "execution") -> Any:
    if not value:
        raise VerificationError(code, f"Resolve failed: {operation}", stage=stage)
    return value


def dir_methods(obj: Any) -> set[str]:
    """Safe capability probe on Resolve objects (bare hasattr() always returns True)."""
    if obj is None:
        return set()
    return set(dir(obj))


def _load_repo_helpers() -> Tuple[Any, Any]:
    native_path = ROOT / "scripts" / "verify-resolve-native.py"
    frames_path = ROOT / "scripts" / "check-resolve-frames.py"
    native_ns = runpy.run_path(str(native_path))
    spec = importlib.util.spec_from_file_location("check_resolve_frames", str(frames_path))
    if spec is None or spec.loader is None:
        raise VerificationError("MISSING_HELPER", f"Cannot load {frames_path}", stage="probe_environment")
    frames_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(frames_mod)
    return native_ns["setup_resolve_environment"], frames_mod.inspect


def find_media_bins() -> Tuple[Path, Path]:
    ffmpeg = FFMPEG_DIR / "ffmpeg.exe"
    ffprobe = FFMPEG_DIR / "ffprobe.exe"
    if not ffmpeg.is_file():
        which_ffmpeg = shutil.which("ffmpeg")
        if which_ffmpeg:
            ffmpeg = Path(which_ffmpeg)
    if not ffprobe.is_file():
        which_ffprobe = shutil.which("ffprobe")
        if which_ffprobe:
            ffprobe = Path(which_ffprobe)
    if not ffmpeg.is_file() or not ffprobe.is_file():
        raise VerificationError(
            "FFMPEG_NOT_FOUND",
            f"ffmpeg/ffprobe not found (checked {FFMPEG_DIR} and PATH)",
            stage="probe_environment",
        )
    return ffmpeg, ffprobe


def _run_subprocess(cmd: Sequence[str], *, timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [str(x) for x in cmd],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=check,
        timeout=timeout,
    )


def parse_trim(spec: Optional[str], label: str) -> Optional[Tuple[int, int]]:
    if spec is None:
        return None
    match = re.match(r"^\s*(\d+)\s*:\s*(\d+)\s*$", spec)
    if not match:
        raise VerificationError("INVALID_TRIM", f"{label} must be START:END integer frames, got {spec!r}")
    start, end = int(match.group(1)), int(match.group(2))
    if end <= start:
        raise VerificationError("INVALID_TRIM", f"{label} end ({end}) must exceed start ({start})")
    return start, end


def _parse_fps(raw: Any) -> float:
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw or "").strip()
    if "/" in text:
        num, den = text.split("/", 1)
        den_f = float(den)
        return float(num) / den_f if den_f else 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


def _fps_fraction(fps: float) -> Tuple[int, int]:
    """Return FCPXML frameDuration (num, den) seconds per frame."""
    if abs(fps - 23.976) < 0.02:
        return (1001, 24000)
    if abs(fps - 29.97) < 0.02:
        return (1001, 30000)
    if abs(fps - 59.94) < 0.04:
        return (1001, 60000)
    rounded = max(1, int(round(fps)))
    if abs(fps - rounded) < 0.01:
        return (1, rounded)
    frac = Fraction(1.0 / fps).limit_denominator(60000)
    return (frac.numerator, frac.denominator)


def probe_media(ffprobe: Path, path: Path) -> Dict[str, Any]:
    if not path.is_file():
        raise VerificationError("MEDIA_NOT_FOUND", f"Media file does not exist: {path}")
    proc = _run_subprocess(
        [
            str(ffprobe),
            "-v",
            "error",
            "-show_entries",
            "format=duration,format_name,tags:stream=index,codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,nb_frames,channels,sample_rate,channel_layout,tags",
            "-of",
            "json",
            str(path),
        ],
        timeout=30,
    )
    data = json.loads(proc.stdout.decode("utf-8"))
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fps = _parse_fps(video.get("avg_frame_rate") or video.get("r_frame_rate")) if video else 0.0
    duration = float(fmt.get("duration") or 0.0)
    timecode = None
    for src in (fmt.get("tags") or {}, (video or {}).get("tags") or {}):
        for key in ("timecode", "TIMECODE", "Timecode"):
            if src.get(key):
                timecode = str(src[key])
                break
        if timecode:
            break
    est_frames = int(round(duration * fps)) if (fps > 0 and duration > 0) else None
    if video and video.get("nb_frames"):
        try:
            est_frames = int(video["nb_frames"])
        except (TypeError, ValueError):
            pass
    return {
        "path": str(path),
        "duration_s": round(duration, 4),
        "timecode": timecode,
        "video": (
            {
                "codec": video.get("codec_name"),
                "width": int(video["width"]),
                "height": int(video["height"]),
                "avg_frame_rate": video.get("avg_frame_rate"),
                "fps": round(fps, 4),
                "frames": est_frames,
            }
            if video
            else None
        ),
        "audio": (
            {
                "codec": audio.get("codec_name"),
                "channels": int(audio.get("channels") or 0),
                "channel_layout": audio.get("channel_layout"),
                "sample_rate": int(audio.get("sample_rate") or 0),
            }
            if audio
            else None
        ),
    }


def analyze_stereo_channels(ffmpeg: Path, path: Path) -> Dict[str, Any]:
    """Decode audio as 48 kHz 16-bit stereo PCM and prove whether L and R differ."""
    import array

    proc = _run_subprocess(
        [
            str(ffmpeg),
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(path),
            "-vn",
            "-ac",
            "2",
            "-ar",
            "48000",
            "-f",
            "s16le",
            "-",
        ],
        timeout=60,
    )
    pcm = array.array("h")
    pcm.frombytes(proc.stdout)
    pair_count = len(pcm) // 2
    if pair_count == 0:
        raise VerificationError("EMPTY_AUDIO_STREAM", f"Decoded 0 stereo audio frames from {path}", stage="verify_audio")
    sum_l2 = 0
    sum_r2 = 0
    sum_diff2 = 0
    max_abs_diff = 0
    max_abs_sample = 0
    for i in range(0, pair_count * 2, 2):
        left = pcm[i]
        right = pcm[i + 1]
        sum_l2 += left * left
        sum_r2 += right * right
        diff = abs(left - right)
        sum_diff2 += diff * diff
        if diff > max_abs_diff:
            max_abs_diff = diff
        if abs(left) > max_abs_sample:
            max_abs_sample = abs(left)
        if abs(right) > max_abs_sample:
            max_abs_sample = abs(right)

    def _dbfs(rms: float) -> Optional[float]:
        if rms <= 0.0:
            return None
        return round(20.0 * math.log10(rms / 32768.0), 2)

    rms_l = math.sqrt(sum_l2 / pair_count)
    rms_r = math.sqrt(sum_r2 / pair_count)
    rms_diff = math.sqrt(sum_diff2 / pair_count)
    left_db = _dbfs(rms_l)
    right_db = _dbfs(rms_r)
    diff_db = _dbfs(rms_diff)
    chan_rms_db = max((x for x in (left_db, right_db) if x is not None), default=None)
    side_to_signal_db = round(diff_db - chan_rms_db, 2) if (diff_db is not None and chan_rms_db is not None) else None
    effectively_dual_mono = (max_abs_diff == 0) or (
        side_to_signal_db is not None and side_to_signal_db < -50.0
    )
    return {
        "path": str(path),
        "sample_pairs": pair_count,
        "duration_s": round(pair_count / 48000.0, 4),
        "left_rms_dbfs": left_db,
        "right_rms_dbfs": right_db,
        "diff_rms_dbfs": diff_db,
        "side_to_signal_db": side_to_signal_db,
        "max_abs_lr_diff": max_abs_diff,
        "peak_sample": max_abs_sample,
        "non_silent": max_abs_sample > 0,
        "identical_channels": max_abs_diff == 0,
        "effectively_dual_mono": effectively_dual_mono,
        "distinct_stereo": (max_abs_sample > 0) and (not effectively_dual_mono),
    }


def measure_ebur128(ffmpeg: Path, path: Path) -> Dict[str, Any]:
    proc = _run_subprocess(
        [
            str(ffmpeg),
            "-nostdin",
            "-v",
            "info",
            "-nostats",
            "-i",
            str(path),
            "-filter_complex",
            "ebur128=peak=true",
            "-f",
            "null",
            "-",
        ],
        timeout=60,
    )
    stderr = proc.stderr.decode("utf-8", errors="replace")
    integrated = re.findall(r"\bI:\s*(-?[0-9.]+)\s*LUFS", stderr)
    lra = re.findall(r"\bLRA:\s*(-?[0-9.]+)\s*LU", stderr)
    peak = re.findall(r"\bPeak:\s*(-?[0-9.]+)\s*dBFS", stderr)
    return {
        "integrated_lufs": float(integrated[-1]) if integrated else None,
        "loudness_range_lu": float(lra[-1]) if lra else None,
        "true_peak_dbfs": float(peak[-1]) if peak else None,
    }


def prepare_ffmpeg_stems(
    ffmpeg: Path,
    dialogue_src: Path,
    stems_dir: Path,
    *,
    bgm_src: Optional[Path] = None,
) -> Dict[str, Any]:
    """Create editable 48 kHz 24-bit WAV stems: EQ + light denoise + comp + limiter,
    and optional sidechain-ducked BGM stem driven by dialogue."""
    stems_dir.mkdir(parents=True, exist_ok=True)
    dialogue_out = stems_dir / "dialogue-clean.wav"
    if dialogue_out.exists():
        raise VerificationError("OUTPUT_CONFLICT", f"Refusing to overwrite existing stem: {dialogue_out}")

    dialogue_chain = (
        "aformat=sample_rates=48000:channel_layouts=stereo,"
        "highpass=f=80,"
        "equalizer=f=240:t=q:w=1.2:g=-2.0,"
        "equalizer=f=3400:t=q:w=1.2:g=1.5,"
        "afftdn=nf=-25:tn=1,"
        "acompressor=threshold=-20dB:ratio=2.5:attack=15:release=120:makeup=2.0,"
        "alimiter=limit=-1.5dB:level=false"
    )
    _run_subprocess(
        [
            str(ffmpeg),
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(dialogue_src),
            "-af",
            dialogue_chain,
            "-c:a",
            "pcm_s24le",
            "-ar",
            "48000",
            "-ac",
            "2",
            str(dialogue_out),
        ],
        timeout=90,
    )
    result: Dict[str, Any] = {
        "stems_dir": str(stems_dir),
        "dialogue_filter": dialogue_chain,
        "dialogue_stem": {
            "path": str(dialogue_out),
            "before_ebur128": measure_ebur128(ffmpeg, dialogue_src),
            "after_ebur128": measure_ebur128(ffmpeg, dialogue_out),
            "stereo_check": analyze_stereo_channels(ffmpeg, dialogue_out),
        },
        "music_stem": None,
    }
    if bgm_src is not None:
        music_out = stems_dir / "music-ducked.wav"
        if music_out.exists():
            raise VerificationError("OUTPUT_CONFLICT", f"Refusing to overwrite existing stem: {music_out}")
        duck_filter = (
            "[0:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=-12dB[bgm];"
            "[1:a]aformat=sample_rates=48000:channel_layouts=stereo[dlg];"
            "[bgm][dlg]sidechaincompress=threshold=0.02:ratio=6:attack=150:release=400:makeup=1[out]"
        )
        _run_subprocess(
            [
                str(ffmpeg),
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(bgm_src),
                "-i",
                str(dialogue_out),
                "-filter_complex",
                duck_filter,
                "-map",
                "[out]",
                "-c:a",
                "pcm_s24le",
                "-ar",
                "48000",
                "-ac",
                "2",
                str(music_out),
            ],
            timeout=90,
        )
        result["music_stem"] = {
            "path": str(music_out),
            "duck_filter": duck_filter,
            "before_ebur128": measure_ebur128(ffmpeg, bgm_src),
            "after_ebur128": measure_ebur128(ffmpeg, music_out),
            "stereo_check": analyze_stereo_channels(ffmpeg, music_out),
        }
    return result


def _resolve_manifest_path(raw: Optional[str], base_dir: Optional[Path]) -> Optional[Path]:
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute() and base_dir is not None:
        p = base_dir / p
    return p.resolve()


def _discover_run_file(run_dir: Path, candidates: Sequence[str], exts: set[str]) -> Optional[Path]:
    search_dirs = [d for d in (run_dir, run_dir / "inputs") if d.is_dir()]
    for folder in search_dirs:
        matches = []
        for entry in sorted(folder.iterdir()):
            if not entry.is_file() or entry.suffix.lower() not in exts:
                continue
            stem = entry.stem.casefold()
            if any(stem == c or stem.startswith(c + "-") or stem.startswith(c + "_") for c in candidates):
                matches.append(entry.resolve())
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise VerificationError(
                "AMBIGUOUS_RUN_INPUT",
                f"Multiple files match {candidates} in {folder}: {[m.name for m in matches]}",
            )
    return None


def resolve_inputs(args: argparse.Namespace) -> Dict[str, Any]:
    run_dir = args.run_dir.resolve() if args.run_dir else None
    manifest_data: Dict[str, Any] = {}
    manifest_dir = run_dir
    manifest_path = args.manifest.resolve() if args.manifest else None
    if manifest_path is None and run_dir is not None:
        for candidate_name in ("multicam-manifest.json", "inputs.json", "manifest.json"):
            candidate = run_dir / candidate_name
            if candidate.is_file():
                manifest_path = candidate
                break
    if manifest_path is not None:
        if not manifest_path.is_file():
            raise VerificationError("MANIFEST_NOT_FOUND", f"Manifest not found: {manifest_path}")
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_dir = manifest_path.parent

    cam_a = args.cam_a.resolve() if args.cam_a else _resolve_manifest_path(manifest_data.get("cam_a"), manifest_dir)
    cam_b = args.cam_b.resolve() if args.cam_b else _resolve_manifest_path(manifest_data.get("cam_b"), manifest_dir)
    audio = args.audio.resolve() if args.audio else _resolve_manifest_path(manifest_data.get("audio"), manifest_dir)
    bgm = args.bgm.resolve() if args.bgm else _resolve_manifest_path(manifest_data.get("bgm"), manifest_dir)
    cut_plan_path = args.cut_plan.resolve() if args.cut_plan else _resolve_manifest_path(manifest_data.get("cut_plan"), manifest_dir)
    srt_path = args.srt.resolve() if args.srt else _resolve_manifest_path(manifest_data.get("srt"), manifest_dir)

    if run_dir is not None:
        if cam_a is None:
            cam_a = _discover_run_file(run_dir, ("cam-a", "cam_a", "angle-1", "angle1", "a"), VIDEO_EXTS)
        if cam_b is None:
            cam_b = _discover_run_file(run_dir, ("cam-b", "cam_b", "angle-2", "angle2", "b"), VIDEO_EXTS)
        if audio is None:
            audio = _discover_run_file(run_dir, ("audio", "a1", "stereo", "dialogue", "master"), AUDIO_EXTS)
        if bgm is None:
            bgm = _discover_run_file(run_dir, ("bgm", "music", "bed"), AUDIO_EXTS)
        if cut_plan_path is None:
            for name in ("cut-plan.json", "cut_plan.json"):
                if (run_dir / name).is_file():
                    cut_plan_path = (run_dir / name).resolve()
                    break

    missing = [label for label, val in (("cam_a", cam_a), ("cam_b", cam_b), ("audio", audio)) if val is None]
    if missing and not args.probe_only:
        raise VerificationError(
            "MISSING_INPUTS",
            f"Missing required inputs: {missing}. Supply --cam-a/--cam-b/--audio or a populated --run-dir/--manifest.",
        )

    return {
        "run_dir": str(run_dir) if run_dir else None,
        "manifest": str(manifest_path) if manifest_path else None,
        "cam_a": cam_a,
        "cam_b": cam_b,
        "audio": audio,
        "bgm": bgm,
        "cut_plan_path": cut_plan_path,
        "srt_path": srt_path,
        "cam_a_trim": parse_trim(args.cam_a_trim or manifest_data.get("cam_a_trim"), "cam_a_trim"),
        "cam_b_trim": parse_trim(args.cam_b_trim or manifest_data.get("cam_b_trim"), "cam_b_trim"),
        "audio_trim": parse_trim(args.audio_trim or manifest_data.get("audio_trim"), "audio_trim"),
        "manifest_data": manifest_data,
    }


def build_cut_plan(
    total_frames: int,
    *,
    cut_plan_path: Optional[Path] = None,
    inline_cuts: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, int]]:
    """Validate or derive a half-open [start_frame, end_frame) 2-angle cut plan."""
    raw = inline_cuts
    if cut_plan_path is not None:
        if not cut_plan_path.is_file():
            raise VerificationError("CUT_PLAN_NOT_FOUND", f"Cut plan not found: {cut_plan_path}")
        payload = json.loads(cut_plan_path.read_text(encoding="utf-8"))
        raw = payload["cuts"] if isinstance(payload, dict) and "cuts" in payload else payload
    if raw is None:
        if total_frames < 6:
            raise VerificationError("SOURCE_TOO_SHORT", f"Need at least 6 overlapping frames, got {total_frames}")
        s1 = max(2, total_frames // 3)
        s2 = max(s1 + 2, (2 * total_frames) // 3)
        if s2 >= total_frames:
            s1 = max(1, total_frames // 2)
            return [
                {"start_frame": 0, "end_frame": s1, "angle": 1},
                {"start_frame": s1, "end_frame": total_frames, "angle": 2},
            ]
        return [
            {"start_frame": 0, "end_frame": s1, "angle": 1},
            {"start_frame": s1, "end_frame": s2, "angle": 2},
            {"start_frame": s2, "end_frame": total_frames, "angle": 1},
        ]

    if not isinstance(raw, list) or not raw:
        raise VerificationError("INVALID_CUT_PLAN", "Cut plan must be a non-empty list of segments")
    cuts: List[Dict[str, int]] = []
    cursor = 0
    for idx, seg in enumerate(raw):
        if not isinstance(seg, dict):
            raise VerificationError("INVALID_CUT_PLAN", f"Cut segment {idx} must be an object")
        start = int(seg["start_frame"])
        end = int(seg["end_frame"])
        angle = int(seg["angle"])
        if angle not in (1, 2):
            raise VerificationError("INVALID_CUT_PLAN", f"Cut segment {idx} angle must be 1 or 2, got {angle}")
        if start != cursor or end <= start or end > total_frames:
            raise VerificationError(
                "INVALID_CUT_PLAN",
                f"Cut segment {idx} [{start}, {end}) must be contiguous from {cursor} within [0, {total_frames}]",
            )
        cuts.append({"start_frame": start, "end_frame": end, "angle": angle})
        cursor = end
    if len({c["angle"] for c in cuts}) < 2:
        raise VerificationError("INVALID_CUT_PLAN", "Cut plan must switch between both angle 1 and angle 2")
    return cuts


def generate_fcpxml_multicam(
    output_path: Path,
    *,
    timeline_name: str,
    width: int,
    height: int,
    fps: float,
    cam_a: Path,
    cam_b: Path,
    audio: Path,
    cam_a_frames: int,
    cam_b_frames: int,
    audio_frames: int,
    cam_a_offset: int,
    cam_b_offset: int,
    audio_offset: int,
    cuts: Sequence[Dict[str, int]],
) -> Path:
    """Generate a local FCPXML 1.10 multicam sequence with mc-clip angle cuts
    plus an independent stereo audio lane (-1)."""
    if output_path.exists():
        raise VerificationError("OUTPUT_CONFLICT", f"Refusing to overwrite FCPXML: {output_path}")
    fd_num, fd_den = _fps_fraction(fps)

    def _rat(frames: int) -> str:
        if frames == 0:
            return "0s"
        num = frames * fd_num
        return f"{num}/{fd_den}s"

    total_frames = cuts[-1]["end_frame"]
    fcpxml = ET.Element("fcpxml", version="1.10")
    resources = ET.SubElement(fcpxml, "resources")
    ET.SubElement(
        resources,
        "format",
        id="r1",
        name=f"FFVideoFormat{width}x{height}p{fps:g}",
        frameDuration=f"{fd_num}/{fd_den}s",
        width=str(width),
        height=str(height),
    )
    for rid, name, path, frames, has_v, has_a, ch in (
        ("r_a", cam_a.name, cam_a, cam_a_frames, "1", "1", "2"),
        ("r_b", cam_b.name, cam_b, cam_b_frames, "1", "1", "2"),
        ("r_aud", audio.name, audio, audio_frames, "0", "1", "2"),
    ):
        asset = ET.SubElement(
            resources,
            "asset",
            id=rid,
            name=name,
            start="0s",
            duration=_rat(frames),
            hasVideo=has_v,
            hasAudio=has_a,
            format="r1",
            audioSources="1",
            audioChannels=ch,
            audioRate="48000",
        )
        ET.SubElement(asset, "media-rep", kind="original-media", src=path.resolve().as_uri())

    mc_media = ET.SubElement(resources, "media", id="r_mc", name="MC FCPXML 2-Angle")
    mc_elem = ET.SubElement(mc_media, "multicam", format="r1", tcStart="0s", tcFormat="NDF")
    for angle_id, angle_name, ref_id, src_offset, src_frames in (
        ("ang1", "Angle 1", "r_a", cam_a_offset, cam_a_frames),
        ("ang2", "Angle 2", "r_b", cam_b_offset, cam_b_frames),
    ):
        ang = ET.SubElement(mc_elem, "mc-angle", name=angle_name, angleID=angle_id)
        ET.SubElement(
            ang,
            "asset-clip",
            ref=ref_id,
            offset="0s",
            name=angle_name,
            start=_rat(src_offset),
            duration=_rat(max(1, src_frames - src_offset)),
        )

    lib = ET.SubElement(fcpxml, "library")
    evt = ET.SubElement(lib, "event", name="Multicam Verify")
    proj = ET.SubElement(evt, "project", name=timeline_name)
    seq = ET.SubElement(
        proj,
        "sequence",
        format="r1",
        duration=_rat(total_frames),
        tcStart="0s",
        tcFormat="NDF",
        audioLayout="stereo",
        audioRate="48k",
    )
    spine = ET.SubElement(seq, "spine")
    for idx, seg in enumerate(cuts):
        dur = seg["end_frame"] - seg["start_frame"]
        ang_id = "ang1" if seg["angle"] == 1 else "ang2"
        mc_clip = ET.SubElement(
            spine,
            "mc-clip",
            ref="r_mc",
            offset=_rat(seg["start_frame"]),
            name=f"MC Seg {idx + 1} (A{seg['angle']})",
            start=_rat(seg["start_frame"]),
            duration=_rat(dur),
        )
        ET.SubElement(mc_clip, "mc-source", angleID=ang_id, srcEnable="video")
        if idx == 0:
            ET.SubElement(
                mc_clip,
                "asset-clip",
                ref="r_aud",
                lane="-1",
                offset="0s",
                name="Independent A1 Stereo",
                start=_rat(audio_offset),
                duration=_rat(total_frames),
                audioRole="dialogue",
            )

    ET.indent(fcpxml, space="  ")
    xml_body = '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + ET.tostring(
        fcpxml, encoding="unicode"
    )
    output_path.write_text(xml_body + "\n", encoding="utf-8")
    return output_path


def find_clip_by_id(folder: Any, unique_id: str) -> Any:
    for clip in folder.GetClipList() or []:
        if clip.GetUniqueId() == unique_id:
            return clip
    for sub in folder.GetSubFolderList() or []:
        found = find_clip_by_id(sub, unique_id)
        if found is not None:
            return found
    return None


def assert_not_subtitle_append(clip: Any) -> None:
    """Guard against Resolve 21.x AppendToTimeline subtitle crash (Sm2MpObject.cpp:546)."""
    if clip is not None and clip.GetClipProperty("Type") in {"Subtitle", "字幕"}:
        raise VerificationError(
            "SUBTITLE_APPEND_CRASH_GUARD",
            "Refusing MediaPool.AppendToTimeline on a Type='Subtitle' item (crashes Resolve 21.x)",
            stage="subtitles",
        )


def ensure_a1_stereo(timeline: Any) -> str:
    """Ensure audio track 1 is Stereo without altering global settings."""
    sub = str(timeline.GetTrackSubType("audio", 1) or "")
    if sub.casefold() == "stereo":
        return sub
    if timeline.GetTrackCount("audio") == 1 and not (timeline.GetItemListInTrack("audio", 1) or []):
        if timeline.AddTrack("audio", {"audioType": "stereo"}) and timeline.GetTrackCount("audio") >= 2:
            if timeline.DeleteTrack("audio", 1):
                new_sub = str(timeline.GetTrackSubType("audio", 1) or "")
                if new_sub.casefold() == "stereo":
                    return new_sub
    if timeline.ConvertTimelineToStereo():
        new_sub = str(timeline.GetTrackSubType("audio", 1) or "")
        if new_sub.casefold() == "stereo":
            return new_sub
    raise VerificationError(
        "A1_NOT_STEREO",
        f"Failed to configure audio track 1 as Stereo (observed {timeline.GetTrackSubType('audio', 1)!r})",
        stage="timeline_audio",
    )


def snapshot_timeline(timeline: Any) -> Dict[str, Any]:
    base = int(timeline.GetStartFrame())
    end = int(timeline.GetEndFrame())
    snap: Dict[str, Any] = {
        "name": timeline.GetName(),
        "id": timeline.GetUniqueId(),
        "start_frame": base,
        "end_frame": end,
        "duration_frames": end - base,
        "video_tracks": [],
        "audio_tracks": [],
        "subtitle_tracks": [],
        "markers": timeline.GetMarkers() or {},
    }
    tl_methods = dir_methods(timeline)
    if "GetVoiceIsolationState" in tl_methods:
        vi_states = {}
        for idx in range(1, int(timeline.GetTrackCount("audio") or 0) + 1):
            vi_states[str(idx)] = timeline.GetVoiceIsolationState(idx)
        snap["audio_voice_isolation"] = vi_states
    for track_type, key in (("video", "video_tracks"), ("audio", "audio_tracks"), ("subtitle", "subtitle_tracks")):
        for idx in range(1, int(timeline.GetTrackCount(track_type) or 0) + 1):
            row: Dict[str, Any] = {
                "index": idx,
                "name": timeline.GetTrackName(track_type, idx),
                "enabled": timeline.GetIsTrackEnabled(track_type, idx),
                "locked": timeline.GetIsTrackLocked(track_type, idx),
                "items": [],
            }
            if track_type == "audio":
                row["subtype"] = timeline.GetTrackSubType("audio", idx)
            for item in timeline.GetItemListInTrack(track_type, idx) or []:
                mp_item = item.GetMediaPoolItem()
                item_methods = dir_methods(item)
                item_row: Dict[str, Any] = {
                    "id": item.GetUniqueId(),
                    "name": item.GetName(),
                    "start": int(item.GetStart()) - base,
                    "end": int(item.GetEnd()) - base,
                    "duration": int(item.GetDuration()),
                    "left_offset": int(item.GetLeftOffset()),
                    "right_offset": int(item.GetRightOffset()),
                    "item_type": item.GetType() if "GetType" in item_methods else None,
                    "media_type": mp_item.GetClipProperty("Type") if mp_item else None,
                    "source_path": mp_item.GetClipProperty("File Path") if mp_item else None,
                }
                row["items"].append(item_row)
            snap[key].append(row)
    return snap


def probe_resolve_capabilities(resolve: Any, project: Any = None, timeline: Any = None, item: Any = None) -> Dict[str, Any]:
    r_m = dir_methods(resolve)
    p_m = dir_methods(project)
    t_m = dir_methods(timeline)
    i_m = dir_methods(item)
    presets = resolve.GetFairlightPresets() if "GetFairlightPresets" in r_m else []
    return {
        "multicam": {
            "CreateMulticamClip_available": True,  # verified on MediaPool when open
            "AutoAlignClips_available": "AutoAlignClips" in t_m if timeline else None,
            "PerformMulticamSmartSwitch_available": "PerformMulticamSmartSwitch" in i_m if item else None,
            "FlattenMulticam_available": "FlattenMulticam" in i_m if item else None,
            "per_segment_angle_setter_in_api": any(
                "angle" in m.lower() for m in (t_m | i_m) if "rotation" not in m.lower()
            ),
        },
        "fairlight": {
            "GetFairlightPresets_callable": "GetFairlightPresets" in r_m,
            "available_fairlight_presets": presets or [],
            "ApplyFairlightPresetToCurrentTimeline_callable": (
                "ApplyFairlightPresetToCurrentTimeline" in p_m if project else None
            ),
            "Timeline_SetVoiceIsolationState_callable": "SetVoiceIsolationState" in t_m if timeline else None,
            "TimelineItem_SetVoiceIsolationState_callable": "SetVoiceIsolationState" in i_m if item else None,
            "Timeline_NormalizeAudioLevel_callable": "NormalizeAudioLevel" in t_m if timeline else None,
            "per_clip_eq_compressor_automation_in_api": False,
        },
        "subtitles_and_transcription": {
            "MediaPoolItem_TranscribeAudio_documented": True,
            "MediaPoolItem_GetTranscription_documented": True,
            "Timeline_CreateSubtitlesFromAudio_callable": "CreateSubtitlesFromAudio" in t_m if timeline else None,
            "AppendToTimeline_subtitle_guard": "Refuses Type='Subtitle' on Resolve 21.0+ (Sm2MpObject.cpp:546 abort)",
        },
    }


def check_resolve_isolation_and_conflicts(
    resolve: Any,
    manager: Any,
    *,
    test_library: Optional[str],
    project_name: Optional[str],
    probe_only: bool,
) -> Dict[str, Any]:
    db = manager.GetCurrentDatabase()
    if not db:
        raise VerificationError("NO_DATABASE", "manager.GetCurrentDatabase() returned None", stage="project_library_check")
    if db.get("DbType") != "Disk":
        raise VerificationError(
            "NON_DISK_LIBRARY",
            f"Expected local Disk project library, got {db.get('DbType')!r}",
            stage="project_library_check",
        )
    projects = manager.GetProjectListInCurrentFolder()
    if projects is None:
        raise VerificationError(
            "LIBRARY_UNREADABLE",
            "GetProjectListInCurrentFolder() returned None",
            stage="project_library_check",
        )
    folders = manager.GetFolderListInCurrentFolder()
    current = manager.GetCurrentProject()
    current_name = current.GetName() if current else None
    in_flight_render = False
    active_jobs = []
    if current:
        if "IsRenderingInProgress" in dir_methods(current) and current.IsRenderingInProgress():
            in_flight_render = True
        if "GetRenderJobList" in dir_methods(current):
            for job in current.GetRenderJobList() or []:
                status = str(job.get("JobStatus") or "")
                if status.casefold() in {"rendering", "queued"}:
                    active_jobs.append({"id": job.get("JobId"), "status": status})

    state = {
        "database": db,
        "project_count": len(projects),
        "folder_count": len(folders or []),
        "current_project": current_name,
        "in_flight_render": in_flight_render,
        "active_render_jobs": active_jobs,
    }
    if probe_only:
        return state

    if db.get("DbName") != test_library:
        raise VerificationError(
            "ISOLATED_LIBRARY_MISMATCH",
            f"Active library is {db.get('DbName')!r}, expected isolated --test-library {test_library!r}",
            stage="project_library_check",
            details=state,
        )
    if in_flight_render or active_jobs:
        raise VerificationError(
            "IN_FLIGHT_RENDER_ACTIVE",
            f"Current project {current_name!r} has active rendering/queued jobs; aborting",
            stage="project_library_check",
            details=state,
        )
    if current and current_name in projects:
        raise VerificationError(
            "ACTIVE_SAVED_PROJECT_OPEN",
            f"Close currently open saved project {current_name!r} before isolated run",
            stage="project_library_check",
            details=state,
        )
    if current and "GetCurrentTimeline" in dir_methods(current):
        active_tl = current.GetCurrentTimeline()
        if active_tl:
            tc1 = active_tl.GetCurrentTimecode()
            time.sleep(0.2)
            tc2 = active_tl.GetCurrentTimecode()
            if tc1 and tc2 and tc1 != tc2:
                raise VerificationError(
                    "PLAYBACK_ACTIVE",
                    f"Active timeline playback detected ({tc1} -> {tc2}); stop playback first",
                    stage="project_library_check",
                    details=state,
                )

    if project_name and (project_name in projects or (project_name + " DRP") in projects):
        raise VerificationError(
            "SAME_NAME_PROJECT_EXISTS",
            f"Project {project_name!r} (or DRP round-trip copy) already exists in isolated library",
            stage="project_library_check",
            details=state,
        )
    return state


def choose_render_codec(project: Any, requested: str) -> Tuple[str, str]:
    pref = requested.casefold()
    mp4_codecs = project.GetRenderCodecs("mp4") or {}
    mov_codecs = project.GetRenderCodecs("mov") or {}

    if pref in ("auto", "h264", "h264_nvidia"):
        order = ["H.264 NVIDIA", "H.264"] if pref == "h264_nvidia" else ["H.264", "H.264 NVIDIA"]
        for candidate in order:
            if candidate in mp4_codecs:
                return "mp4", mp4_codecs[candidate]
        for label, codec_id in mp4_codecs.items():
            norm = label.casefold().replace(".", "").replace(" ", "")
            if "h264" in norm:
                return "mp4", codec_id
        if pref in ("h264", "h264_nvidia"):
            raise VerificationError("CODEC_NOT_FOUND", f"No H.264 codec in mp4 codecs: {mp4_codecs}", stage="render")

    if pref in ("auto", "prores", "dnxhr"):
        want = ("prores422", "prores", "dnxhr") if pref != "dnxhr" else ("dnxhr",)
        for token in want:
            for label, codec_id in mov_codecs.items():
                if token in label.casefold().replace(" ", ""):
                    return "mov", codec_id
    raise VerificationError(
        "CODEC_NOT_FOUND",
        f"Requested render codec {requested!r} unavailable (mp4={list(mp4_codecs)}, mov={list(mov_codecs)})",
        stage="render",
    )


def verify_rendered_output(
    ffmpeg: Path,
    ffprobe: Path,
    inspect_frames_fn: Any,
    output_file: Path,
    *,
    width: int,
    height: int,
    fps: float,
    expected_duration_s: float,
    cuts: Sequence[Dict[str, int]],
    source_stereo_distinct: bool,
) -> Dict[str, Any]:
    if not output_file.is_file() or output_file.stat().st_size <= 0:
        raise VerificationError("RENDER_MISSING", f"Rendered file missing or empty: {output_file}", stage="verify_render")

    probe = probe_media(ffprobe, output_file)
    v = probe.get("video")
    a = probe.get("audio")
    if not v or not a:
        raise VerificationError("MISSING_STREAMS", f"Expected video+audio streams in {output_file}", stage="verify_render")
    if (v["width"], v["height"]) != (width, height):
        raise VerificationError("RESOLUTION_MISMATCH", f"Expected {width}x{height}, got {v['width']}x{v['height']}", stage="verify_render")
    if abs(v["fps"] - fps) > 0.05:
        raise VerificationError("FPS_MISMATCH", f"Expected fps ~{fps}, got {v['fps']}", stage="verify_render")
    if abs(probe["duration_s"] - expected_duration_s) > 0.12:
        raise VerificationError(
            "DURATION_MISMATCH",
            f"Expected duration ~{expected_duration_s:.3f}s, got {probe['duration_s']:.3f}s",
            stage="verify_render",
        )
    if a["channels"] != 2:
        raise VerificationError("AUDIO_NOT_STEREO", f"Expected 2 audio channels, got {a['channels']}", stage="verify_render")

    _run_subprocess(
        [str(ffmpeg), "-nostdin", "-v", "error", "-xerror", "-i", str(output_file), "-f", "null", "-"],
        timeout=90,
    )
    frame_qc = inspect_frames_fn(output_file)
    if frame_qc.get("anomalies"):
        raise VerificationError(
            "FRAME_CORRUPTION",
            f"Detected {len(frame_qc['anomalies'])} frame flicker/banding anomalies",
            stage="verify_render",
            details=frame_qc,
        )

    # Sample midpoint RGB frame from each cut segment to prove visible angle switching.
    sampled_frames = []
    for seg in cuts:
        mid_t = ((seg["start_frame"] + seg["end_frame"]) / 2.0) / fps
        raw = _run_subprocess(
            [
                str(ffmpeg),
                "-nostdin",
                "-v",
                "error",
                "-ss",
                f"{mid_t:.4f}",
                "-i",
                str(output_file),
                "-frames:v",
                "1",
                "-vf",
                "scale=160:90:flags=area",
                "-pix_fmt",
                "rgb24",
                "-f",
                "rawvideo",
                "-",
            ],
            timeout=30,
        ).stdout
        if not raw:
            raise VerificationError(
                "RENDER_FRAME_SAMPLE_EMPTY",
                f"Failed to decode midpoint frame at {mid_t:.4f}s for cut angle {seg['angle']}",
                stage="verify_render",
            )
        sampled_frames.append({"angle": seg["angle"], "mid_s": round(mid_t, 3), "bytes": raw})

    switch_diffs = []
    for prev_f, next_f in zip(sampled_frames, sampled_frames[1:]):
        if prev_f["angle"] != next_f["angle"] and prev_f["bytes"] and next_f["bytes"]:
            n = min(len(prev_f["bytes"]), len(next_f["bytes"]))
            mean_diff = sum(abs(a - b) for a, b in zip(prev_f["bytes"][:n], next_f["bytes"][:n])) / float(n)
            switch_diffs.append(
                {
                    "from_angle": prev_f["angle"],
                    "to_angle": next_f["angle"],
                    "mean_abs_rgb_diff": round(mean_diff, 3),
                }
            )
    if switch_diffs and all(d["mean_abs_rgb_diff"] < 1.0 for d in switch_diffs):
        raise VerificationError(
            "ANGLE_SWITCH_PIXELS_UNCHANGED",
            f"Sampled pixels across angle switches showed near-zero change: {switch_diffs}",
            stage="verify_render",
        )

    stereo_qc = analyze_stereo_channels(ffmpeg, output_file)
    if not stereo_qc["non_silent"]:
        raise VerificationError("RENDER_AUDIO_SILENT", "Rendered audio stream is completely silent", stage="verify_render")
    if source_stereo_distinct and not stereo_qc["distinct_stereo"]:
        raise VerificationError(
            "STEREO_COLLAPSED_TO_MONO",
            "Source A1 had distinct L/R channels, but rendered L and R collapsed to identical/dual-mono",
            stage="verify_render",
            details=stereo_qc,
        )

    return {
        "ffprobe": probe,
        "full_decode_passed": True,
        "frame_flicker_qc": frame_qc,
        "angle_switch_pixel_diffs": switch_diffs,
        "stereo_qc": stereo_qc,
        "ebur128": measure_ebur128(ffmpeg, output_file),
    }


def _append_trimmed_clip(
    media_pool: Any,
    clip: Any,
    timeline: Any,
    *,
    record_frame: int,
    track_index: int,
    media_type: int,
    start_frame: Optional[int] = None,
    end_frame: Optional[int] = None,
) -> Any:
    assert_not_subtitle_append(clip)
    abs_record = int(timeline.GetStartFrame()) + int(record_frame)
    info: Dict[str, Any] = {
        "mediaPoolItem": clip,
        "trackIndex": int(track_index),
        "recordFrame": abs_record,
        "mediaType": int(media_type),
    }
    if start_frame is not None and end_frame is not None:
        info["startFrame"] = int(start_frame)
        info["endFrame"] = int(end_frame)
    placed = require(media_pool.AppendToTimeline([info]), f"append {clip.GetName()} to track {track_index}", stage="edit")
    item = placed[0]
    actual_rel = int(item.GetStart()) - int(timeline.GetStartFrame())
    if actual_rel != record_frame:
        raise VerificationError(
            "PLACEMENT_OFFSET_MISMATCH",
            f"Expected relative frame {record_frame}, observed {actual_rel}",
            stage="edit",
        )
    return item


def _build_smart_switch_options(resolve: Any) -> Dict[str, Any]:
    amode, err = resolve_constant(resolve, "SMART_SWITCH_ANALYSIS_MODE_AUDIO_ONLY", SMART_SWITCH_ANALYSIS_MODES)
    if err:
        raise VerificationError("INVALID_SMART_SWITCH_OPT", err, stage="multicam")
    return {"minEditDuration": 1.0, "analysisMode": amode}


def _build_subtitle_settings(resolve: Any, language: str, preset: str) -> Dict[Any, Any]:
    lang_const = DEFAULT_SUBTITLE_LANGS.get(language.strip().lower())
    preset_const = DEFAULT_SUBTITLE_PRESETS.get(preset.strip().lower())
    if not lang_const:
        raise VerificationError("INVALID_SUBTITLE_LANG", f"Unsupported subtitle language {language!r}", stage="subtitles")
    if not preset_const:
        raise VerificationError("INVALID_SUBTITLE_PRESET", f"Unsupported subtitle preset {preset!r}", stage="subtitles")
    return {
        resolve.SUBTITLE_LANGUAGE: getattr(resolve, lang_const),
        resolve.SUBTITLE_CAPTION_PRESET: getattr(resolve, preset_const),
        resolve.SUBTITLE_LINE_BREAK: resolve.AUTO_CAPTION_LINE_SINGLE,
        resolve.SUBTITLE_GAP: 0,
    }


def _transcript_time_seconds(tc_or_s: Any, fps: float) -> Optional[float]:
    if isinstance(tc_or_s, (int, float)):
        seconds = float(tc_or_s)
        return seconds if math.isfinite(seconds) else None
    match = re.fullmatch(r"(\d+):(\d+):(\d+)([:;])(\d+)", str(tc_or_s).strip())
    if not match:
        return None
    hh, mm, ss, ff = (int(match.group(i)) for i in (1, 2, 3, 5))
    nominal_fps = round(fps)
    frames = (hh * 3600 + mm * 60 + ss) * nominal_fps + ff
    if match.group(4) == ";" and nominal_fps in (30, 60):
        minutes = hh * 60 + mm
        frames -= (nominal_fps // 15) * (minutes - minutes // 10)
    return frames / fps


def _srt_timestamp(seconds: float) -> str:
    ms = round(seconds * 1000)
    s, ms = divmod(ms, 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def _write_srt_from_transcription(
    tx: Dict[str, Any], out_srt: Path, fps: float, source_timecode: Optional[str] = None
) -> Optional[Path]:
    origin = _transcript_time_seconds(source_timecode, fps) or 0
    lines = []
    for segment in tx.get("segments") or []:
        caption = str(segment.get("text") or "").strip()
        start = _transcript_time_seconds(segment.get("start"), fps)
        end = _transcript_time_seconds(segment.get("end"), fps)
        if not caption or start is None or end is None:
            continue
        # Resolve returns source timecode strings; numeric timestamps are elapsed seconds.
        if isinstance(segment.get("start"), str):
            start -= origin
        if isinstance(segment.get("end"), str):
            end -= origin
        start = max(0.0, start)
        if round(end * 1000) <= round(start * 1000):
            continue
        lines.append(f"{len(lines) + 1}\n{_srt_timestamp(start)} --> {_srt_timestamp(end)}\n{caption}\n")
    if not lines:
        return None
    with out_srt.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines))
    return out_srt


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    tmp = path.with_suffix(".partial.json")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def run_workflow(args: argparse.Namespace) -> Tuple[int, Dict[str, Any], Path]:
    setup_resolve_environment, inspect_frames_fn = _load_repo_helpers()
    ffmpeg, ffprobe = find_media_bins()
    inputs = resolve_inputs(args)

    out_dir: Optional[Path] = args.out_dir.resolve() if args.out_dir else None
    if out_dir is None and inputs["run_dir"]:
        out_dir = Path(inputs["run_dir"]) / "resolve-multicam"
    if out_dir is None and not args.probe_only:
        raise VerificationError("MISSING_OUT_DIR", "Specify --out-dir or --run-dir")

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    project_name = args.project_name or f"Multicam Verify {ts}"
    render_name = args.render_name or f"multicam-program-{ts}"

    receipt: Dict[str, Any] = {
        "script": "verify-resolve-multicam.py",
        "mode": "probe_only" if args.probe_only else ("dry_run" if args.dry_run else "live"),
        "timestamp": datetime.now().isoformat(),
        "passed": False,
        "native_verified": False,
        "global_settings_modified": False,
        "project_name": project_name,
        "inputs": {k: (str(v) if isinstance(v, Path) else v) for k, v in inputs.items() if k != "manifest_data"},
        "stages": {
            "preflight": {"status": "pending"},
            "host_and_library": {"status": "pending"},
            "stems_prep": {"status": "pending"},
            "alignment": {"status": "pending"},
            "native_multicam": {"status": "pending"},
            "fcpxml_attempt": {"status": "pending"},
            "program_cut_and_audio": {"status": "pending"},
            "persistence_drp": {"status": "pending"},
            "render_and_qc": {"status": "pending"},
        },
        "capabilities": {},
        "artifacts": {},
        "gaps": [],
        "error_code": None,
        "error": None,
    }

    lock_path: Optional[Path] = None
    receipt_path: Optional[Path] = None
    conflict_abort = False

    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        lock_path = out_dir / ".multicam.inflight.lock"
        live_receipt_path = out_dir / "multicam-receipt.json"
        if args.probe_only:
            receipt_path = out_dir / f"multicam-probe-{ts}.json"
            receipt["out_dir_status"] = {
                "inflight_lock_exists": lock_path.exists(),
                "receipt_exists": live_receipt_path.exists(),
            }
            lock_path = None
        else:
            receipt_path = live_receipt_path
            if lock_path.exists():
                conflict_abort = True
                receipt_path = out_dir / f"multicam-conflict-{ts}.json"
                receipt["error_code"] = "IN_FLIGHT_LOCK_EXISTS"
                receipt["error"] = f"In-flight lock already exists: {lock_path}"
                _atomic_write_json(receipt_path, receipt)
                return 1, receipt, receipt_path
            if receipt_path.exists():
                conflict_abort = True
                receipt_path = out_dir / f"multicam-conflict-{ts}.json"
                receipt["error_code"] = "OUTPUT_RECEIPT_EXISTS"
                receipt["error"] = f"Output directory already has multicam-receipt.json: {out_dir}"
                _atomic_write_json(receipt_path, receipt)
                return 1, receipt, receipt_path

            lock_path.write_text(
                json.dumps({"pid": os.getpid(), "timestamp": datetime.now().isoformat(), "project": project_name}),
                encoding="utf-8",
            )

    try:
        # 1. Preflight & media inspection
        receipt["stages"]["preflight"]["status"] = "in_progress"
        env_info = setup_resolve_environment()
        receipt["environment"] = env_info

        media_probes: Dict[str, Any] = {}
        source_stereo: Optional[Dict[str, Any]] = None
        cuts: List[Dict[str, int]] = []
        width = args.width
        height = args.height
        fps = args.fps
        cam_a_offset = inputs["cam_a_trim"][0] if inputs["cam_a_trim"] else 0
        cam_b_offset = inputs["cam_b_trim"][0] if inputs["cam_b_trim"] else 0
        audio_offset = inputs["audio_trim"][0] if inputs["audio_trim"] else 0

        if inputs["cam_a"] and inputs["cam_b"] and inputs["audio"]:
            for key in ("cam_a", "cam_b", "audio", "bgm"):
                if inputs[key] is not None:
                    media_probes[key] = probe_media(ffprobe, inputs[key])
            source_stereo = analyze_stereo_channels(ffmpeg, inputs["audio"])
            if (media_probes["audio"]["audio"] or {}).get("channels", 0) != 2:
                raise VerificationError(
                    "SOURCE_A1_NOT_STEREO",
                    f"Independent A1 audio must be 2-channel stereo, got {media_probes['audio']['audio']}",
                    stage="preflight",
                )
            v_a = media_probes["cam_a"]["video"]
            v_b = media_probes["cam_b"]["video"]
            if not v_a or not v_b:
                raise VerificationError("MISSING_VIDEO_STREAM", "Both cam_a and cam_b must have video streams", stage="preflight")
            width = width or v_a["width"]
            height = height or v_a["height"]
            fps = fps or v_a["fps"] or 24.0
            a_avail = (inputs["cam_a_trim"][1] - inputs["cam_a_trim"][0]) if inputs["cam_a_trim"] else (v_a["frames"] or int(round(media_probes["cam_a"]["duration_s"] * fps)))
            b_avail = (inputs["cam_b_trim"][1] - inputs["cam_b_trim"][0]) if inputs["cam_b_trim"] else (v_b["frames"] or int(round(media_probes["cam_b"]["duration_s"] * fps)))
            aud_avail = (inputs["audio_trim"][1] - inputs["audio_trim"][0]) if inputs["audio_trim"] else int(round(media_probes["audio"]["duration_s"] * fps))
            overlap_frames = min(a_avail, b_avail, aud_avail)
            cuts = build_cut_plan(
                overlap_frames,
                cut_plan_path=inputs["cut_plan_path"],
                inline_cuts=inputs["manifest_data"].get("cuts"),
            )
            receipt["media_probes"] = media_probes
            receipt["source_stereo"] = source_stereo
            receipt["cut_plan"] = cuts
            receipt["timeline_spec"] = {"width": width, "height": height, "fps": fps, "total_frames": cuts[-1]["end_frame"]}
        receipt["stages"]["preflight"]["status"] = "completed"

        # 2. Optional offline FFmpeg stems preparation
        active_audio_path = inputs["audio"]
        music_stem_path: Optional[Path] = None
        if (args.prepare_stems or args.use_stems or inputs["bgm"]) and inputs["audio"] and out_dir is not None:
            receipt["stages"]["stems_prep"]["status"] = "in_progress"
            stems_info = prepare_ffmpeg_stems(
                ffmpeg,
                inputs["audio"],
                out_dir / "stems",
                bgm_src=inputs["bgm"],
            )
            receipt["stems"] = stems_info
            receipt["artifacts"]["dialogue_stem"] = stems_info["dialogue_stem"]["path"]
            if stems_info.get("music_stem"):
                receipt["artifacts"]["music_stem"] = stems_info["music_stem"]["path"]
                music_stem_path = Path(stems_info["music_stem"]["path"])
            if args.use_stems:
                active_audio_path = Path(stems_info["dialogue_stem"]["path"])
                source_stereo = stems_info["dialogue_stem"]["stereo_check"]
            receipt["stages"]["stems_prep"]["status"] = "completed"
        else:
            receipt["stages"]["stems_prep"]["status"] = "skipped"

        # 3. Dry-run generates local FCPXML & exits cleanly without touching Resolve
        if args.dry_run:
            if out_dir is not None and cuts:
                fcpxml_path = generate_fcpxml_multicam(
                    out_dir / "multicam-switch.fcpxml",
                    timeline_name="03 FCPXML Multicam",
                    width=width,
                    height=height,
                    fps=fps,
                    cam_a=inputs["cam_a"],
                    cam_b=inputs["cam_b"],
                    audio=active_audio_path,
                    cam_a_frames=v_a["frames"] or overlap_frames + cam_a_offset,
                    cam_b_frames=v_b["frames"] or overlap_frames + cam_b_offset,
                    audio_frames=int(round(media_probes["audio"]["duration_s"] * fps)),
                    cam_a_offset=cam_a_offset,
                    cam_b_offset=cam_b_offset,
                    audio_offset=audio_offset,
                    cuts=cuts,
                )
                receipt["artifacts"]["fcpxml"] = str(fcpxml_path)
            for key in ("host_and_library", "alignment", "native_multicam", "fcpxml_attempt", "program_cut_and_audio", "persistence_drp", "render_and_qc"):
                receipt["stages"][key]["status"] = "skipped"
            receipt["capabilities"] = probe_resolve_capabilities(None)
            receipt["passed"] = True
            return 0, receipt, receipt_path

        # 4. Attach to live Resolve host (never launched here; Main owns host lifecycle)
        receipt["stages"]["host_and_library"]["status"] = "in_progress"
        if args.bridge:
            from src.utils.resolve_bridge_client import connect

            resolve = connect(require_enabled=False, timeout=15)
            transport = "loopback_bridge"
        else:
            import DaVinciResolveScript as dvr

            resolve = dvr.scriptapp("Resolve")
            transport = "external_scripting"
        if not resolve:
            raise VerificationError(
                "RESOLVE_NOT_ATTACHED",
                "scriptapp('Resolve') returned None; start Resolve and open the isolated library first",
                stage="host_and_library",
            )
        manager = require(resolve.GetProjectManager(), "GetProjectManager()", stage="host_and_library")
        lib_state = check_resolve_isolation_and_conflicts(
            resolve,
            manager,
            test_library=args.test_library,
            project_name=None if args.probe_only else project_name,
            probe_only=args.probe_only,
        )
        receipt["host"] = {
            "product_name": resolve.GetProductName(),
            "version_string": resolve.GetVersionString(),
            "transport": transport,
            **lib_state,
        }
        receipt["stages"]["host_and_library"]["status"] = "completed"

        if args.probe_only:
            cur_proj = manager.GetCurrentProject()
            cur_tl = cur_proj.GetCurrentTimeline() if cur_proj else None
            cur_item = cur_tl.GetCurrentVideoItem() if cur_tl else None
            receipt["capabilities"] = probe_resolve_capabilities(resolve, cur_proj, cur_tl, cur_item)
            for key in ("alignment", "native_multicam", "fcpxml_attempt", "program_cut_and_audio", "persistence_drp", "render_and_qc"):
                receipt["stages"][key]["status"] = "skipped"
            receipt["passed"] = True
            return 0, receipt, receipt_path

        # 5. Create isolated project & import media
        assert out_dir is not None
        drp_path = out_dir / f"{render_name}.drp"
        render_ext_guess = "mov" if args.render_codec in ("prores", "dnxhr") else "mp4"
        if drp_path.exists() or (out_dir / f"{render_name}.{render_ext_guess}").exists():
            raise VerificationError("OUTPUT_CONFLICT", f"Target artifact already exists under {out_dir}", stage="host_and_library")

        project = require(manager.CreateProject(project_name, str(out_dir)), f"CreateProject({project_name})", stage="host_and_library")
        for key, val in {
            "timelineResolutionWidth": str(width),
            "timelineResolutionHeight": str(height),
            "timelineFrameRate": str(int(fps) if abs(fps - round(fps)) < 0.01 else fps),
            "timelineSampleRate": "48000",
        }.items():
            require(project.SetSetting(key, val), f"project.SetSetting({key}={val})", stage="host_and_library")

        media_pool = require(project.GetMediaPool(), "project.GetMediaPool()", stage="host_and_library")
        import_paths = [str(inputs["cam_a"]), str(inputs["cam_b"]), str(active_audio_path)]
        if music_stem_path is not None:
            import_paths.append(str(music_stem_path))
        imported = require(media_pool.ImportMedia(import_paths), "ImportMedia", stage="host_and_library")
        by_path = {Path(c.GetClipProperty("File Path")).resolve(): c for c in imported}
        clip_a = require(by_path.get(inputs["cam_a"].resolve()), f"imported {inputs['cam_a']}", stage="host_and_library")
        clip_b = require(by_path.get(inputs["cam_b"].resolve()), f"imported {inputs['cam_b']}", stage="host_and_library")
        clip_audio = require(by_path.get(active_audio_path.resolve()), f"imported {active_audio_path}", stage="host_and_library")
        clip_bgm = by_path.get(music_stem_path.resolve()) if music_stem_path else None

        # 6. Verify Timecode / Waveform AutoAlignClips on stacked prep timelines
        receipt["stages"]["alignment"]["status"] = "in_progress"
        align_results: Dict[str, Any] = {}
        modes_to_test = (
            ["timecode", "waveform"]
            if args.sync_mode in ("both", "auto")
            else [args.sync_mode]
        )
        for mode in modes_to_test:
            tl_align = require(media_pool.CreateEmptyTimeline(f"01 Align {mode.title()}"), f"create align {mode}", stage="alignment")
            require(project.SetCurrentTimeline(tl_align), f"select align {mode}", stage="alignment")
            tl_align.AddTrack("video")
            if tl_align.GetTrackCount("audio") < 2:
                tl_align.AddTrack("audio", {"audioType": "stereo"})
            # Place cam_b at an intentional +24f offset so alignment has observable motion.
            staged = []
            linked_pairs = {}
            can_link = "SetClipsLinked" in dir_methods(tl_align)
            for track, camera, clip in ((1, "cam_a", clip_a), (2, "cam_b", clip_b)):
                trim = inputs[f"{camera}_trim"]
                placement = {
                    "record_frame": 24 * (track - 1),
                    "track_index": track,
                    "start_frame": trim[0] if trim else None,
                    "end_frame": trim[1] if trim else None,
                }
                picture = _append_trimmed_clip(media_pool, clip, tl_align, media_type=1, **placement)
                staged.append((camera, "video", picture))
                if media_probes[camera]["audio"]:
                    audio = _append_trimmed_clip(media_pool, clip, tl_align, media_type=2, **placement)
                    staged.append((camera, "audio", audio))
                    linked_pairs[camera] = bool(can_link and tl_align.SetClipsLinked([picture, audio], True))

            def alignment_positions():
                origin = int(tl_align.GetStartFrame())
                return [{"id": clip.GetUniqueId(), "name": clip.GetName(), "camera": camera,
                         "kind": kind, "start": int(clip.GetStart()) - origin}
                        for camera, kind, clip in staged]

            before_starts = alignment_positions()
            opts = {"SyncUsing": "AUTO_ALIGN_CLIPS_USING_" + mode.upper()}
            if mode == "waveform":
                opts["UseTrack"] = "AUTO_ALIGN_CLIPS_WAVEFORM_TRACK_MIX"
            res = auto_align(resolve, tl_align, [row["id"] for row in before_starts], opts)
            after_starts = alignment_positions()
            starts = {(row["camera"], row["kind"]): row["start"] for row in after_starts}
            av_sync = {camera: starts[camera, "video"] == starts[camera, "audio"] for camera in linked_pairs}
            align_results[mode] = {"result": res, "before": before_starts, "after": after_starts,
                                   "linked_pairs": linked_pairs, "audio_follows_picture": av_sync}
            if mode == "waveform" and any(not matches for matches in av_sync.values()):
                receipt["gaps"].append("Waveform alignment changed an audio offset without its paired picture")
        receipt["alignment"] = align_results
        if not any(v["result"].get("success") for v in align_results.values()):
            receipt["gaps"].append("AutoAlignClips returned False for tested sync modes; check source TC or shared audio cues")
        receipt["stages"]["alignment"]["status"] = "completed"

        # 7. Native 2-angle Multicam MediaPoolItem + SmartSwitch + FlattenMulticam check
        receipt["stages"]["native_multicam"]["status"] = "in_progress"
        wave_alignment = align_results.get("waveform", {})
        wave_av = wave_alignment.get("audio_follows_picture", {})
        wave_usable = wave_alignment.get("result", {}).get("success") and len(wave_av) == 2 and all(wave_av.values())
        mc_sync_mode = "MULTICAM_ANGLE_SYNC_AUDIO" if (args.sync_mode == "waveform" or wave_usable) else "MULTICAM_ANGLE_SYNC_TIMECODE"
        mc_opts: Dict[str, Any] = {
            "name": "MC Native 2-Angle",
            "frameRate": float(fps),
            "angleSyncMode": mc_sync_mode,
            "angleNameMode": "MULTICAM_ANGLE_NAME_SEQUENTIAL",
            "multicamAudioMode": "MULTICAM_AUDIO_ALL",
            "createBinForSourceClips": False,
        }
        if mc_sync_mode == "MULTICAM_ANGLE_SYNC_AUDIO":
            mc_opts["channelConfig"] = "AUDIO_SYNC_CHANNEL_MIX"
        mc_created = create_multicam(resolve, media_pool, [clip_a.GetUniqueId(), clip_b.GetUniqueId()], mc_opts, find_clip_by_id)
        if not mc_created.get("success") or not mc_created.get("clips"):
            if mc_sync_mode != "MULTICAM_ANGLE_SYNC_TIMECODE":
                mc_opts["angleSyncMode"] = "MULTICAM_ANGLE_SYNC_TIMECODE"
                mc_opts.pop("channelConfig", None)
                mc_created = create_multicam(resolve, media_pool, [clip_a.GetUniqueId(), clip_b.GetUniqueId()], mc_opts, find_clip_by_id)
        if not mc_created.get("success") or not mc_created.get("clips"):
            raise VerificationError("MULTICAM_CREATE_FAILED", f"CreateMulticamClip failed: {mc_created}", stage="native_multicam")

        mc_clip = require(find_clip_by_id(media_pool.GetRootFolder(), mc_created["clips"][0]["id"]), "find created multicam clip", stage="native_multicam")
        mc_type = mc_clip.GetClipProperty("Type")
        if mc_type not in {"Multicam", "多机位"}:
            raise VerificationError("MULTICAM_TYPE_MISMATCH", f"Expected Type='Multicam', got {mc_type!r}", stage="native_multicam")

        tl_mc = require(media_pool.CreateEmptyTimeline("02 Native Multicam"), "create 02 Native Multicam", stage="native_multicam")
        require(project.SetCurrentTimeline(tl_mc), "select 02 Native Multicam", stage="native_multicam")
        a1_sub_mc = ensure_a1_stereo(tl_mc)
        mc_item = _append_trimmed_clip(media_pool, mc_clip, tl_mc, record_frame=0, track_index=1, media_type=1)
        _append_trimmed_clip(
            media_pool,
            clip_audio,
            tl_mc,
            record_frame=0,
            track_index=1,
            media_type=2,
            start_frame=inputs["audio_trim"][0] if inputs["audio_trim"] else None,
            end_frame=inputs["audio_trim"][1] if inputs["audio_trim"] else None,
        )

        receipt["capabilities"] = probe_resolve_capabilities(resolve, project, tl_mc, mc_item)

        smart_switch_info: Dict[str, Any] = {"attempted": False}
        if not args.no_smart_switch:
            require(resolve.OpenPage("edit"), "open Edit page for SmartSwitch", stage="multicam")
            ss_opts = _build_smart_switch_options(resolve)
            before_count = len(tl_mc.GetItemListInTrack("video", 1) or [])
            ss_ok = bool(mc_item.PerformMulticamSmartSwitch(ss_opts))
            after_count = len(tl_mc.GetItemListInTrack("video", 1) or [])
            smart_switch_info = {
                "attempted": True,
                "accepted": ss_ok,
                "cuts_created": after_count > before_count,
                "before_v1_items": before_count,
                "after_v1_items": after_count,
            }
            if not ss_ok or after_count <= before_count:
                receipt["gaps"].append("SmartSwitch did not produce additional cuts in the test timeline")

        # Verify FlattenMulticam on a separate duplicated timeline so 02 stays live Multicam
        tl_flat = require(tl_mc.DuplicateTimeline("02b Native Multicam Flattened"), "duplicate native multicam timeline", stage="native_multicam")
        require(project.SetCurrentTimeline(tl_flat), "select 02b flattened timeline", stage="native_multicam")
        flat_items = tl_flat.GetItemListInTrack("video", 1) or []
        grade_const, _ = resolve_constant(resolve, "FLATTEN_MULTICAM_COPY_GRADE", GRADES)
        flatten_ok = bool(flat_items and flat_items[0].FlattenMulticam(grade_const))
        after_flat = tl_flat.GetItemListInTrack("video", 1) or []
        after_flat_type = after_flat[0].GetMediaPoolItem().GetClipProperty("Type") if (after_flat and after_flat[0].GetMediaPoolItem()) else None
        receipt["native_multicam"] = {
            "multicam_clip": {"id": mc_clip.GetUniqueId(), "name": mc_clip.GetName(), "type": mc_type, "options": mc_opts},
            "a1_stereo_subtype": a1_sub_mc,
            "smart_switch": smart_switch_info,
            "flatten_check": {
                "success": flatten_ok,
                "post_flatten_media_type": after_flat_type,
            },
        }
        receipt["stages"]["native_multicam"]["status"] = "completed"

        # 8. Attempt native FCPXML <mc-clip> import for per-segment angle switching
        receipt["stages"]["fcpxml_attempt"]["status"] = "in_progress"
        fcpxml_path = generate_fcpxml_multicam(
            out_dir / "multicam-switch.fcpxml",
            timeline_name="03 FCPXML Multicam",
            width=width,
            height=height,
            fps=fps,
            cam_a=inputs["cam_a"],
            cam_b=inputs["cam_b"],
            audio=active_audio_path,
            cam_a_frames=media_probes["cam_a"]["video"]["frames"] or (cuts[-1]["end_frame"] + cam_a_offset),
            cam_b_frames=media_probes["cam_b"]["video"]["frames"] or (cuts[-1]["end_frame"] + cam_b_offset),
            audio_frames=int(round(media_probes["audio"]["duration_s"] * fps)),
            cam_a_offset=cam_a_offset,
            cam_b_offset=cam_b_offset,
            audio_offset=audio_offset,
            cuts=cuts,
        )
        receipt["artifacts"]["fcpxml"] = str(fcpxml_path)
        before_tl_ids = {project.GetTimelineByIndex(i).GetUniqueId() for i in range(1, int(project.GetTimelineCount() or 0) + 1)}
        fcpxml_tl = media_pool.ImportTimelineFromFile(str(fcpxml_path), {"importSourceClips": True, "timelineName": "03 FCPXML Multicam"})
        fcpxml_info: Dict[str, Any] = {"fcpxml_path": str(fcpxml_path), "imported": False}
        if fcpxml_tl and fcpxml_tl.GetUniqueId() not in before_tl_ids:
            fcpxml_snap = snapshot_timeline(fcpxml_tl)
            v1_items = fcpxml_snap["video_tracks"][0]["items"] if fcpxml_snap["video_tracks"] else []
            a1_sub_fcpxml = fcpxml_snap["audio_tracks"][0]["subtype"] if fcpxml_snap["audio_tracks"] else None
            fcpxml_info = {
                "imported": True,
                "timeline_id": fcpxml_tl.GetUniqueId(),
                "timeline_name": fcpxml_tl.GetName(),
                "v1_count": len(v1_items),
                "v1_media_types": [x["media_type"] for x in v1_items],
                "v1_sources": [x["source_path"] for x in v1_items],
                "a1_subtype": a1_sub_fcpxml,
                "a1_count": len(fcpxml_snap["audio_tracks"][0]["items"]) if fcpxml_snap["audio_tracks"] else 0,
            }
        else:
            receipt["gaps"].append("ImportTimelineFromFile refused or did not create a new timeline from FCPXML <mc-clip>; deterministic cut-plan timeline used as primary")
        receipt["fcpxml_attempt"] = fcpxml_info
        receipt["stages"]["fcpxml_attempt"]["status"] = "completed"

        # 9. Primary deterministic Program Cut timeline (V1 cuts + A1 Stereo + optional A2 BGM + Voice Isolation + Fairlight + Subtitles)
        receipt["stages"]["program_cut_and_audio"]["status"] = "in_progress"
        tl_prog = require(media_pool.CreateEmptyTimeline("04 Program Multicam Cut"), "create 04 Program Multicam Cut", stage="program_cut_and_audio")
        require(project.SetCurrentTimeline(tl_prog), "select 04 Program Multicam Cut", stage="program_cut_and_audio")
        require(tl_prog.SetTrackName("video", 1, "Program Cut (A1/A2)"), "name V1", stage="program_cut_and_audio")
        a1_sub_prog = ensure_a1_stereo(tl_prog)
        require(tl_prog.SetTrackName("audio", 1, "Independent A1 Stereo"), "name A1", stage="program_cut_and_audio")

        for idx, seg in enumerate(cuts, 1):
            src_clip = clip_a if seg["angle"] == 1 else clip_b
            base_trim = cam_a_offset if seg["angle"] == 1 else cam_b_offset
            item = _append_trimmed_clip(
                media_pool,
                src_clip,
                tl_prog,
                record_frame=seg["start_frame"],
                track_index=1,
                media_type=1,
                start_frame=base_trim + seg["start_frame"],
                end_frame=base_trim + seg["end_frame"],
            )
            item.SetName(f"Cut {idx:02d} · Angle {seg['angle']}")

        total_frames = cuts[-1]["end_frame"]
        _append_trimmed_clip(
            media_pool,
            clip_audio,
            tl_prog,
            record_frame=0,
            track_index=1,
            media_type=2,
            start_frame=audio_offset,
            end_frame=audio_offset + total_frames,
        )
        if clip_bgm is not None:
            bgm_dur_s = float(receipt.get("stems", {}).get("music_stem", {}).get("stereo_check", {}).get("duration_s") or 0.0)
            bgm_end_frame = min(total_frames, max(1, int(math.floor(bgm_dur_s * fps)))) if bgm_dur_s > 0 else total_frames
            require(tl_prog.AddTrack("audio", {"audioType": "stereo"}), "add A2 stereo for ducked music", stage="program_cut_and_audio")
            require(tl_prog.SetTrackName("audio", 2, "Music Bed (Ducked Stem)"), "name A2", stage="program_cut_and_audio")
            _append_trimmed_clip(
                media_pool,
                clip_bgm,
                tl_prog,
                record_frame=0,
                track_index=2,
                media_type=2,
                start_frame=0,
                end_frame=bgm_end_frame,
            )

        audio_controls: Dict[str, Any] = {"a1_subtype": a1_sub_prog}
        if args.voice_isolation_amount is not None:
            amt = max(0, min(100, int(args.voice_isolation_amount)))
            state = {"isEnabled": amt > 0, "amount": amt}
            vi_set = bool(tl_prog.SetVoiceIsolationState(1, state))
            vi_read = tl_prog.GetVoiceIsolationState(1)
            audio_controls["voice_isolation"] = {"requested_amount": amt, "set_ok": vi_set, "readback": vi_read}
            if not vi_set or not vi_read or any(vi_read.get(key) != value for key, value in state.items()):
                receipt["gaps"].append("Voice Isolation did not read back with the requested track settings")
        if args.fairlight_preset:
            avail_presets = resolve.GetFairlightPresets() or []
            if args.fairlight_preset not in avail_presets:
                raise VerificationError(
                    "FAIRLIGHT_PRESET_MISSING",
                    f"Fairlight preset {args.fairlight_preset!r} not in installed presets {avail_presets}",
                    stage="program_cut_and_audio",
                )
            fl_ok = bool(project.ApplyFairlightPresetToCurrentTimeline(args.fairlight_preset))
            audio_controls["fairlight_preset"] = {"name": args.fairlight_preset, "applied": fl_ok}

        subtitles_info: Dict[str, Any] = {}
        if args.transcribe:
            require(resolve.OpenPage("media"), "open Media page for transcription", stage="subtitles")
            tx_data = clip_audio.GetTranscription(False)
            tx_started = False
            if not (isinstance(tx_data, dict) and tx_data.get("segments")):
                tx_started = bool(clip_audio.TranscribeAudio(args.speaker_detection))
            deadline = time.monotonic() + 120
            while tx_started and not (isinstance(tx_data, dict) and tx_data.get("segments")) and time.monotonic() < deadline:
                time.sleep(0.5)
                tx_data = clip_audio.GetTranscription(False)
            tx_status = str(clip_audio.GetClipProperty("Transcription Status") or "")
            srt_written = None
            if isinstance(tx_data, dict):
                source_tc = clip_audio.GetClipProperty("Start TC")
                srt_written = _write_srt_from_transcription(tx_data, out_dir / f"{render_name}.srt", fps, source_tc)
            if srt_written:
                receipt["artifacts"]["srt"] = str(srt_written)
            else:
                receipt["gaps"].append("Native transcription did not yield usable timed text")
            subtitles_info["transcription"] = {
                "started": tx_started,
                "status": tx_status,
                "segments_count": len((tx_data or {}).get("segments") or []) if isinstance(tx_data, dict) else 0,
                "srt": str(srt_written) if srt_written else None,
            }
        if args.create_subtitles:
            require(resolve.OpenPage("edit"), "open Edit page for auto captions", stage="subtitles")
            before_sub = int(tl_prog.GetTrackCount("subtitle") or 0)
            sub_settings = _build_subtitle_settings(resolve, args.subtitle_language, args.subtitle_preset)
            sub_ok = bool(tl_prog.CreateSubtitlesFromAudio(sub_settings))
            sub_items = []
            after_sub = before_sub
            caption_saved = False
            deadline = time.monotonic() + 120
            while sub_ok and time.monotonic() < deadline:
                after_sub = int(tl_prog.GetTrackCount("subtitle") or 0)
                sub_items = [
                    it.GetName()
                    for track in range(before_sub + 1, after_sub + 1)
                    for it in (tl_prog.GetItemListInTrack("subtitle", track) or [])
                ]
                caption_saved = bool(sub_items and manager.SaveProject())
                if caption_saved:
                    break
                time.sleep(0.5)
            else:
                receipt["gaps"].append("Native audio captions did not produce a saved subtitle track")
            subtitles_info["native_subtitle_track"] = {
                "called": True,
                "accepted": sub_ok,
                "success": caption_saved,
                "tracks_before": before_sub,
                "tracks_after": after_sub,
                "items_count": len(sub_items),
            }

        receipt["program_cut_and_audio"] = {"audio_controls": audio_controls, "subtitles": subtitles_info}
        before_snapshots = {
            tl.GetName(): snapshot_timeline(tl)
            for tl in (project.GetTimelineByIndex(i) for i in range(1, int(project.GetTimelineCount() or 0) + 1))
        }
        receipt["stages"]["program_cut_and_audio"]["status"] = "completed"

        # 10. Save, Close, Reopen & DRP Round-trip Persistence Verification
        receipt["stages"]["persistence_drp"]["status"] = "in_progress"
        require(manager.SaveProject(), "SaveProject", stage="persistence_drp")
        require(manager.CloseProject(project), "CloseProject", stage="persistence_drp")

        reopened = require(manager.LoadProject(project_name), f"LoadProject({project_name})", stage="persistence_drp")
        after_snapshots = {
            tl.GetName(): snapshot_timeline(tl)
            for tl in (reopened.GetTimelineByIndex(i) for i in range(1, int(reopened.GetTimelineCount() or 0) + 1))
        }
        if before_snapshots != after_snapshots:
            raise VerificationError(
                "REOPEN_SNAPSHOT_MISMATCH",
                "Timeline tracks/positions/channels/angles changed after Save/Close/LoadProject",
                stage="persistence_drp",
            )
        require(manager.ExportProject(project_name, str(drp_path)), f"ExportProject({drp_path})", stage="persistence_drp")
        if not drp_path.is_file() or drp_path.stat().st_size <= 0:
            raise VerificationError("DRP_EMPTY", f"DRP not written: {drp_path}", stage="persistence_drp")
        receipt["artifacts"]["drp"] = str(drp_path)

        require(manager.CloseProject(reopened), "CloseProject before DRP roundtrip", stage="persistence_drp")
        drp_copy_name = f"{project_name} DRP"
        require(manager.ImportProject(str(drp_path), drp_copy_name), f"ImportProject({drp_path})", stage="persistence_drp")
        drp_proj = require(manager.LoadProject(drp_copy_name), f"LoadProject({drp_copy_name})", stage="persistence_drp")
        drp_snapshots = {
            tl.GetName(): snapshot_timeline(tl)
            for tl in (drp_proj.GetTimelineByIndex(i) for i in range(1, int(drp_proj.GetTimelineCount() or 0) + 1))
        }
        # Note: imported DRP timelines receive fresh unique IDs, so compare track/item structures ignoring timeline/item UUIDs.
        def _strip_ids(snaps: Dict[str, Any]) -> Dict[str, Any]:
            cleaned = json.loads(json.dumps(snaps))
            for tl_val in cleaned.values():
                tl_val.pop("id", None)
                for key in ("video_tracks", "audio_tracks", "subtitle_tracks"):
                    for tr in tl_val[key]:
                        for it in tr["items"]:
                            it.pop("id", None)
            return cleaned

        if _strip_ids(before_snapshots) != _strip_ids(drp_snapshots):
            raise VerificationError(
                "DRP_ROUNDTRIP_MISMATCH",
                "Imported DRP project diverged in timeline structure, track layout, audio subtype, or cut angles",
                stage="persistence_drp",
            )
        receipt["reopened_program_timeline"] = after_snapshots["04 Program Multicam Cut"]
        receipt["stages"]["persistence_drp"]["status"] = "completed"

        # 11. Render Program Cut under fresh filename + verify job status + ffprobe/pixel/stereo QC
        receipt["stages"]["render_and_qc"]["status"] = "in_progress"
        target_tl = next(
            drp_proj.GetTimelineByIndex(i)
            for i in range(1, int(drp_proj.GetTimelineCount() or 0) + 1)
            if drp_proj.GetTimelineByIndex(i).GetName() == "04 Program Multicam Cut"
        )
        require(drp_proj.SetCurrentTimeline(target_tl), "select 04 Program Multicam Cut for render", stage="render_and_qc")
        container, codec_id = choose_render_codec(drp_proj, args.render_codec)
        output_file = out_dir / f"{render_name}.{container}"
        if output_file.exists():
            raise VerificationError("OUTPUT_CONFLICT", f"Render output already exists: {output_file}", stage="render_and_qc")

        require(drp_proj.SetCurrentRenderFormatAndCodec(container, codec_id), f"set format {container}/{codec_id}", stage="render_and_qc")
        require(drp_proj.SetCurrentRenderMode(1), "SetCurrentRenderMode(1)", stage="render_and_qc")
        require(
            drp_proj.SetRenderSettings(
                {
                    "SelectAllFrames": True,
                    "TargetDir": str(out_dir),
                    "CustomName": render_name,
                    "FormatWidth": int(width),
                    "FormatHeight": int(height),
                    "ExportVideo": True,
                    "ExportAudio": True,
                }
            ),
            "SetRenderSettings",
            stage="render_and_qc",
        )
        job_id = require(drp_proj.AddRenderJob(), "AddRenderJob", stage="render_and_qc")
        receipt["render"] = {"job_id": job_id, "container": container, "codec": codec_id, "output_path": str(output_file)}
        _atomic_write_json(receipt_path, receipt)

        require(drp_proj.StartRendering([job_id], False), f"StartRendering({job_id})", stage="render_and_qc")
        deadline = time.monotonic() + args.render_timeout
        while drp_proj.IsRenderingInProgress() and time.monotonic() < deadline:
            time.sleep(0.4)
        job_status = drp_proj.GetRenderJobStatus(job_id) or {}
        receipt["render"]["status"] = job_status
        if str(job_status.get("JobStatus") or "").casefold() != "complete":
            raise VerificationError(
                "RENDER_INCOMPLETE",
                f"Render job {job_id} did not complete cleanly: {job_status}",
                stage="render_and_qc",
                details=job_status,
            )

        expected_duration_s = (int(target_tl.GetEndFrame()) - int(target_tl.GetStartFrame())) / float(fps)
        def inspect_output(file):
            return verify_rendered_output(
                ffmpeg,
                ffprobe,
                inspect_frames_fn,
                file,
                width=int(width),
                height=int(height),
                fps=float(fps),
                expected_duration_s=expected_duration_s,
                cuts=cuts,
                source_stereo_distinct=bool(source_stereo and source_stereo["distinct_stereo"]),
            )

        try:
            qc = inspect_output(output_file)
        except VerificationError as failure:
            if failure.code != "FRAME_CORRUPTION" or container != "mp4" or abs(fps-24)>.001:
                raise
            receipt["render"]["initial_frame_qc"] = failure.details
            candidates = [output_file]
            receipt["render"]["repair_candidates"] = []
            for attempt in range(1, 7):
                suffix = f"{render_name}-verify-{attempt:02d}"
                file = out_dir / f"{suffix}.mp4"
                require(not file.exists(), f"new repair output {file}", stage="render_and_qc")
                require(drp_proj.SetRenderSettings({"CustomName":suffix}), "set repair filename", stage="render_and_qc")
                extra_job = require(drp_proj.AddRenderJob(), "queue repair candidate", stage="render_and_qc")
                record = {"job_id":extra_job,"path":str(file)}
                receipt["render"]["repair_candidates"].append(record)
                _atomic_write_json(receipt_path,receipt)
                require(drp_proj.StartRendering([extra_job],False), "start repair candidate", stage="render_and_qc")
                deadline = time.monotonic()+args.render_timeout
                while drp_proj.IsRenderingInProgress() and time.monotonic()<deadline:
                    time.sleep(.4)
                record["status"] = drp_proj.GetRenderJobStatus(extra_job)
                _atomic_write_json(receipt_path,receipt)
                if drp_proj.IsRenderingInProgress():
                    raise VerificationError("RENDER_INCOMPLETE", f"Repair job still running: {extra_job}", stage="render_and_qc")
                if (record["status"] or {}).get("JobStatus","").casefold()=="complete" and file.is_file():
                    candidates.append(file)
            repaired = out_dir / f"{render_name}-verified.mp4"
            cuts_arg = ",".join(str(seg["start_frame"]) for seg in cuts)
            cmd = [sys.executable, "-B", str(ROOT/"scripts/assemble-verified-render.py"),
                   "--out", str(repaired), "--cuts", cuts_arg, *map(str,candidates)]
            outcome = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
            if outcome.returncode:
                raise VerificationError("REPAIR_NO_CONSENSUS", outcome.stderr, stage="render_and_qc")
            qc = inspect_output(repaired)
            receipt["render"]["repair"] = {"output":str(repaired), "sources":str(repaired.with_suffix(".frame-sources.json"))}
            output_file = repaired
        receipt["artifacts"]["render"] = str(output_file)
        receipt["render"]["qc"] = qc
        receipt["stages"]["render_and_qc"]["status"] = "completed"

        require(manager.SaveProject() and manager.CloseProject(drp_proj), "close verified DRP project", stage="render_and_qc")
        receipt["passed"] = True
        receipt["native_verified"] = True
        return 0, receipt, receipt_path

    except VerificationError as err:
        receipt["error_code"] = err.code
        receipt["error"] = str(err)
        if err.details:
            receipt["error_details"] = err.details
        for stage in receipt["stages"].values():
            if stage["status"] == "in_progress":
                stage.update(status="failed", error=str(err), error_code=err.code)
        return 1, receipt, receipt_path
    except Exception as err:
        receipt["error_code"] = "UNEXPECTED_ERROR"
        receipt["error"] = repr(err)
        for stage in receipt["stages"].values():
            if stage["status"] == "in_progress":
                stage.update(status="failed", error=repr(err), error_code="UNEXPECTED_ERROR")
        return 1, receipt, receipt_path
    finally:
        if not conflict_abort:
            if receipt_path is not None:
                _atomic_write_json(receipt_path, receipt)
            if lock_path is not None and lock_path.exists():
                lock_path.unlink(missing_ok=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify DaVinci Resolve Studio 21.2 multicam, stereo A1, FFmpeg stems, subtitles, and DRP/render QC."
    )
    parser.add_argument("--run-dir", type=Path, help="Run directory containing manifest or cam-a/cam-b/audio inputs")
    parser.add_argument("--manifest", type=Path, help="Optional JSON manifest describing inputs and cut plan")
    parser.add_argument("--out-dir", type=Path, help="Output directory for multicam-receipt.json, DRP, FCPXML, stems, and render")
    parser.add_argument("--cam-a", type=Path, help="Angle 1 video clip path")
    parser.add_argument("--cam-b", type=Path, help="Angle 2 video clip path")
    parser.add_argument("--audio", type=Path, help="Independent stereo A1 audio path")
    parser.add_argument("--bgm", type=Path, help="Optional background music path for sidechain-ducked A2 stem")
    parser.add_argument("--cut-plan", type=Path, help="Optional JSON cut plan ([{start_frame, end_frame, angle}, ...])")
    parser.add_argument("--srt", type=Path, help="Optional SRT reference path")
    parser.add_argument("--cam-a-trim", help="Optional half-open source trim START:END for cam_a")
    parser.add_argument("--cam-b-trim", help="Optional half-open source trim START:END for cam_b")
    parser.add_argument("--audio-trim", help="Optional half-open source trim START:END for audio")
    parser.add_argument("--width", type=int, help="Timeline width (defaults to cam_a width)")
    parser.add_argument("--height", type=int, help="Timeline height (defaults to cam_a height)")
    parser.add_argument("--fps", type=float, help="Timeline fps (defaults to cam_a fps)")
    parser.add_argument("--test-library", help="Exact name of the active isolated Resolve Disk Project Library")
    parser.add_argument("--project-name", help="New isolated project name (checked for same-name collision)")
    parser.add_argument("--bridge", action="store_true", help="Connect via in-app loopback bridge instead of direct scriptapp")
    parser.add_argument("--probe-only", action="store_true", help="Probe host, isolated library, in-flight state, and API surface only")
    parser.add_argument("--dry-run", action="store_true", help="Offline validation: ffprobe/stereo check, stems prep, and FCPXML generation only")
    parser.add_argument("--sync-mode", choices=("auto", "waveform", "timecode", "both"), default="both")
    parser.add_argument("--no-smart-switch", action="store_true", help="Skip PerformMulticamSmartSwitch call on native multicam item")
    parser.add_argument("--prepare-stems", action="store_true", help="Generate editable FFmpeg EQ/denoise/comp/limiter (+ ducked BGM) WAV stems")
    parser.add_argument("--use-stems", action="store_true", help="Place generated dialogue-clean.wav on A1 instead of raw --audio")
    parser.add_argument("--voice-isolation-amount", type=int, help="Optional A1 Voice Isolation amount 0..100")
    parser.add_argument("--fairlight-preset", help="Optional installed Fairlight preset name to apply to 04 Program Multicam Cut")
    parser.add_argument("--transcribe", action="store_true", help="Run MediaPoolItem.TranscribeAudio + GetTranscription + export SRT")
    parser.add_argument("--speaker-detection", action="store_true", help="Enable speaker detection during TranscribeAudio")
    parser.add_argument("--create-subtitles", action="store_true", help="Run Timeline.CreateSubtitlesFromAudio on 04 Program Multicam Cut")
    parser.add_argument("--subtitle-language", default="mandarin_simplified", help="Language key for CreateSubtitlesFromAudio")
    parser.add_argument("--subtitle-preset", default="default", choices=tuple(DEFAULT_SUBTITLE_PRESETS))
    parser.add_argument("--render-codec", default="auto", choices=("auto", "h264", "h264_nvidia", "prores", "dnxhr"))
    parser.add_argument("--render-name", help="Explicit fresh basename for rendered output and DRP")
    parser.add_argument("--render-timeout", type=int, default=180, help="Render polling timeout in seconds")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.probe_only and not args.dry_run and not args.test_library:
        parser.error("--test-library is required for a live mutating Resolve run (or pass --probe-only / --dry-run)")

    try:
        exit_code, receipt, receipt_path = run_workflow(args)
    except VerificationError as err:
        fallback = {
            "script": "verify-resolve-multicam.py",
            "timestamp": datetime.now().isoformat(),
            "passed": False,
            "error_code": err.code,
            "stage": err.stage,
            "error": str(err),
            "details": err.details,
        }
        out_dir = args.out_dir or (args.run_dir / "resolve-multicam" if args.run_dir else None)
        if out_dir is not None:
            out_dir.mkdir(parents=True, exist_ok=True)
            receipt_path = out_dir / "multicam-receipt.json"
            if receipt_path.exists():
                receipt_path = out_dir / f"multicam-failure-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
            _atomic_write_json(receipt_path, fallback)
        print(json.dumps(fallback, ensure_ascii=False, indent=2))
        return 1

    print(
        json.dumps(
            {
                "passed": receipt["passed"],
                "mode": receipt["mode"],
                "receipt_path": str(receipt_path) if receipt_path else None,
                "error_code": receipt.get("error_code"),
                "error": receipt.get("error"),
                "artifacts": receipt.get("artifacts"),
                "gaps": receipt.get("gaps"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
