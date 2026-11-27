"""Independent project, reopen, and physical delivery checks."""

import argparse
from fractions import Fraction
from hashlib import sha256
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

if __package__:
    from .color_pipeline_contract import (
        DELIVERY_PROFILES, pixel_format_depth, validate_color_pipeline_contract, verify_deliverable_color_tags,
        verify_delivery_profile,
    )
else:
    from color_pipeline_contract import (
        DELIVERY_PROFILES, pixel_format_depth, validate_color_pipeline_contract, verify_deliverable_color_tags,
        verify_delivery_profile,
    )


_ROOT = Path(__file__).resolve().parents[2]
_MEDIUM_IL_FFMPEG_DIR = Path(os.environ.get("CREATIVE_FFMPEG_DIR", _ROOT / "runtime" / "ffmpeg" / "bin"))
_FFMPEG_DIR = _ROOT / "runtime" / "ffmpeg" / "ffmpeg-9.0.2-essentials_build" / "bin"
_VOLATILE = ("captured_at", "capture_elapsed_ms", "pid", "window_title")
_IMAGE_SUFFIXES = {".tif", ".tiff", ".png", ".jpg", ".jpeg", ".webp", ".exr", ".bmp"}


def _report(layer, violations, warnings=None, **metrics):
    return {"layer": layer, "passed": not violations, "violations": violations,
            "warnings": warnings or [], "metrics": metrics}


def _issue(code, path, **details):
    return {"code": code, "path": path, **details}


def _id(value):
    return type(value) is int or (isinstance(value, str) and bool(value.strip()))


def _sequence(record, field, violations, path="$"):
    content = record.get(field, [])
    if not isinstance(content, list):
        violations.append(_issue("ARRAY_REQUIRED", f"{path}.{field}"))
        return []
    return content


def _inventory(records, path, violations):
    inventory = {}
    for index, item in enumerate(records):
        location = f"{path}[{index}]"
        if not isinstance(item, dict) or not _id(item.get("id")):
            violations.append(_issue("ENTITY_ID_REQUIRED", location))
        elif item["id"] in inventory:
            violations.append(_issue("DUPLICATE_ENTITY_ID", location, id=item["id"]))
        else:
            inventory[item["id"]] = (item, location)
    return inventory


def _frame_range(record):
    if isinstance(record, dict):
        start, end = record.get("start_frame"), record.get("end_frame")
    elif isinstance(record, (list, tuple)) and len(record) == 2:
        start, end = record
    else:
        return None
    if type(start) is int and type(end) is int and end > start:
        return start, end
    return None


def _merge_ranges(ranges):
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _covered(start, end, ranges):
    return any(left <= start and end <= right for left, right in ranges)


def verify_project_structure(snapshot, policy=None):
    """Validate a native inventory. Timeline ranges use half-open frame intervals."""
    policy = {} if policy is None else policy
    violations = []
    if not isinstance(snapshot, dict) or not isinstance(policy, dict):
        return _report("structure", [_issue("OBJECT_REQUIRED", "$")])
    if not any(name in snapshot for name in ("tracks", "layers", "nodes")):
        violations.append(_issue("PROJECT_STRUCTURE_MISSING", "$"))
    for field in policy.get("required_inventories", ()):
        if field not in snapshot:
            violations.append(_issue("INVENTORY_MISSING", f"$.{field}"))
    inventories = {name: _inventory(_sequence(snapshot, name, violations), f"$.{name}", violations)
                   for name in ("tracks", "layers", "nodes", "media", "fonts")}
    for media, path in inventories["media"].values():
        if media.get("offline") is True or media.get("missing") is True or media.get("status") in ("offline", "missing"):
            violations.append(_issue("OFFLINE_MEDIA", path, id=media["id"]))
    for font, path in inventories["fonts"].values():
        requested = font.get("requested")
        actual = font.get("actual")
        if font.get("missing") is True or font.get("substituted") is True or (requested is not None and requested != actual):
            violations.append(_issue("FONT_SUBSTITUTION", path, requested=requested, actual=actual))

    entities = [entry for name in ("layers", "nodes") for entry in inventories[name].values()]
    coverage = []
    coverage_ids = policy.get("coverage_track_ids")
    for track, track_path in inventories["tracks"].values():
        track_id = track["id"]
        muted = track.get("muted") is True or track.get("mute") is True
        if track.get("solo") is True and track_id not in policy.get("allowed_solo_track_ids", ()):
            violations.append(_issue("UNEXPECTED_SOLO", track_path + ".solo", id=track_id))
        if muted and track_id not in policy.get("allowed_muted_track_ids", ()):
            violations.append(_issue("UNEXPECTED_MUTE", track_path + ".muted", id=track_id))
        clips = _inventory(_sequence(track, "clips", violations, track_path), track_path + ".clips", violations)
        entities.extend([(track, track_path), *clips.values()])
        for clip, path in clips.values():
            bounds = _frame_range(clip)
            if bounds is None:
                violations.append(_issue("INVALID_CLIP_RANGE", path))
                continue
            start, end = bounds
            if end - start == 1 and policy.get("allow_single_frame_cuts", True) is False:
                violations.append(_issue("SINGLE_FRAME_CUT_FORBIDDEN", path))
            selected = track_id in coverage_ids if coverage_ids is not None else track.get("kind", "video") == "video"
            if selected and not muted:
                coverage.append(bounds)
    for entity, path in entities:
        for reference, inventory in (("media_id", "media"), ("font_id", "fonts"),
                                     ("layer_id", "layers"), ("node_id", "nodes"), ("track_id", "tracks")):
            if reference in entity and entity[reference] is not None:
                identifier = entity[reference]
                if not _id(identifier) or identifier not in inventories[inventory]:
                    violations.append(_issue("BROKEN_REFERENCE", path + "." + reference, id=identifier))
        for reference in ("parent_id", "input_node_ids", "media_ids", "font_ids"):
            if reference not in entity or entity[reference] is None:
                continue
            identifiers = [entity[reference]] if reference == "parent_id" else entity[reference]
            if reference == "parent_id":
                parent_group = "layers" if path.startswith("$.layers[") else "nodes" if path.startswith("$.nodes[") else "tracks"
            else:
                parent_group = {"input_node_ids": "nodes", "media_ids": "media", "font_ids": "fonts"}[reference]
            if not isinstance(identifiers, list):
                violations.append(_issue("ARRAY_REQUIRED", path + "." + reference))
                continue
            for identifier in identifiers:
                if not _id(identifier) or identifier not in inventories[parent_group]:
                    violations.append(_issue("BROKEN_REFERENCE", path + "." + reference, id=identifier))

    allowed = []
    for index, record in enumerate(_sequence(policy, "allowed_intentional_black_ranges", violations, "$.policy")):
        bounds = _frame_range(record)
        if bounds is None:
            violations.append(_issue("INVALID_BLACK_RANGE", f"$.policy.allowed_intentional_black_ranges[{index}]"))
        else:
            allowed.append(bounds)
    allowed = _merge_ranges(allowed)
    gaps = set()
    for index, record in enumerate(_sequence(snapshot, "gaps", violations)):
        bounds = _frame_range(record)
        if bounds is None:
            violations.append(_issue("INVALID_GAP_RANGE", f"$.gaps[{index}]"))
        else:
            gaps.add(bounds)
    merged = _merge_ranges(coverage)
    if "timeline_start_frame" in snapshot or "timeline_end_frame" in snapshot:
        extent = _frame_range((snapshot.get("timeline_start_frame"), snapshot.get("timeline_end_frame")))
        if extent is None:
            violations.append(_issue("INVALID_TIMELINE_RANGE", "$"))
    else:
        extent = (merged[0][0], merged[-1][1]) if merged else None
    if extent:
        cursor, end = extent
        for left, right in merged:
            if right <= cursor:
                continue
            if left >= end:
                break
            if left > cursor:
                gaps.add((cursor, left))
            cursor = max(cursor, right)
        if cursor < end:
            gaps.add((cursor, end))
    gap_report = []
    for index, (start, end) in enumerate(sorted(gaps)):
        permitted = _covered(start, end, allowed)
        gap = {"start_frame": start, "end_frame": end, "intentional": permitted}
        gap_report.append(gap)
        if not permitted:
            violations.append(_issue("UNEXPECTED_GAP", f"$.gaps[{index}]", **gap))
    return _report("structure", violations, gaps=gap_report,
                   entities={key: len(items) for key, items in inventories.items()})


def verify_reopen_state(before_snapshot, after_snapshot, volatile_fields=_VOLATILE):
    """Compare canonical native fields, preserving sequence order and all effect parameters."""
    if not isinstance(before_snapshot, dict) or not isinstance(after_snapshot, dict):
        return _report("reopen", [_issue("OBJECT_REQUIRED", "$")])
    volatile = set(volatile_fields)
    differences = []

    def compare(before, after, path):
        if isinstance(before, dict) and isinstance(after, dict):
            for key in sorted(before.keys() | after.keys()):
                child = f"{path}.{key}"
                if key in volatile or child in volatile:
                    continue
                if key not in after:
                    differences.append(_issue("FIELD_LOST_AFTER_REOPEN", child, before=before[key]))
                elif key not in before:
                    differences.append(_issue("FIELD_ADDED_AFTER_REOPEN", child, after=after[key]))
                else:
                    compare(before[key], after[key], child)
        elif isinstance(before, list) and isinstance(after, list):
            if len(before) != len(after):
                code = "ITEM_COUNT_DECREASED" if len(after) < len(before) else "ITEM_COUNT_INCREASED"
                differences.append(_issue(code, path, before=len(before), after=len(after)))
            for index, (left, right) in enumerate(zip(before, after)):
                compare(left, right, f"{path}[{index}]")
            for index in range(len(after), len(before)):
                differences.append(_issue("FIELD_LOST_AFTER_REOPEN", f"{path}[{index}]", before=before[index]))
            for index in range(len(before), len(after)):
                differences.append(_issue("FIELD_ADDED_AFTER_REOPEN", f"{path}[{index}]", after=after[index]))
        elif before != after or isinstance(before, bool) != isinstance(after, bool):
            differences.append(_issue("FIELD_CHANGED_AFTER_REOPEN", path, before=before, after=after))

    compare(before_snapshot, after_snapshot, "$")
    return _report("reopen", differences, difference_count=len(differences))


def _binary(tool, override):
    env = "FFMPEG_BIN" if tool == "ffmpeg" else "FFPROBE_BIN"
    if override or os.environ.get(env):
        return os.fspath(override or os.environ.get(env))
    for candidate_dir in (_MEDIUM_IL_FFMPEG_DIR, _FFMPEG_DIR):
        candidate = candidate_dir / (tool + ".exe")
        if candidate.is_file():
            return os.fspath(candidate)
    return os.fspath(shutil.which(tool) or tool)


def _run(argv, timeout_s):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout_s, creationflags=flags, check=False)


def _text(data):
    return data.decode("utf-8", errors="replace")


def _number(value):
    try:
        number = float(Fraction(str(value)))
        return number if math.isfinite(number) else None
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def _check_meta(actual, expected, tolerance, code, path, violations):
    if expected is not None and (actual is None or abs(actual - expected) > tolerance):
        violations.append(_issue(code, path, expected=expected, actual=actual, tolerance=tolerance))


def _probe_and_decode(media, ffprobe, ffmpeg, timeout, violations):
    probe = _run([ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(media)], timeout)
    if probe.returncode or probe.stderr:
        violations.append(_issue("FFPROBE_FAILED", "$.file", exit_code=probe.returncode,
                                 detail=_text(probe.stderr)[-1500:]))
        return None
    metadata = json.loads(probe.stdout)
    decode = _run([ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-i", str(media),
                   "-map", "0:v?", "-map", "0:a?", "-f", "null", "-"], timeout)
    if decode.returncode or decode.stderr:
        violations.append(_issue("DECODE_FAILED", "$.file", exit_code=decode.returncode,
                                 detail=_text(decode.stderr)[-1500:]))
    return metadata


def _measure_audio(media, stream_index, ffmpeg, timeout, policy, violations):
    command = [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-v", "info", "-i", str(media),
               "-map", f"0:{stream_index}", "-af", "ebur128=peak=true,astats=metadata=0:reset=0", "-f", "null", "-"]
    process = _run(command, timeout)
    log = _text(process.stderr)
    if process.returncode:
        violations.append(_issue("AUDIO_ANALYSIS_FAILED", "$.audio", exit_code=process.returncode, detail=log[-1500:]))
        return {}
    summary = log.rsplit("Integrated loudness:", 1)[-1]
    overall = log.rsplit("Overall", 1)[-1]
    reading = r"([+-]?(?:[0-9]+(?:\.[0-9]+)?|inf))"

    def measure(pattern, raw):
        matches = re.findall(pattern + reading, raw)
        return (bool(matches), _number(matches[-1]) if matches else None)

    have_i, integrated = measure(r"\bI:\s*", summary)
    have_lra, lra = measure(r"\bLRA:\s*", summary)
    have_peak, peak = measure(r"\bPeak:\s*", summary)
    have_sample, sample = measure(r"\bPeak level dB:\s*", overall)
    if not all((have_i, have_lra, have_peak, have_sample)):
        violations.append(_issue("AUDIO_METRICS_MISSING", "$.audio"))
    target = policy.get("integrated_lufs")
    if target is not None:
        _check_meta(integrated, target, policy.get("lufs_tolerance", 1.0), "LOUDNESS_OUT_OF_RANGE",
                    "$.audio.integrated_lufs", violations)
    ceiling = policy.get("max_true_peak_dbtp", -1.0)
    if peak is not None and peak > ceiling:
        violations.append(_issue("TRUE_PEAK_LIMIT_EXCEEDED", "$.audio.true_peak_dbtp", limit=ceiling, actual=peak))
    if sample is not None and sample >= 0.0:
        violations.append(_issue("DIGITAL_CLIPPING", "$.audio.sample_peak_dbfs", actual=sample))
    if lra is not None and "max_lra_lu" in policy and lra > policy["max_lra_lu"]:
        violations.append(_issue("LRA_LIMIT_EXCEEDED", "$.audio.lra_lu", limit=policy["max_lra_lu"], actual=lra))
    return {"integrated_lufs": integrated, "lra_lu": lra, "true_peak_dbtp": peak, "sample_peak_dbfs": sample}


def _color_bars(frame, np):
    # SMPTE bars may contain separate reference patches below the upper stripes.
    rows, cols, _ = frame.shape
    stripe = frame[rows // 10:rows * 3 // 5]
    if (np.ptp(stripe, axis=0).max(axis=1) <= 14).mean() < 0.87:
        return False
    colors = np.median(stripe, axis=0)
    if colors.std(axis=0).mean() < 35:
        return False
    maximum = colors.max(axis=1)
    active = colors > maximum[:, None] * 0.65
    classes = active @ np.array([4, 2, 1])
    classes[np.ptp(colors, axis=1) < 35] = 7
    edges = np.flatnonzero(np.diff(classes)) + 1
    boundaries = np.r_[0, edges, cols]
    bands = [int(classes[start]) for start, end in zip(boundaries[:-1], boundaries[1:]) if end - start >= cols / 16]
    return len(bands) >= 5 and len(set(bands) - {0, 7}) >= 4


def _visual_scan(media, stream, fps, duration, ffmpeg, timeout, policy, violations, warnings):
    import numpy as np

    width, height = 96, 54
    max_frames = policy.get("max_scan_frames", 3600)
    if type(max_frames) is not int or max_frames < 1:
        raise ValueError("max_scan_frames must be a positive integer")
    estimate = _number(stream.get("nb_frames")) or (math.ceil(fps * duration) if fps and duration else None)
    stride = max(1, math.ceil(estimate / max_frames)) if estimate else 1
    if stride > 1:
        warnings.append(_issue("FRAME_SCAN_SAMPLED", "$.video", stride=stride))
    filters = rf"select=not(mod(n\,{stride})),scale={width}:{height}:flags=area,format=rgb24,showinfo=checksum=0"
    process = _run([ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-v", "info", "-i", str(media),
                    "-map", f"0:{stream['index']}", "-filter_threads", "1", "-vf", filters,
                    "-fps_mode", "passthrough", "-frames:v", str(max_frames + 1),
                    "-an", "-c:v", "rawvideo", "-pix_fmt", "rgb24", "-threads:v", "1", "-f", "rawvideo", "-"], timeout)
    if process.returncode or not process.stdout or len(process.stdout) % (width * height * 3):
        violations.append(_issue("FRAME_SCAN_FAILED", "$.video", exit_code=process.returncode,
                                 detail=_text(process.stderr)[-1200:]))
        return {}
    frames = np.frombuffer(process.stdout, dtype=np.uint8).reshape((-1, height, width, 3))
    timestamps = re.findall(r"\bn:\s*\d+\s+pts:\s*\S+\s+pts_time:\s*(\S+)", _text(process.stderr))
    times = [_number(value) for value in timestamps]
    if len(times) != len(frames) or any(value is None for value in times):
        violations.append(_issue("FRAME_TIMESTAMPS_UNAVAILABLE", "$.video"))
        return {"frames_checked": 0}
    if len(frames) > max_frames:
        warnings.append(_issue("FRAME_SCAN_LIMIT_REACHED", "$.video", max_frames=max_frames))
    allowed_frames = []
    allowed_times = []
    for index, value in enumerate(_sequence(policy, "allowed_intentional_black_ranges", violations, "$.profile")):
        bounds = _frame_range(value)
        if bounds:
            allowed_frames.append(bounds)
            continue
        if isinstance(value, dict):
            start, end = _number(value.get("start_s")), _number(value.get("end_s"))
            if start is not None and end is not None and end > start:
                allowed_times.append((start, end))
                continue
        violations.append(_issue("INVALID_BLACK_RANGE", f"$.profile.allowed_intentional_black_ranges[{index}]"))
    first = times[0]
    anomaly_counts = {}
    for index, frame in enumerate(frames[:max_frames]):
        seconds = times[index] - first
        frame_index = index * stride
        valid_black = (any(start <= seconds < end for start, end in allowed_times)
                       or any(start <= frame_index < end for start, end in allowed_frames))
        rgb = frame.astype(np.int16)
        high, green, blue = (rgb[:, :, channel] for channel in range(3))
        red = ((high >= 110) & (green <= 65) & (blue <= 65) & (high - np.maximum(green, blue) >= 75))
        code = None
        if red.mean() >= 0.87 and high[red].std() <= 19:
            code = "OFFLINE_RED_FRAME"
        elif (rgb.max(axis=2) <= 12).mean() >= 0.998 and not valid_black:
            code = "UNEXPECTED_BLACK_FRAME"
        elif _color_bars(rgb, np):
            code = "COLOR_BARS_FRAME"
        if code:
            anomaly_counts[code] = anomaly_counts.get(code, 0) + 1
            violations.append(_issue(code, f"$.video.frames[{frame_index}]", frame=frame_index, time_s=seconds))
    scanned = frames[:max_frames]
    # BT.709 luma of decoded RGB samples, normalized to [0, 1].
    mean_rgb = scanned.mean(axis=(0, 1, 2))
    mean_luma = float(mean_rgb @ [0.2126, 0.7152, 0.0722] / 255)
    return {"frames_checked": len(scanned), "stride": stride,
            "anomaly_counts": anomaly_counts, "mean_luma": mean_luma}


def _image_depth(image, media):
    if image.format == "TIFF":
        bits = image.tag_v2.get(258)
        depths = set(bits if isinstance(bits, tuple) else (bits,))
        return next(iter(depths)) if len(depths) == 1 and None not in depths else None
    if image.format == "PNG":
        with media.open("rb") as stream:
            return stream.read(25)[24]
    if image.mode.startswith("I;16"):
        return 16
    return {"1": 1, "I": 32, "F": 32, "L": 8, "P": 8, "RGB": 8, "RGBA": 8, "CMYK": 8}.get(image.mode)


def _roi_bounds(image, roi, violations):
    if (not isinstance(roi, (list, tuple)) or len(roi) != 4 or any(type(value) is not int for value in roi)):
        violations.append(_issue("INVALID_ROI", "$.image.roi"))
        return None
    x, y, width, height = roi
    if x < 0 or y < 0 or width < 1 or height < 1 or x + width > image.width or y + height > image.height:
        violations.append(_issue("INVALID_ROI", "$.image.roi"))
        return None
    return x, y, width, height


def _export_roi(media, image, bounds, destination, depth, dpi, icc, violations):
    x, y, width, height = bounds
    output_format = {".png": "PNG", ".tif": "TIFF", ".tiff": "TIFF"}.get(destination.suffix.lower())
    if destination.resolve() == media.resolve() or output_format is None or (image.mode == "CMYK" and output_format != "TIFF"):
        violations.append(_issue("INVALID_ROI_OUTPUT", "$.image.roi"))
        return None
    created = False
    try:
        with destination.open("xb") as output:
            created = True
            if depth and depth > 8 and image.mode in ("RGB", "RGBA", "CMYK"):
                if image.format != "TIFF" or output_format != "TIFF":
                    raise ValueError("High-depth multi-channel ROI export requires a TIFF source and target")
                import tifffile

                array = tifffile.imread(media)
                if array.ndim != 3 or array.shape[:2] != (image.height, image.width):
                    raise ValueError("ROI source uses an unsupported TIFF sample layout")
                tags = [(34675, "B", len(icc), icc, False)] if icc else []
                scale = {"resolution": dpi, "resolutionunit": "INCH"} if dpi else {}
                tifffile.imwrite(output, array[y:y + height, x:x + width],
                                 photometric="separated" if image.mode == "CMYK" else "rgb",
                                 extratags=tags, **scale)
            else:
                options = {"icc_profile": icc} if icc else {}
                if dpi:
                    options["dpi"] = dpi
                image.crop((x, y, x + width, y + height)).save(output, format=output_format, **options)
    except (OSError, ValueError, ImportError, RuntimeError) as error:
        if created:
            destination.unlink(missing_ok=True)
        violations.append(_issue("ROI_EXPORT_FAILED", "$.image.roi", detail=str(error)))
        return None
    return {"path": str(destination), "x": x, "y": y, "width": width, "height": height, "scale": 1}


def _roi_pixels(media, image, depth):
    import numpy as np

    if depth and depth > 8 and image.mode in ("RGB", "RGBA", "CMYK"):
        if image.format != "TIFF":
            raise ValueError("High-depth multi-channel ROI comparison requires TIFF")
        import tifffile

        pixels = tifffile.imread(media)
        if pixels.shape != (image.height, image.width, len(image.getbands())):
            raise ValueError("ROI source uses an unsupported TIFF sample layout")
        return pixels
    return np.asarray(image)


def _compare_roi(media, image, depth, bounds, reference, threshold, violations):
    import numpy as np
    from PIL import Image

    x, y, width, height = bounds
    try:
        with Image.open(reference) as expected_image:
            if ((expected_image.width, expected_image.height) != (width, height)
                    or expected_image.mode != image.mode
                    or _image_depth(expected_image, reference) != depth):
                violations.append(_issue("ROI_REFERENCE_MISMATCH", "$.image.roi",
                                         expected_size=[width, height], expected_mode=image.mode,
                                         expected_bit_depth=depth))
                return {}
            expected = _roi_pixels(reference, expected_image, depth)
        actual = _roi_pixels(media, image, depth)[y:y + height, x:x + width]
        # Promote before subtraction so unsigned channel samples cannot wrap.
        delta = np.abs(actual.astype(np.float64) - expected.astype(np.float64))
        if not np.isfinite(delta).all():
            raise ValueError("ROI contains non-finite samples")
    except (OSError, ValueError, ImportError, RuntimeError) as error:
        violations.append(_issue("ROI_REFERENCE_READ_FAILED", "$.image.roi", detail=str(error)))
        return {}
    changed = delta != 0
    metrics = {"max_abs_diff": float(delta.max()), "mean_abs_diff": float(delta.mean()),
               "changed_pixel_count": int(np.count_nonzero(changed if delta.ndim == 2 else changed.any(axis=2)))}
    if metrics["max_abs_diff"] > threshold:
        violations.append(_issue("ROI_PIXEL_DIFFERENCE_EXCEEDED", "$.image.roi",
                                 limit=threshold, **metrics))
    return metrics


def _verify_image(media, policy, contract, roi_output, violations, roi_reference_path=None, roi_max_abs_diff=0):
    from PIL import Image, ImageCms

    with Image.open(media) as proof:
        proof.verify()
    with Image.open(media) as image:
        image.load()
        name = policy.get("name")
        mode = image.mode
        native_dpi = image.info.get("dpi")
        # Pillow can expose TIFF resolution as IFDRational. Keep the receipt JSON-native.
        dpi = tuple(map(_number, native_dpi)) if native_dpi else None
        if dpi and None in dpi:
            dpi = None
        icc = image.info.get("icc_profile")
        depth = _image_depth(image, media)
        for field in ("width", "height"):
            _check_meta(getattr(image, field), policy.get(field), 0, "IMAGE_DIMENSION_MISMATCH", f"$.image.{field}", violations)
        expected_depth = contract["bit_depth"] if contract else policy.get("bit_depth")
        _check_meta(depth, expected_depth, 0, "IMAGE_BIT_DEPTH_MISMATCH", "$.image.bit_depth", violations)
        icc_hash = sha256(icc).hexdigest() if icc else None
        icc_name = None
        if icc:
            try:
                icc_name = ImageCms.getProfileDescription(ImageCms.ImageCmsProfile(io.BytesIO(icc))).strip()
            except (OSError, ValueError, ImageCms.PyCMSError):
                violations.append(_issue("ICC_PROFILE_INVALID", "$.image.icc"))
        expected_hash = contract.get("icc_profile_sha256") if contract else policy.get("icc_profile_sha256")
        if expected_hash and expected_hash != icc_hash:
            violations.append(_issue("ICC_PROFILE_HASH_MISMATCH", "$.image.icc", expected=expected_hash, actual=icc_hash))
        if name in ("print-cmyk", "web-srgb"):
            if depth not in DELIVERY_PROFILES[name]["bit_depth"]:
                violations.append(_issue("IMAGE_BIT_DEPTH_MISMATCH", "$.image.bit_depth", actual=depth))
            if not icc:
                violations.append(_issue("ICC_PROFILE_MISSING", "$.image.icc"))
            if name == "print-cmyk":
                if mode != "CMYK" or (icc and icc[16:20] != b"CMYK"):
                    violations.append(_issue("IMAGE_NOT_CMYK", "$.image.mode", actual=mode))
                minimum = max(300, policy.get("min_dpi", 300))
                if not dpi or min(dpi) + 0.001 < minimum:
                    violations.append(_issue("PRINT_DPI_TOO_LOW", "$.image.dpi", minimum=minimum, actual=dpi))
            elif mode not in ("RGB", "RGBA") or (icc and
                    (icc[16:20] != b"RGB " or not (expected_hash == icc_hash or re.search(r"\bsrgb\b", icc_name or "", re.I)))):
                violations.append(_issue("IMAGE_NOT_SRGB", "$.image.mode", actual=mode, icc_description=icc_name))
        metrics = {"width": image.width, "height": image.height, "mode": mode, "dpi": dpi,
                   "bit_depth": depth, "icc_profile_sha256": icc_hash, "icc_description": icc_name}
        if roi_output is not None or roi_reference_path is not None:
            bounds = _roi_bounds(image, policy.get("roi"), violations)
            metrics["roi"] = None
            if bounds is not None:
                x, y, width, height = bounds
                roi = {"x": x, "y": y, "width": width, "height": height, "scale": 1}
                if roi_reference_path is not None:
                    roi.update(_compare_roi(media, image, depth, bounds, Path(roi_reference_path),
                                            roi_max_abs_diff, violations))
                    metrics["roi"] = roi
                if roi_output is not None:
                    exported = _export_roi(media, image, bounds, Path(roi_output), depth, dpi, icc, violations)
                    metrics["roi"] = {**roi, **exported} if exported else metrics["roi"]
        return metrics


def _video_contract(stream, profile, policy, bit_depth):
    values = DELIVERY_PROFILES.get(profile)
    if values is None:
        return None
    contract = {"alpha_mode": "none", "icc_profile_sha256": None, "ocio_config_sha256": None,
                "input_transform": None, "output_transform": None, "luts": []}
    chroma = re.search(r"(420|422|444)", stream.get("pix_fmt", ""))
    actual_chroma = ":".join(chroma[1]) if chroma else "rgb"
    actual = {"bit_depth": bit_depth, "chroma_subsampling": actual_chroma}
    for key, value in values.items():
        if isinstance(value, list):
            contract[key] = actual.get(key) if actual.get(key) in value else value[0]
        else:
            contract[key] = value
    if "bit_depth" in policy and isinstance(values["bit_depth"], list):
        depth = policy["bit_depth"]
        if depth in values["bit_depth"]:
            contract["bit_depth"] = depth
    return contract


def verify_deliverable_physical(media_path, profile, color_contract=None, *, ffmpeg_bin=None,
                                ffprobe_bin=None, timeout_s=120.0, roi_output=None,
                                roi_reference_path=None, roi_max_abs_diff=None):
    """Decode and inspect one delivery. Video profile dimensions and timings are explicit."""
    violations, warnings = [], []
    metrics = {}
    policy = {"name": profile} if isinstance(profile, str) else profile
    if not isinstance(policy, dict):
        return _report("deliverable", [_issue("INVALID_DELIVERY_PROFILE", "$.profile")])
    if roi_max_abs_diff is not None and (
            roi_reference_path is None or type(roi_max_abs_diff) not in (int, float)
            or roi_max_abs_diff < 0 or (isinstance(roi_max_abs_diff, float) and not math.isfinite(roi_max_abs_diff))):
        return _report("deliverable", [_issue("INVALID_ROI_TOLERANCE", "$.image.roi")])
    policy = dict(policy)
    name = policy.get("name")
    if name is not None and (not isinstance(name, str) or name not in DELIVERY_PROFILES):
        return _report("deliverable", [_issue("UNKNOWN_DELIVERY_PROFILE", "$.profile", actual=name)])
    if name == "streaming-lufs14":
        policy.setdefault("integrated_lufs", -14.0)
    if color_contract is not None:
        validation = (validate_color_pipeline_contract(color_contract, check_lut_files=False) if name is None else
                      verify_delivery_profile(color_contract, color_contract, name, check_lut_files=False))
        issues = validation["violations"]
        if issues:
            return _report("deliverable", issues)
    media = Path(media_path).resolve()
    ffmpeg = _binary("ffmpeg", ffmpeg_bin)
    ffprobe = _binary("ffprobe", ffprobe_bin)
    if not media.is_file():
        return _report("deliverable", [_issue("MEDIA_FILE_MISSING", "$.file", file=str(media))])
    try:
        if policy.get("media_kind") == "image" or name in ("print-cmyk", "web-srgb") or media.suffix.lower() in _IMAGE_SUFFIXES:
            metrics["image"] = _verify_image(media, policy, color_contract, roi_output, violations,
                                             roi_reference_path, roi_max_abs_diff if roi_max_abs_diff is not None else 0)
            return _report("deliverable", violations, warnings, **metrics)
        if roi_reference_path is not None:
            return _report("deliverable", [_issue("ROI_REFERENCE_REQUIRES_IMAGE", "$.image.roi")])
        metadata = _probe_and_decode(media, ffprobe, ffmpeg, timeout_s, violations)
        if metadata is None:
            return _report("deliverable", violations, warnings)
        streams = metadata.get("streams", [])
        video = next((stream for stream in streams if stream["codec_type"] == "video" and
                      not stream.get("disposition", {}).get("attached_pic")), None)
        audios = [stream for stream in streams if stream["codec_type"] == "audio"]
        if video is None and policy.get("media_kind", "video") != "audio":
            violations.append(_issue("VIDEO_STREAM_MISSING", "$.video"))
        if not audios and (policy.get("require_audio") or "integrated_lufs" in policy or policy.get("media_kind") == "audio"):
            violations.append(_issue("AUDIO_STREAM_MISSING", "$.audio"))
        duration = _number(metadata.get("format", {}).get("duration"))
        expected_duration = _number(policy.get("duration_s"))
        _check_meta(duration, expected_duration, policy.get("duration_tolerance_s", 0.05),
                    "DURATION_MISMATCH", "$.duration_s", violations)
        metrics["duration_s"] = duration
        if video is not None:
            fps = _number(video.get("avg_frame_rate")) or _number(video.get("r_frame_rate"))
            bit_depth = _number(video.get("bits_per_raw_sample")) or pixel_format_depth(video.get("pix_fmt"))
            for field in ("width", "height"):
                _check_meta(video.get(field), policy.get(field), 0, "VIDEO_DIMENSION_MISMATCH", f"$.video.{field}", violations)
            _check_meta(fps, _number(policy.get("fps")), policy.get("fps_tolerance", 0.001), "FRAME_RATE_MISMATCH",
                        "$.video.fps", violations)
            _check_meta(bit_depth, policy.get("bit_depth"), 0, "VIDEO_BIT_DEPTH_MISMATCH", "$.video.bit_depth", violations)
            expected = color_contract or _video_contract(video, name, policy, bit_depth)
            if expected:
                violations.extend(verify_deliverable_color_tags(video, expected)["violations"])
            metrics["video"] = {key: video.get(key) for key in
                                ("width", "height", "pix_fmt", "color_primaries", "color_transfer", "color_space", "color_range")}
            metrics["video"].update({"fps": fps, "bit_depth": bit_depth})
            video_duration = _number(video.get("duration")) or duration
            metrics["scan"] = _visual_scan(media, video, fps, video_duration, ffmpeg, timeout_s, policy, violations, warnings)
        if audios:
            metrics["audio"] = []
            for stream in audios:
                start = len(violations)
                audio = _measure_audio(media, stream["index"], ffmpeg, timeout_s, policy, violations)
                for violation in violations[start:]:
                    violation["stream_index"] = stream["index"]
                metrics["audio"].append({"stream_index": stream["index"], **audio})
    except subprocess.TimeoutExpired as error:
        violations.append(_issue("MEDIA_TOOL_TIMEOUT", "$.file", timeout_s=error.timeout))
    except (OSError, ImportError, ValueError, TypeError) as error:
        violations.append(_issue("MEDIA_CHECK_FAILED", "$.file", detail=str(error)))
    return _report("deliverable", violations, warnings, **metrics)


def _read_json(file):
    return json.loads(Path(file).read_text(encoding="utf-8-sig"))


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="layer", required=True)
    structure = sub.add_parser("structure")
    structure.add_argument("snapshot")
    structure.add_argument("--policy")
    reopen = sub.add_parser("reopen")
    reopen.add_argument("before")
    reopen.add_argument("after")
    reopen.add_argument("--volatile-field", action="append")
    delivery = sub.add_parser("deliverable")
    delivery.add_argument("media")
    delivery.add_argument("--profile", required=True, help="Built-in profile name or JSON file")
    delivery.add_argument("--color-contract")
    delivery.add_argument("--ffmpeg-bin")
    delivery.add_argument("--ffprobe-bin")
    delivery.add_argument("--roi-output")
    delivery.add_argument("--roi-reference-path", help="Reference image at the specified ROI dimensions")
    delivery.add_argument("--roi-max-abs-diff", type=float, help="Maximum allowed difference in native sample units")
    args = cli.parse_args(argv)
    try:
        if args.layer == "structure":
            result = verify_project_structure(_read_json(args.snapshot), _read_json(args.policy) if args.policy else None)
        elif args.layer == "reopen":
            result = verify_reopen_state(_read_json(args.before), _read_json(args.after),
                                         args.volatile_field if args.volatile_field is not None else _VOLATILE)
        else:
            profile = args.profile if args.profile in DELIVERY_PROFILES else _read_json(args.profile)
            contract = _read_json(args.color_contract) if args.color_contract else None
            result = verify_deliverable_physical(args.media, profile, contract, ffmpeg_bin=args.ffmpeg_bin,
                                                 ffprobe_bin=args.ffprobe_bin, roi_output=args.roi_output,
                                                 roi_reference_path=args.roi_reference_path,
                                                 roi_max_abs_diff=args.roi_max_abs_diff)
    except (OSError, ValueError, TypeError) as error:
        print(json.dumps(_report(args.layer, [_issue("INVALID_INPUT", "$", detail=str(error))])))
        return 2
    print(json.dumps(result, allow_nan=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
