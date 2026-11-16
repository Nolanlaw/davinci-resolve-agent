"""Repair transient tile corruption by selecting whole frames from independent native renders.

Preserves legacy SDR 24 fps Rec.709 behavior, supports CFR rational FPS (e.g. 30000/1001),
exact frame counts and native audio bitstreams, and provides opt-in 10-bit Rec.2020 PQ/HLG
without silently remapping to 8-bit/Rec.709. Memory footprint is bounded via streaming/chunked
frame decoding.
"""
import argparse
from fractions import Fraction
import itertools
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Dict, List, Optional, Set, Tuple, Union

W, H = 128, 80


def resolve_ffmpeg_binaries(
    cli_ffmpeg: Optional[Union[str, Path]] = None,
    cli_ffprobe: Optional[Union[str, Path]] = None,
) -> Tuple[str, str]:
    """Resolve ffmpeg and ffprobe locations via explicit argv, env, project runtime or PATH."""
    ffmpeg_cand = cli_ffmpeg or os.environ.get("FFMPEG_PATH")
    ffprobe_cand = cli_ffprobe or os.environ.get("FFPROBE_PATH")
    bin_dir = os.environ.get("FFMPEG_BIN")

    if not ffmpeg_cand and bin_dir:
        p = Path(bin_dir) / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if p.exists():
            ffmpeg_cand = str(p)
    if not ffprobe_cand and bin_dir:
        p = Path(bin_dir) / ("ffprobe.exe" if os.name == "nt" else "ffprobe")
        if p.exists():
            ffprobe_cand = str(p)

    if not ffmpeg_cand or not ffprobe_cand:
        # Check project-relative runtime
        root = Path(__file__).resolve().parents[1]
        fallback_bin = root / "runtime/ffmpeg/ffmpeg-9.0.2-essentials_build/bin"
        if (fallback_bin / "ffmpeg.exe").exists() and not ffmpeg_cand:
            ffmpeg_cand = str(fallback_bin / "ffmpeg.exe")
        if (fallback_bin / "ffprobe.exe").exists() and not ffprobe_cand:
            ffprobe_cand = str(fallback_bin / "ffprobe.exe")

    if not ffmpeg_cand:
        which = shutil.which("ffmpeg")
        if which:
            ffmpeg_cand = which
    if not ffprobe_cand:
        which = shutil.which("ffprobe")
        if which:
            ffprobe_cand = which

    if not ffmpeg_cand or not Path(ffmpeg_cand).exists():
        raise FileNotFoundError(f"FFmpeg binary not found (tested: {ffmpeg_cand})")
    if not ffprobe_cand or not Path(ffprobe_cand).exists():
        raise FileNotFoundError(f"FFprobe binary not found (tested: {ffprobe_cand})")

    return str(Path(ffmpeg_cand).resolve()), str(Path(ffprobe_cand).resolve())


class RenderSpec(tuple):
    """Render specification tuple (width, height, nb_frames) with rich format attributes."""

    def __new__(
        cls,
        width: int,
        height: int,
        nb_frames: int,
        fps_str: str,
        fps: Fraction,
        pix_fmt: str,
        color_space: str,
        color_range: str,
        color_transfer: str,
        color_primaries: str,
        profile: str,
        codec_name: str,
        audio_codec: str,
    ):
        instance = super().__new__(cls, (width, height, nb_frames))
        instance.width = width
        instance.height = height
        instance.nb_frames = nb_frames
        instance.fps_str = fps_str
        instance.fps = fps
        instance.pix_fmt = pix_fmt
        instance.color_space = color_space
        instance.color_range = color_range
        instance.color_transfer = color_transfer
        instance.color_primaries = color_primaries
        instance.profile = profile
        instance.codec_name = codec_name
        instance.audio_codec = audio_codec
        instance.is_10bit = pix_fmt == "yuv420p10le"
        return instance

    def __eq__(self, other):
        if not isinstance(other, RenderSpec):
            return super().__eq__(other)
        return (
            self.width == other.width
            and self.height == other.height
            and self.nb_frames == other.nb_frames
            and self.fps == other.fps
            and self.pix_fmt == other.pix_fmt
            and self.color_space == other.color_space
            and self.color_range == other.color_range
            and self.color_transfer == other.color_transfer
            and self.color_primaries == other.color_primaries
            and self.profile == other.profile
        )

    def to_dict(self) -> Dict:
        return {
            "width": self.width,
            "height": self.height,
            "nb_frames": self.nb_frames,
            "fps_str": self.fps_str,
            "pix_fmt": self.pix_fmt,
            "color_space": self.color_space,
            "color_range": self.color_range,
            "color_transfer": self.color_transfer,
            "color_primaries": self.color_primaries,
            "profile": self.profile,
            "is_10bit": self.is_10bit,
            "codec_name": self.codec_name,
            "audio_codec": self.audio_codec,
        }


def file_info(
    path: Union[str, Path],
    *,
    require_color_tags: bool = False,
    allow_hdr: bool = False,
    ffprobe_bin: Optional[str] = None,
) -> RenderSpec:
    """Inspect and validate render candidate against SDR or opt-in HDR contracts."""
    if not ffprobe_bin:
        _, ffprobe_bin = resolve_ffmpeg_binaries()

    probe_cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-show_entries",
        "stream=codec_name,codec_type,width,height,avg_frame_rate,r_frame_rate,nb_frames,pix_fmt,color_space,color_range,color_transfer,color_primaries:format=duration",
        "-of",
        "json",
        str(path),
    ]
    raw = subprocess.check_output(probe_cmd, timeout=25)
    data = json.loads(raw)

    v_stream = next(
        (s for s in data.get("streams", []) if s.get("codec_type") == "video"), None
    )
    if not v_stream:
        raise ValueError(f"{path}: missing video stream")

    a_stream = next(
        (s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None
    )
    if not a_stream:
        raise ValueError(f"{path}: missing audio")

    # Frame rate validation & CFR verification
    avg_fps_str = v_stream.get("avg_frame_rate")
    r_fps_str = v_stream.get("r_frame_rate")
    if not avg_fps_str or avg_fps_str == "0/0":
        raise ValueError(f"{path}: invalid or missing frame rate")

    try:
        avg_fps = Fraction(avg_fps_str)
    except Exception as e:
        raise ValueError(f"{path}: malformed frame rate '{avg_fps_str}': {e}")

    if r_fps_str and r_fps_str != "0/0":
        r_fps = Fraction(r_fps_str)
        if avg_fps != r_fps:
            raise ValueError(
                f"{path}: expected constant frame rate (CFR), got avg={avg_fps_str} vs r={r_fps_str}"
            )

    # Frame count extraction
    nb_frames_raw = v_stream.get("nb_frames")
    if nb_frames_raw and nb_frames_raw != "N/A":
        nb_frames = int(nb_frames_raw)
    else:
        # Fallback query using count_frames
        count_cmd = [
            ffprobe_bin,
            "-v",
            "error",
            "-count_frames",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=nb_read_frames",
            "-of",
            "json",
            str(path),
        ]
        count_data = json.loads(subprocess.check_output(count_cmd, timeout=25))
        nb_frames = int(count_data["streams"][0]["nb_read_frames"])

    # Color space & Pixel format detection
    pix_fmt = v_stream.get("pix_fmt")
    color_space = v_stream.get("color_space")
    color_range = v_stream.get("color_range")
    color_transfer = v_stream.get("color_transfer")
    color_primaries = v_stream.get("color_primaries")

    # Profile classification
    is_hdr_pq = (
        pix_fmt == "yuv420p10le"
        and color_space in ("bt2020nc", "bt2020_ncl", "bt2020")
        and color_range in ("tv", "limited", None)
        and color_transfer in ("smpte2084",)
        and color_primaries in ("bt2020",)
    )

    is_hdr_hlg = (
        pix_fmt == "yuv420p10le"
        and color_space in ("bt2020nc", "bt2020_ncl", "bt2020")
        and color_range in ("tv", "limited", None)
        and color_transfer in ("arib-std-b67",)
        and color_primaries in ("bt2020",)
    )

    is_sdr = (
        pix_fmt == "yuv420p"
        and (color_space in ("bt709", None, "unknown") or not require_color_tags)
        and (color_range in ("tv", "limited", None) or not require_color_tags)
        and (color_transfer in (None, "unknown", "bt709") or not require_color_tags)
        and (color_primaries in (None, "unknown", "bt709") or not require_color_tags)
    )

    if is_hdr_pq or is_hdr_hlg:
        if not allow_hdr:
            profile_name = "HDR10-PQ" if is_hdr_pq else "HDR-HLG"
            raise ValueError(
                f"{path}: 10-bit Rec.2020 {profile_name} detected, but 10-bit HDR requires explicit opt-in "
                f"(--hdr or --color-mode). Refusing to silently remap to 8-bit SDR Rec.709."
            )
        profile = "hdr10-pq" if is_hdr_pq else "hdr-hlg"
        norm_space = "bt2020nc"
        norm_range = "tv"
        norm_transfer = "smpte2084" if is_hdr_pq else "arib-std-b67"
        norm_primaries = "bt2020"
    elif is_sdr:
        # Check strict tag requirements if requested
        if require_color_tags and (
            color_transfer != "bt709" or color_primaries != "bt709" or color_space != "bt709"
        ):
            raise ValueError(
                f"{path}: expected verified SDR Rec.709 tags (bt709), got space={color_space}, transfer={color_transfer}, primaries={color_primaries}"
            )
        profile = "sdr"
        norm_space = "bt709"
        norm_range = "tv"
        norm_transfer = color_transfer if color_transfer in ("bt709",) else "bt709"
        norm_primaries = color_primaries if color_primaries in ("bt709",) else "bt709"
    else:
        raise ValueError(
            f"{path}: unsupported layout or color contract: pix_fmt={pix_fmt}, color_space={color_space}, "
            f"color_range={color_range}, color_transfer={color_transfer}, color_primaries={color_primaries}"
        )

    return RenderSpec(
        width=int(v_stream["width"]),
        height=int(v_stream["height"]),
        nb_frames=nb_frames,
        fps_str=avg_fps_str,
        fps=avg_fps,
        pix_fmt=pix_fmt,
        color_space=norm_space,
        color_range=norm_range,
        color_transfer=norm_transfer,
        color_primaries=norm_primaries,
        profile=profile,
        codec_name=v_stream.get("codec_name", "unknown"),
        audio_codec=a_stream.get("codec_name", "unknown"),
    )


def proxy(path: Union[str, Path], ffmpeg_bin: Optional[str] = None) -> List[memoryview]:
    """Legacy compatibility helper: read entire proxy stream into list of frames."""
    return list(proxy_stream(path, ffmpeg_bin=ffmpeg_bin))


def proxy_stream(
    path: Union[str, Path], ffmpeg_bin: Optional[str] = None
):
    """Stream downscaled proxy frames sequentially without loading full media into memory."""
    if not ffmpeg_bin:
        ffmpeg_bin, _ = resolve_ffmpeg_binaries()

    frame_bytes = W * H * 3
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-i",
        str(path),
        "-an",
        "-vf",
        f"scale={W}:{H}:flags=area",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "-",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=frame_bytes * 32)
    try:
        while True:
            chunk = proc.stdout.read(frame_bytes)
            if not chunk:
                break
            if len(chunk) != frame_bytes:
                raise RuntimeError(f"{path}: short proxy frame read ({len(chunk)} < {frame_bytes})")
            yield memoryview(chunk)
    finally:
        if proc.stdout:
            proc.stdout.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


def in_agreement(a: memoryview, b: memoryview) -> bool:
    """Determine whether two frame proxies agree, detecting full-width horizontal stripe corruption."""
    disagree = 0
    n = W * 3
    for k in range(0, len(a), n):
        hits = 0
        for i in range(k, k + n, 12):
            if abs(a[i] - b[i]) > 16 or abs(a[i + 1] - b[i + 1]) > 16 or abs(a[i + 2] - b[i + 2]) > 16:
                hits += 1
        if hits > (W / 4) * 0.55:
            disagree += 1
            if disagree >= 3:
                return False
    return True


def temporal_cost(frame: memoryview, neighbors: List[memoryview]) -> int:
    score = 0
    for neighbor in neighbors:
        score += sum(abs(a - b) for a, b in zip(frame[::12], neighbor[::12]))
    return score


def pair_cost(a: memoryview, b: memoryview) -> int:
    return sum(abs(i - j) for i, j in zip(a[::12], b[::12]))


def stripe_pattern(a: memoryview, b: memoryview) -> List[int]:
    """Compare tile spans between candidates; corrupted tiles are rarely co-located."""
    n = W * 3
    return [
        k // n
        for k in range(0, len(a), n)
        if sum(
            abs(a[i] - b[i]) > 14 or abs(a[i + 1] - b[i + 1]) > 14 or abs(a[i + 2] - b[i + 2]) > 14
            for i in range(k, k + n, 12)
        )
        > W * 0.14
    ]


def choose(seq: List[List[memoryview]], cuts: Set[int]) -> Tuple[List[int], List[Dict]]:
    """Legacy choose interface accepting pre-extracted proxy frame lists."""
    total_frames = len(seq[0])
    # Verify exact frame count match across sequences
    for s in seq:
        if len(s) != total_frames:
            raise RuntimeError(f"Proxy length mismatch: {len(s)} != {total_frames}")

    count = len(seq)
    members = range(count)
    chosen: List[int] = []
    overlaps: List[Dict] = []

    for f in range(total_frames):
        frames = [seq[i][f] for i in members]
        agreeing = {
            pair
            for pair in itertools.combinations(members, 2)
            if in_agreement(frames[pair[0]], frames[pair[1]])
        }
        largest = max(
            (
                n
                for n in range(count, 1, -1)
                if any(
                    all(pair in agreeing for pair in itertools.combinations(group, 2))
                    for group in itertools.combinations(members, n)
                )
            ),
            default=0,
        )

        if largest < 2:
            raise RuntimeError(f"No independent render agrees at frame {f}")

        groups = [
            g
            for g in itertools.combinations(members, largest)
            if all(pair in agreeing for pair in itertools.combinations(g, 2))
        ]

        if len(groups) > 1:
            nearby: List[memoryview] = []
            if chosen and f not in cuts:
                nearby.append(seq[chosen[-1]][f - 1])
            if f + 1 < total_frames and (f + 1) not in cuts:
                neighbors = [s[f + 1] for s in seq]
                nearby.append(min(neighbors, key=lambda x: temporal_cost(x, neighbors)))
            if not nearby:
                raise RuntimeError(f"Conflicting equally supported frames at edit boundary {f}")

            def cost(group):
                return min(temporal_cost(frames[i], nearby) for i in group)

            groups.sort(key=cost)
            if cost(groups[1]) - cost(groups[0]) < 100:
                shared = set.intersection(*(set(g) for g in groups))
                if not shared:
                    raise RuntimeError(f"Ambiguous disjoint groups at frame {f}: {groups}")
                groups[0] = tuple(sorted(shared)) + tuple(i for i in groups[0] if i not in shared)

        group = groups[0]
        prev_frame = seq[chosen[-1]][f - 1] if (chosen and f not in cuts) else None
        stripe_penalty = (
            0
            if largest == count or not chosen or f in cuts or prev_frame is None
            else 600 * len(stripe_pattern(frames[group[0]], prev_frame))
        )

        pick = min(
            group,
            key=lambda i: sum(pair_cost(frames[i], frames[j]) for j in group)
            + (
                0
                if largest == count or not chosen or f in cuts or prev_frame is None
                else 600 * len(stripe_pattern(frames[i], prev_frame))
            ),
        )

        chosen.append(pick)
        if largest < count:
            overlaps.append({"frame": f, "kept": pick, "agree": list(group)})

    return chosen, overlaps


def choose_streaming(
    proxy_generators, total_frames: int, cuts: Set[int]
) -> Tuple[List[int], List[Dict]]:
    """Bounded streaming frame selector using a 2-frame sliding window."""
    count = len(proxy_generators)
    members = range(count)
    chosen: List[int] = []
    overlaps: List[Dict] = []
    prev_chosen_frame: Optional[memoryview] = None

    # Buffer holds [current_frame_candidates, next_frame_candidates]
    buffer: List[List[memoryview]] = []

    def fetch_next():
        row = []
        for gen in proxy_generators:
            try:
                row.append(next(gen))
            except StopIteration:
                return None
        return row

    first_row = fetch_next()
    if first_row is not None:
        buffer.append(first_row)

    for f in range(total_frames):
        # Ensure we have lookahead frame in buffer if available
        if len(buffer) < 2 and (f + 1) < total_frames:
            next_row = fetch_next()
            if next_row is not None:
                buffer.append(next_row)

        if not buffer:
            raise RuntimeError(f"Unexpected end of proxy stream at frame {f}")

        frames = buffer[0]
        next_frames = buffer[1] if len(buffer) > 1 else None

        agreeing = {
            pair
            for pair in itertools.combinations(members, 2)
            if in_agreement(frames[pair[0]], frames[pair[1]])
        }
        largest = max(
            (
                n
                for n in range(count, 1, -1)
                if any(
                    all(pair in agreeing for pair in itertools.combinations(group, 2))
                    for group in itertools.combinations(members, n)
                )
            ),
            default=0,
        )

        if largest < 2:
            raise RuntimeError(f"No independent render agrees at frame {f}")

        groups = [
            g
            for g in itertools.combinations(members, largest)
            if all(pair in agreeing for pair in itertools.combinations(g, 2))
        ]

        if len(groups) > 1:
            nearby: List[memoryview] = []
            if prev_chosen_frame is not None and f not in cuts:
                nearby.append(prev_chosen_frame)
            if next_frames is not None and (f + 1) not in cuts:
                nearby.append(min(next_frames, key=lambda x: temporal_cost(x, next_frames)))
            if not nearby:
                raise RuntimeError(f"Conflicting equally supported frames at edit boundary {f}")

            def cost(group):
                return min(temporal_cost(frames[i], nearby) for i in group)

            groups.sort(key=cost)
            if cost(groups[1]) - cost(groups[0]) < 100:
                shared = set.intersection(*(set(g) for g in groups))
                if not shared:
                    raise RuntimeError(f"Ambiguous disjoint groups at frame {f}: {groups}")
                groups[0] = tuple(sorted(shared)) + tuple(i for i in groups[0] if i not in shared)

        group = groups[0]
        pick = min(
            group,
            key=lambda i: sum(pair_cost(frames[i], frames[j]) for j in group)
            + (
                0
                if largest == count or prev_chosen_frame is None or f in cuts
                else 600 * len(stripe_pattern(frames[i], prev_chosen_frame))
            ),
        )

        chosen.append(pick)
        if largest < count:
            overlaps.append({"frame": f, "kept": pick, "agree": list(group)})

        prev_chosen_frame = frames[pick]
        buffer.pop(0)

    return chosen, overlaps


def render(
    inputs: List[Path],
    out: Path,
    chosen: List[int],
    spec: RenderSpec,
    ffmpeg_bin: Optional[str] = None,
):
    """Assemble chosen uncompressed frames into verified intermediate video bitstream."""
    if not ffmpeg_bin:
        ffmpeg_bin, _ = resolve_ffmpeg_binaries()

    if out.exists():
        raise FileExistsError(out)

    readers = []
    muxer = None
    try:
        # Decoder pipes
        for f in inputs:
            # Match input pixel format without destructive colorspace remapping
            argv = [
                ffmpeg_bin,
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-i",
                str(f),
                "-an",
                "-pix_fmt",
                spec.pix_fmt,
                "-f",
                "rawvideo",
                "-",
            ]
            readers.append(subprocess.Popen(argv, stdout=subprocess.PIPE))

        # Output encoder configuration
        muxer_cmd = [
            ffmpeg_bin,
            "-nostdin",
            "-v",
            "error",
            "-n",
            "-f",
            "rawvideo",
            "-pixel_format",
            spec.pix_fmt,
            "-video_size",
            f"{spec.width}x{spec.height}",
            "-framerate",
            spec.fps_str,
            "-i",
            "pipe:0",
            "-an",
        ]

        if spec.is_10bit:
            muxer_cmd.extend([
                "-c:v",
                "libx265",
                "-pix_fmt",
                "yuv420p10le",
                "-crf",
                "16",
                "-preset",
                "medium",
                "-tag:v",
                "hvc1",
                "-color_primaries",
                spec.color_primaries,
                "-color_trc",
                spec.color_transfer,
                "-colorspace",
                spec.color_space,
                "-color_range",
                spec.color_range,
                "-x265-params",
                f"colorprim={spec.color_primaries}:transfer={spec.color_transfer}:colormatrix={spec.color_space}:range=limited:repeat-headers=1",
            ])
        else:
            muxer_cmd.extend([
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-crf",
                "16",
                "-preset",
                "medium",
                "-color_primaries",
                spec.color_primaries,
                "-color_trc",
                spec.color_transfer,
                "-colorspace",
                spec.color_space,
                "-color_range",
                spec.color_range,
            ])

        muxer_cmd.append(str(out))
        muxer = subprocess.Popen(muxer_cmd, stdin=subprocess.PIPE)

        # Raw frame byte size calculation
        if spec.is_10bit:
            # 10-bit 4:2:0: 2 bytes per Y sample + 2 * (1/4 * 2) for U/V = 3 bytes per pixel
            frame_size = spec.width * spec.height * 3
        else:
            # 8-bit 4:2:0: 1.5 bytes per pixel
            frame_size = spec.width * spec.height * 3 // 2

        for n, pick in enumerate(chosen):
            items = [p.stdout.read(frame_size) for p in readers]
            if any(len(i) != frame_size for i in items):
                raise RuntimeError(f"Short frame read at frame {n}")
            muxer.stdin.write(items[pick])

        muxer.stdin.close()
        for p in readers:
            p.stdout.close()
            if p.wait(timeout=20) != 0:
                raise RuntimeError("Resolve candidate decoder returned an error")
        if muxer.wait(timeout=60) != 0:
            raise RuntimeError("Export muxer returned an error")
    finally:
        for p in readers + ([muxer] if muxer else []):
            if p.poll() is None:
                p.kill()
                p.wait(timeout=12)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", required=True, type=Path, help="Final assembled MP4 output path")
    p.add_argument(
        "--cuts",
        required=True,
        help="Comma-separated known frame boundaries from native timeline (e.g. 0,24,48)",
    )
    p.add_argument(
        "--color-mode",
        choices=["auto", "sdr", "hdr10-pq", "hdr-hlg"],
        default="auto",
        help="Color recovery profile (auto detects; 10-bit HDR requires explicit opt-in)",
    )
    p.add_argument(
        "--hdr",
        "--allow-hdr",
        dest="allow_hdr",
        action="store_true",
        help="Opt-in flag to authorize 10-bit Rec.2020 PQ/HLG processing",
    )
    p.add_argument("--ffmpeg", type=Path, default=None, help="Explicit path to ffmpeg executable")
    p.add_argument("--ffprobe", type=Path, default=None, help="Explicit path to ffprobe executable")
    p.add_argument("inputs", nargs="+", type=Path, help="Three or more native render attempts")
    a = p.parse_args()

    ffmpeg_bin, ffprobe_bin = resolve_ffmpeg_binaries(a.ffmpeg, a.ffprobe)
    paths = [i.resolve() for i in a.inputs]

    if len(set(paths)) != len(paths) or len(paths) < 3:
        p.error("At least three distinct native renders required")

    if (
        a.out.suffix.lower() != ".mp4"
        or a.out.exists()
        or a.out.with_suffix(".frame-sources.json").exists()
    ):
        p.error("Choose a new .mp4 output path")

    allow_hdr = a.allow_hdr or (a.color_mode in ("hdr10-pq", "hdr-hlg"))

    # Probe all inputs
    specs = [
        file_info(f, allow_hdr=allow_hdr, ffprobe_bin=ffprobe_bin)
        for f in paths
    ]
    ref_spec = specs[0]
    mode_profile = {"sdr": "sdr", "hdr10-pq": "hdr10-pq", "hdr-hlg": "hdr-hlg"}
    if a.color_mode != "auto" and ref_spec.profile != mode_profile[a.color_mode]:
        p.error(f"Expected {a.color_mode}, found {ref_spec.profile}")
    if any(x != ref_spec for x in specs):
        raise RuntimeError(f"Native render specs do not agree: {[s.to_dict() for s in specs]}")

    cuts = {int(x) for x in a.cuts.split(",") if x.strip()}

    # Streamed proxy decoding with bounded memory
    proxy_gens = [proxy_stream(p, ffmpeg_bin=ffmpeg_bin) for p in paths]
    decisions, changes = choose_streaming(proxy_gens, ref_spec.nb_frames, cuts)

    a.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="resolve-render-", dir=a.out.parent) as scratch:
        video_only = Path(scratch) / "native-frames.mp4"
        temporary = Path(scratch) / "checked.mp4"

        render(paths, video_only, decisions, ref_spec, ffmpeg_bin=ffmpeg_bin)

        # Final muxing with native audio bitstream & verified color metadata
        mux_cmd = [
            ffmpeg_bin,
            "-nostdin",
            "-v",
            "error",
            "-n",
            "-i",
            str(video_only),
            "-i",
            str(paths[0]),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c",
            "copy",
        ]

        if ref_spec.is_10bit:
            transfer_code = 16 if ref_spec.color_transfer == "smpte2084" else 18
            mux_cmd.extend([
                "-bsf:v",
                f"hevc_metadata=video_full_range_flag=0:colour_primaries=9:transfer_characteristics={transfer_code}:matrix_coefficients=9",
                "-colorspace",
                ref_spec.color_space,
                "-color_primaries",
                ref_spec.color_primaries,
                "-color_trc",
                ref_spec.color_transfer,
            ])
        else:
            mux_cmd.extend([
                "-bsf:v",
                "h264_metadata=video_full_range_flag=0:colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
                "-colorspace",
                "bt709",
                "-color_primaries",
                "bt709",
                "-color_trc",
                "bt709",
            ])

        mux_cmd.extend(["-movflags", "+faststart+write_colr", str(temporary)])
        subprocess.run(mux_cmd, check=True, timeout=90)

        # Verify output contract
        verified_spec = file_info(
            temporary,
            require_color_tags=True,
            allow_hdr=allow_hdr,
            ffprobe_bin=ffprobe_bin,
        )
        if verified_spec != ref_spec:
            raise RuntimeError(
                f"Verified assembly changed the output contract:\nExpected: {ref_spec.to_dict()}\nGot: {verified_spec.to_dict()}"
            )

        # Integrity null mux test
        subprocess.run(
            [ffmpeg_bin, "-nostdin", "-v", "error", "-xerror", "-i", str(temporary), "-f", "null", "-"],
            check=True,
            timeout=60,
        )

        try:
            os.link(temporary, a.out)
        except FileExistsError:
            raise
        except OSError:
            with a.out.open("xb") as destination, temporary.open("rb") as source:
                shutil.copyfileobj(source, destination)

    receipt_data = {
        "output": str(a.out.resolve()),
        "paths": list(map(str, paths)),
        "spec": ref_spec.to_dict(),
        "complete_decode": True,
        "source_per_frame": decisions,
        "disagreement_frames": changes,
    }
    with a.out.with_suffix(".frame-sources.json").open("x", encoding="utf8") as receipt:
        json.dump(receipt_data, receipt, indent=2)

    print(
        f"{a.out.name}: {len(decisions)} frames; {len(changes)} required native cross-check; "
        f"audio retained ({ref_spec.audio_codec}); profile={ref_spec.profile}"
    )


if __name__ == "__main__":
    main()
