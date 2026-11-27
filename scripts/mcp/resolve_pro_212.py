"""Resolve 21.2 professional recipes and independent delivery checks."""

from graphlib import CycleError, TopologicalSorter
import json
import math
from numbers import Rational
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Literal
import unicodedata

from core.color_pipeline_contract import ColorPipelineContract, inspect_cube_lut
from core.verify_engine import verify_deliverable_physical, verify_project_structure, verify_reopen_state
from daemon.daemon_client import (
    DaemonClient, DaemonHttpError, VramLeaseUnavailable, ensure_daemon_running, read_daemon_state,
)


BASE_FAILURE = "RESOLVE_NATIVE_OPERATION_FAILED"
CATEGORIES = ("fusion", "ofx", "audio")
EFFECT_TYPES = ("video", "photo", "audio")
ISSUE_336 = "https://github.com/samuelgursky/davinci-resolve-mcp/issues/336"


def fail(code, error, **detail):
    return {"ok": False, "code": code, "error": error, **detail}


def method(owner, name):
    handler = getattr(owner, name, None)
    if not callable(handler):
        raise ValueError(f"Resolve has no callable {name} in this context")
    return handler


def string(value, label):
    if not isinstance(value, str) or not value.strip() or len(value) > 4096 or "\0" in value:
        raise ValueError(f"{label} must be a nonempty string")
    return value


def integer(value, minimum, maximum, label):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be an integer between {minimum} and {maximum}")
    return value


def numeric(value, minimum, maximum, label):
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be finite and between {minimum} and {maximum}")
    return value


def boolean(value, label):
    if type(value) is not bool:
        raise ValueError(f"{label} must be boolean")
    return value


def fields(value, required, optional=()):
    if not isinstance(value, dict):
        raise ValueError("Expected an options object")
    keys = set(value)
    if set(required) - keys or keys - (set(required) | set(optional)):
        raise ValueError(f"Expected keys {sorted(required)} with optional keys {sorted(optional)}")
    return value


def sequence(value):
    # Resolve may marshal an array as a numerically indexed table.
    if isinstance(value, dict):
        return list(value.values())
    if isinstance(value, (tuple, list)):
        return list(value)
    if value is None:
        return []
    raise ValueError("Resolve returned an unexpected list representation")


def native_app(get_resolve):
    app = get_resolve()
    if not app:
        raise ValueError("Connect to a running Resolve Studio 21.2 instance")
    version = method(app, "GetVersion")()
    if not isinstance(version, (list, tuple)) or list(version[:2]) != [21, 2]:
        raise ValueError(f"Expected Resolve 21.2, got {version!r}")
    return app


def current_project(app):
    manager = app.GetProjectManager()
    project = manager.GetCurrentProject() if manager else None
    if not project:
        raise ValueError("Open a Resolve project")
    return project


def timeline_for(project):
    timeline = project.GetCurrentTimeline()
    if not timeline:
        raise ValueError("Open a Resolve timeline")
    return timeline


def timeline_items(timeline):
    index = {}
    for track_type in ("video", "audio"):
        for track in range(1, timeline.GetTrackCount(track_type) + 1):
            for clip in sequence(timeline.GetItemListInTrack(track_type, track)):
                index[str(clip.GetUniqueId())] = clip
    return index


def item_by_id(items, item_id):
    key = string(item_id, "item_id")
    if key not in items:
        raise ValueError(f"Unknown active timeline item ID {key}")
    return items[key]


def effect_catalog(app, media_type):
    if media_type not in EFFECT_TYPES:
        raise ValueError("media_type must be video, photo or audio")
    get = method(app, "GetEffectsList")
    raw = get() if media_type == "video" else get(media_type)
    if raw is None:
        raise ValueError("Resolve.GetEffectsList returned no catalog")
    return sequence(raw)


def effect_info(effect, index):
    result = method(effect, "GetInfo")()
    return {**result, "index": index}


def clip_effects(app, action, category=None, item_id=None, effect_id=None, indices=None, media_type=None):
    if category is not None and category not in CATEGORIES:
        raise ValueError("category must be fusion, ofx or audio")
    if action == "available":
        if any(value is not None for value in (item_id, effect_id, indices)):
            raise ValueError("Available effects do not take a clip or effect selection")
        entries = effect_catalog(app, media_type or ("audio" if category == "audio" else "video"))
        return {"ok": True, "effects": [entry for entry in entries if category is None or entry.get("category") == category]}
    if action not in ("list", "add", "delete") or category is None:
        raise ValueError("Choose list, add or delete and give an effect category")
    if (effect_id is not None) != (action == "add") or (indices is not None) != (action == "delete"):
        raise ValueError("Use effect_id to add or indices to delete")
    clip = item_by_id(timeline_items(timeline_for(current_project(app))), item_id)
    if action == "add":
        key = string(effect_id, "effect_id")
        entries = effect_catalog(app, media_type or ("audio" if category == "audio" else "video"))
        if not any(entry.get("id") == key and entry.get("category") == category for entry in entries):
            raise ValueError("The effect ID is absent from Resolve's catalog for that category")
        if not method(clip, "AddEffect")(category, key):
            return fail("EFFECT_EMPTY_RETURN", "AddEffect returned no applied effect", category=category, effect_id=key)
    raw = method(clip, "GetEffects")(category)
    effects = sequence(raw)
    if action == "delete":
        if not isinstance(indices, list) or not indices or len(set(indices)) != len(indices):
            raise ValueError("Supply unique indices in Resolve's applied list")
        for position in indices:
            integer(position, 1, len(effects), "effect index")
        if not method(clip, "DeleteEffects")([effects[index - 1] for index in indices]):
            return fail(BASE_FAILURE, "DeleteEffects did not acknowledge deletion")
        remaining = sequence(method(clip, "GetEffects")(category))
        if len(remaining) != len(effects) - len(indices):
            return fail("EFFECT_READBACK_MISMATCH", "The applied list did not shrink as requested")
        effects = remaining
    if action == "add" and not effects:
        return fail("EFFECT_READBACK_MISMATCH", "AddEffect did not appear in GetEffects")
    observed = [effect_info(effect, index) for index, effect in enumerate(effects, 1)]
    if action == "add" and not any(effect.get("id") == effect_id for effect in observed):
        return fail("EFFECT_READBACK_MISMATCH", "The returned effects do not include the requested ID", effects=observed)
    return {"ok": True, "effects": observed, "native_return": "null" if action == "list" and raw is None else "list"}


COPY_KEYS = set("""
allClipAttributes clipColor flags markers allVideoAttributes compositionMode opacity position rotationAngle
anchorPoint pitch yaw allZoomAttributes scaleX scaleY allCropAttributes cropLeft cropRight cropTop cropBottom
cropSoftness retainImagePosition allFlipAttributes flipV flipH retimeProcess motionEstimation videoPlugins
colorCorrection fusionEffects allAudioAttributes audioVolume audioPlugins audioEqualizer retimeEffect rippleSequence
""".split())
STATUS_METHODS = {
    "quick_export": "GetRenderWithQuickExportStatus",
    "transcribe_audio": "GetTranscribeAudioStatus",
    "analyze_for_slate": "GetAnalyzeForSlateStatus",
    "smart_reframe": "GetSmartReframeStatus",
    "detect_scene_cuts": "GetDetectSceneCutsStatus",
    "create_subtitles_from_audio": "GetCreateSubtitlesFromAudioStatus",
}


def silence_options(options):
    validated = fields(options, (), ("threshold", "preHead", "postTail", "minimumToStrip", "crossFadeAudio"))
    for key, value in validated.items():
        if key == "threshold":
            numeric(value, -100, 10, key)
        elif key == "crossFadeAudio":
            boolean(value, key)
        else:
            integer(value, 1 if key == "minimumToStrip" else 0, 1000000, key)
    return validated


def clone_media(storage, params):
    if not params:
        raise ValueError("Supply source_dir and target_dirs")
    fields(params, ("source_dir", "target_dirs"))
    raw = params["target_dirs"]
    if not isinstance(raw, list) or not raw or len(raw) > 16:
        raise ValueError("Supply 1–16 clone destination directories")
    source = Path(string(params["source_dir"], "source_dir")).resolve(strict=True)
    destinations = [Path(string(value, "target_dir")).resolve(strict=True) for value in raw]
    if not source.is_dir() or any(not target.is_dir() or any(target.iterdir()) for target in destinations):
        raise ValueError("Clone targets must be existing empty directories")
    if len(set(destinations)) != len(destinations) or any(
        source == target or source in target.parents or target in source.parents for target in destinations
    ):
        raise ValueError("Clone paths must be unique and separate from the source tree")
    if not method(storage, "StartCloneMedia")(source.as_posix(), [target.as_posix() for target in destinations]):
        return fail(BASE_FAILURE, "StartCloneMedia refused to start")
    return {"ok": True, "submitted": True, "status": method(storage, "GetCloneStatus")()}


def timeline_ops(app, action, params):
    if action == "start_clone":
        return clone_media(app.GetMediaStorage(), params)
    if action == "clone_status":
        fields(params, ())
        return {"ok": True, "status": method(app.GetMediaStorage(), "GetCloneStatus")()}
    project = current_project(app)
    if action == "status":
        fields(params, ("task",))
        callback = STATUS_METHODS.get(params["task"])
        if not callback:
            raise ValueError(f"Choose a status task from {', '.join(STATUS_METHODS)}")
        return {"ok": True, "status": method(project, callback)(), "task": params["task"]}
    timeline = timeline_for(project)
    if action == "ripple_delete_silence":
        fields(params, (), ("options", "item_id"))
        options = silence_options(params.get("options", {}))
        # S3 exposes the timeline command. The item command is useful for explicit clip selection.
        receiver = item_by_id(timeline_items(timeline), params["item_id"]) if "item_id" in params else timeline
        native_return = method(receiver, "RippleDeleteSilence")(options)
        if not native_return:
            return fail(BASE_FAILURE, "RippleDeleteSilence returned no success", native_return=native_return)
        return {"ok": True, "action": action, "scope": "clip" if "item_id" in params else "timeline",
                "native_return": native_return}
    if action not in ("set_right_offset", "copy_attributes", "analyze_audio_levels"):
        raise ValueError("Unknown timeline action")
    items = timeline_items(timeline)
    clip = item_by_id(items, params.get("item_id"))
    if action == "set_right_offset":
        fields(params, ("item_id", "offset"), ("subframe_precision", "update_linked_items"))
        subframe = boolean(params.get("subframe_precision", False), "subframe_precision")
        linked = boolean(params.get("update_linked_items", True), "update_linked_items")
        offset = (numeric if subframe else integer)(params["offset"], -10000000, 10000000, "offset")
        before = method(clip, "GetRightOffset")(subframe)
        landed = method(clip, "SetRightOffset")(offset, subframe, linked)
        after = method(clip, "GetRightOffset")(subframe)
        if not landed or after is None or not math.isclose(after, offset, abs_tol=0.001):
            return fail("TRIM_READBACK_MISMATCH", "SetRightOffset did not produce the requested trim",
                        before=before, after=after, requested=offset)
        return {"ok": True, "before": before, "after": after}
    if action == "analyze_audio_levels":
        fields(params, ("item_id", "standard"))
        standard = string(params["standard"], "standard")
        modes = sequence(method(timeline, "GetNormalizeAudioModes")())
        if standard not in modes or standard in ("Sample Peak Program", "True Peak"):
            raise ValueError("Choose a loudness analysis standard listed by the timeline")
        result = method(clip, "AnalyzeAudioLevels")(standard)
        return {"ok": True, "levels": result} if result else fail(BASE_FAILURE, "No audio analysis returned")
    fields(params, ("item_id", "target_item_ids", "options"))
    targets = params["target_item_ids"]
    if not isinstance(targets, list) or not targets or len(targets) > 100:
        raise ValueError("Supply 1–100 target item IDs")
    target_clips = [item_by_id(items, value) for value in targets]
    if len(set(targets)) != len(targets) or params["item_id"] in targets:
        raise ValueError("Targets must be unique and different from the source")
    options = dict(fields(params["options"], (), COPY_KEYS | {"keyframeTiming"}))
    for key in options.keys() - {"keyframeTiming"}:
        boolean(options[key], key)
    if not any(options.get(key) for key in COPY_KEYS - {"rippleSequence"}):
        raise ValueError("Select at least one attribute to copy")
    if options.get("rippleSequence") and not options.get("retimeEffect"):
        raise ValueError("rippleSequence requires retimeEffect")
    if "keyframeTiming" in options:
        value = options["keyframeTiming"]
        if value not in ("maintain", "stretch_to_fit"):
            raise ValueError("keyframeTiming must be maintain or stretch_to_fit")
        options["keyframeTiming"] = getattr(app, "KEYFRAME_TIMING_" + value.upper())
    landed = method(clip, "CopyAttributes")(target_clips, options)
    return {"ok": True, "targets": targets, "options": params["options"]} if landed else fail(BASE_FAILURE, "CopyAttributes failed")


def pool_photos(pool, ids):
    if not isinstance(ids, list) or not ids or len(ids) > 250:
        raise ValueError("Supply 1–250 media pool photo IDs")
    wanted = [string(clip_id, "photo ID") for clip_id in ids]
    if len(set(wanted)) != len(wanted):
        raise ValueError("Photo IDs must be unique")
    folders = [pool.GetRootFolder()]
    indexed = {}
    while folders:
        folder = folders.pop()
        if not folder:
            continue
        folders.extend(sequence(folder.GetSubFolderList()))
        for clip in sequence(folder.GetClipList()):
            uid = str(clip.GetUniqueId())
            if uid in wanted:
                indexed[uid] = clip
        if len(indexed) == len(wanted):
            break
    return [item_by_id(indexed, key) for key in wanted]


def album_record(album, index=None):
    if not album:
        return None
    photos = sequence(method(album, "GetPhotoList")())
    return {"index": index, "id": str(album.GetUniqueId()), "name": album.GetName(), "photo_count": len(photos)}


def album_count(project):
    count = method(project, "GetPhotoAlbumCount")()
    if type(count) is not int or count < 0:
        raise ValueError("GetPhotoAlbumCount did not return a usable count")
    return count


def album_at(project, index):
    return method(project, "GetPhotoAlbumByIndex")(integer(index, 1, album_count(project), "album index"))


def album_empty(action, native_return, **values):
    return fail("PHOTO_ALBUM_EMPTY_RETURN", "Resolve returned no confirmed photo-album change",
                native_action=action, native_return=native_return, reference=ISSUE_336, **values)


PHOTO_QUICK = set("""
TargetDir CustomName BitDepth ManualQualityPercent TiffCompressionType CompressionLevel ScalePercent
Resolution IncludeMetadata
""".split())
PHOTO_SETTINGS = PHOTO_QUICK | set("""
UsePhotoAlbumName CustomSuffix FilenameDigits Format ExportAlpha AutoQualityLevel ScaleMode ScaleWidth
ScaleHeight ScaleShortSide ScaleLongSide ScaleMegapixels AllowEnlarge ResolutionUnit
""".split())
PHOTO_ENUM_PREFIX = {
    "TiffCompressionType": "PHOTO_TIFF_COMPRESSION_", "Format": "PHOTO_FORMAT_",
    "AutoQualityLevel": "PHOTO_AUTO_QUALITY_", "ScaleMode": "PHOTO_SCALE_", "ResolutionUnit": "PHOTO_RESOLUTION_UNIT_",
}
PHOTO_ENUM_CHOICES = {
    "TiffCompressionType": {"NONE", "LZW", "ZIP"}, "Format": {"JPEG", "PNG", "HEIC", "TIFF"},
    "AutoQualityLevel": {"LEAST", "LOW", "MEDIUM", "HIGH", "BEST"},
    "ScaleMode": {"ORIGINAL", "DIMENSIONS", "SHORT_SIDE", "LONG_SIDE", "PERCENT", "MEGAPIXELS"},
    "ResolutionUnit": {"PPI", "PPCM"},
}


def photo_settings(app, values, quick):
    formatted = dict(fields(values, ("TargetDir", "CustomName") if quick else (), PHOTO_QUICK if quick else PHOTO_SETTINGS))
    if not formatted:
        raise ValueError("Supply at least one photo render setting")
    for key, value in formatted.items():
        if key == "TargetDir":
            target = Path(string(value, key)).resolve(strict=True)
            if not target.is_dir() or (quick and any(target.iterdir())):
                raise ValueError("Quick Export requires an existing empty output directory")
            formatted[key] = str(target)
        elif key in ("CustomName", "CustomSuffix"):
            string(value, key)
            if re.search(r"[\\/:*?\"<>|]", value):
                raise ValueError("Render names must not contain path separators or invalid filename characters")
        elif key in ("UsePhotoAlbumName", "ExportAlpha", "AllowEnlarge", "IncludeMetadata"):
            boolean(value, key)
        elif key in PHOTO_ENUM_PREFIX:
            if not isinstance(value, str) or value.upper() not in PHOTO_ENUM_CHOICES[key]:
                raise ValueError(f"Invalid {key}; use {sorted(PHOTO_ENUM_CHOICES[key])}")
            formatted[key] = getattr(app, PHOTO_ENUM_PREFIX[key] + value.upper())
        elif key == "ScaleMegapixels":
            numeric(value, 0.1, 1000, key)
        elif key == "BitDepth":
            if type(value) is not int or value not in (8, 10, 16):
                raise ValueError("BitDepth must be 8, 10 or 16")
        else:
            limits = {"FilenameDigits": (1, 10), "ManualQualityPercent": (1, 100), "CompressionLevel": (0, 9),
                      "ScalePercent": (25, 100), "Resolution": (40, 1200 if quick else 3000)}
            integer(value, *limits.get(key, (1, 100000)), key)
    if "AutoQualityLevel" in formatted and "ManualQualityPercent" in formatted:
        raise ValueError("Choose automatic quality or manual quality")
    if quick and formatted.get("ScalePercent", 100) not in (25, 50, 75, 100):
        raise ValueError("Quick Export scale must be 25, 50, 75 or 100 percent")
    return formatted


def photo_album(app, action, params):
    project = current_project(app)
    if action == "list":
        fields(params, ())
        count = album_count(project)
        albums = [album_record(method(project, "GetPhotoAlbumByIndex")(index), index) for index in range(1, count + 1)]
        if any(album is None for album in albums):
            return album_empty(action, "null", albums=albums, declared_count=count)
        return {"ok": True, "albums": albums, "count": count}
    if action == "get":
        fields(params, ("index",))
        record = album_record(album_at(project, params["index"]), params["index"])
        return {"ok": True, "album": record} if record else album_empty(action, "null")
    if action == "render":
        fields(params, ("preset", "settings"))
        settings = photo_settings(app, params["settings"], quick=True)
        preset = string(params["preset"], "preset")
        if preset not in sequence(method(project, "GetPhotoQuickExportRenderPresets")()):
            raise ValueError("Unknown photo Quick Export preset")
        result = method(project, "RenderPhotosWithQuickExport")(preset, settings)
        return {"ok": True, "status": result} if result else album_empty(action, "empty")
    if action == "set_render_settings":
        fields(params, ("settings",))
        result = method(project, "SetPhotoRenderSettings")(photo_settings(app, params["settings"], quick=False))
        return {"ok": True, "accepted": True} if result else fail(BASE_FAILURE, "SetPhotoRenderSettings failed")
    pool = project.GetMediaPool()
    if action == "create_empty":
        fields(params, ("name",))
        result = method(pool, "CreateEmptyPhotoAlbum")(string(params["name"], "name"))
        record = album_record(result)
        return {"ok": True, "album": record} if record else album_empty(action, "null")
    if action == "create_from_photos":
        fields(params, ("name", "photo_ids"))
        clips = pool_photos(pool, params["photo_ids"])
        result = method(pool, "CreatePhotoAlbumFromPhotos")(string(params["name"], "name"), clips)
        record = album_record(result)
        if not record or record["photo_count"] != len(clips):
            return album_empty(action, "null" if result is None else "record", expected=len(clips), album=record)
        return {"ok": True, "album": record}
    if action == "add":
        fields(params, ("photo_ids", "album_id"))
        clips = pool_photos(pool, params["photo_ids"])
        album = method(project, "GetCurrentPhotoAlbum")()
        before = album_record(album)
        if not before or before["id"] != string(params["album_id"], "album_id"):
            raise ValueError("Select the intended album as current before adding photos")
        result = method(pool, "AddToPhotoAlbum")(clips)
        after = album_record(album)
        if after["photo_count"] <= before["photo_count"]:
            return album_empty(action, "null" if result is None else "empty" if not result else "list",
                               before=before["photo_count"], after=after["photo_count"],
                               alternative="create_from_photos")
        return {"ok": True, "album": after, "added": after["photo_count"] - before["photo_count"]}
    if action != "delete":
        raise ValueError("Unknown photo album action")
    fields(params, ("indices",))
    indices = params["indices"]
    if not isinstance(indices, list) or not indices or len(set(indices)) != len(indices):
        raise ValueError("Supply unique indices for existing albums")
    before = album_count(project)
    albums = [album_at(project, index) for index in indices]
    if not all(albums):
        return album_empty(action, "null")
    if not method(pool, "DeletePhotoAlbums")(albums) or album_count(project) != before - len(albums):
        return album_empty(action, "unconfirmed")
    return {"ok": True, "deleted": len(albums), "count": before - len(albums)}


def normalized_name(value):
    return "".join(char for char in unicodedata.normalize("NFKC", value).casefold() if char.isalnum())


TOOL_ALIASES = {
    "primary_balance": ("一级平衡", "一级校色", "初级平衡", "Primary Balance", "Primaries", "Primaries Balance"),
    "sat_hue_lum_mix": ("饱和度，色相与亮度 混合", "饱和度色相与亮度混合", "饱和度、色相与亮度混合",
                        "Saturation, Hue and Luminance Mix", "Saturation, Hue & Lum Mix", "Saturation, Hue and Lum Mix"),
    "primary_bars": ("一级校色条", "Primaries Bars", "Primary Bars"),
    "log_wheels": ("对数色轮", "Log Wheels", "Log"),
    "hdr_wheels": ("HDR色轮", "HDR Wheels", "High Dynamic Range"),
    "color_warper": ("色彩扭曲器", "色彩变形器", "Color Warper"),
    "color_slice": ("色彩切片", "Color Slice", "ColorSlice"),
    "rgb_mixer": ("RGB混合器", "RGB Mixer"),
    "curves": ("曲线", "自定义曲线", "Curves", "Custom Curves"),
    "qualifier": ("限定器", "HSL限定器", "Qualifier", "HSL Qualifier"),
    "power_window": ("窗口", "强力窗口", "Power Window", "Window"),
    "tracker": ("跟踪器", "Tracker"),
    "noise_reduction": ("降噪", "时域降噪", "空域降噪", "Noise Reduction", "Temporal NR", "Spatial NR"),
    "color_space_transform": ("色彩空间转换", "色彩空间变换", "Color Space Transform", "CST"),
}
TOOL_NAMES = {normalized_name(label): key for key, labels in TOOL_ALIASES.items() for label in labels}


def describe_grade(clip, lut_root=None, color_contract=None):
    if color_contract is not None:
        contract = ColorPipelineContract.validate(color_contract, base_dir=lut_root)
        if not contract["passed"]:
            return fail("COLOR_CONTRACT_INVALID", "LUT or color contract validation failed", violations=contract["violations"])
    graph = method(clip, "GetNodeGraph")()
    if not graph:
        return fail(BASE_FAILURE, "No color node graph returned")
    nodes, violations = [], []
    for index in range(1, method(graph, "GetNumNodes")() + 1):
        tools = sequence(method(graph, "GetToolsInNode")(index))
        labels = [{"tool_id": TOOL_NAMES.get(normalized_name(label)), "native_name": label} for label in tools]
        lut = method(graph, "GetLUT")(index) or None
        lut_metadata = None
        if lut and Path(lut).suffix.lower() == ".cube":
            path = Path(lut)
            if not path.is_absolute() and lut_root is None:
                violations.append({"code": "LUT_ROOT_REQUIRED", "node": index, "file": lut})
            else:
                try:
                    lut_metadata = inspect_cube_lut(Path(lut_root or ".") / path)
                    if lut_metadata["status"] == "UNKNOWN_SPACE":
                        violations.append({"code": "UNANNOTATED_LUT_FORBIDDEN", "node": index, "file": lut})
                except (OSError, ValueError):
                    violations.append({"code": "LUT_UNREADABLE", "node": index, "file": lut})
        nodes.append({"node_index": index, "label": graph.GetNodeLabel(index), "enabled": graph.GetNodeEnabled(index),
                      "tools": labels, "cdl": method(clip, "GetCDL")(index), "lut_path": lut, "lut": lut_metadata})
    if violations:
        return fail(violations[0]["code"], "The grade contains an unresolved LUT contract", nodes=nodes, violations=violations)
    return {"ok": True, "nodes": nodes}


ID = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")
LUA_KEYWORDS = frozenset("and break do else elseif end false for function if in local nil not or repeat return then true until while".split())
FUSION_TYPES = {
    "Background": ({"TopLeftRed": "unit", "TopLeftGreen": "unit", "TopLeftBlue": "unit", "TopLeftAlpha": "unit",
                    "Width": "size", "Height": "size"}, {"EffectMask": "mask"}, "image"),
    "TextPlus": ({"StyledText": "text", "Font": "name", "Style": "name", "Size": "unit", "Center": "point",
                  "Red1": "unit", "Green1": "unit", "Blue1": "unit"}, {"EffectMask": "mask"}, "image"),
    "Merge": ({"Blend": "unit", "Center": "point", "Size": "positive", "Angle": "number"},
              {"Background": "image", "Foreground": "image", "EffectMask": "mask"}, "image"),
    "Transform": ({"Center": "point", "Size": "positive", "Angle": "number"},
                  {"Input": "image", "EffectMask": "mask"}, "image"),
    "Blur": ({"XBlurSize": "positive", "YBlurSize": "positive", "Blend": "unit"},
             {"Input": "image", "EffectMask": "mask"}, "image"),
    "BrightnessContrast": ({"Gain": "positive", "Lift": "number", "Gamma": "positive", "Saturation": "positive"},
                           {"Input": "image", "EffectMask": "mask"}, "image"),
    "RectangleMask": ({"Center": "point", "Width": "unit", "Height": "unit", "SoftEdge": "unit", "Angle": "number"},
                      {"Mask": "mask"}, "mask"),
    "EllipseMask": ({"Center": "point", "Width": "unit", "Height": "unit", "SoftEdge": "unit", "Angle": "number"},
                    {"Mask": "mask"}, "mask"),
    "MediaIn": ({}, {}, "image"),
    "MediaOut": ({}, {"Input": "image"}, None),
}


def ident(name):
    if not isinstance(name, str) or not ID.fullmatch(name) or name in LUA_KEYWORDS:
        raise ValueError(f"Invalid Fusion identifier {name!r}")
    return name


def typed_value(shape, value, name):
    if shape in ("text", "name"):
        if not isinstance(value, str) or len(value) > (8000 if shape == "text" else 250) or "\0" in value:
            raise ValueError(f"Invalid {name} string")
    elif shape == "point":
        if not isinstance(value, list) or len(value) != 2:
            raise ValueError(f"{name} must be a two-number point")
        return [numeric(item, -10000, 10000, name) for item in value]
    elif shape == "size":
        integer(value, 1, 16384, name)
    else:
        bounds = {"unit": (0, 1), "positive": (0, 10000), "number": (-10000, 10000)}
        numeric(value, *bounds[shape], name)
    return value


def lua_value(value):
    if isinstance(value, str):
        escaped = []
        for char in value:
            if char in '\\"':
                escaped.append("\\" + char)
            elif ord(char) < 32 or ord(char) == 127:
                escaped.append(f"\\{ord(char):03d}")
            else:
                escaped.append(char)
        return '"' + "".join(escaped) + '"'
    if isinstance(value, list):
        return "{ " + ", ".join(map(lua_value, value)) + " }"
    return json.dumps(value, allow_nan=False)


def build_fusion_plan(nodes, connections):
    if not isinstance(nodes, list) or not 1 <= len(nodes) <= 100:
        raise ValueError("Supply 1–100 declarative Fusion nodes")
    if not isinstance(connections, list) or len(connections) > 300:
        raise ValueError("Supply up to 300 declarative Fusion connections")
    named = {}
    for offset, node in enumerate(nodes):
        fields(node, ("id", "type"), ("inputs", "position"))
        name = ident(node["id"])
        kind = ident(node["type"])
        if name in named or kind not in FUSION_TYPES:
            raise ValueError(f"Duplicate name or unsupported Fusion node type: {name} ({kind})")
        options, _, _ = FUSION_TYPES[kind]
        values = fields(node.get("inputs", {}), (), options)
        position = typed_value("point", node.get("position", [offset * 2, 0]), "position")
        named[name] = {"id": name, "type": kind, "position": position,
                       "inputs": {key: typed_value(options[key], value, key) for key, value in values.items()}}
    inputs = {name: {} for name in named}
    edges = []
    sorter = TopologicalSorter({name: () for name in named})
    for link in connections:
        fields(link, ("source", "target", "input"), ("output",))
        source, target, port = (ident(link[key]) for key in ("source", "target", "input"))
        output = ident(link.get("output", "Output"))
        if source not in named or target not in named:
            raise ValueError(f"Dangling Fusion connection {source} -> {target}")
        value_type = FUSION_TYPES[named[source]["type"]][2]
        wanted = FUSION_TYPES[named[target]["type"]][1].get(port)
        if not value_type or wanted != value_type or output != "Output" or port in inputs[target]:
            raise ValueError(f"Unsupported or duplicate connection to {target}.{port}")
        edge = {"source": source, "target": target, "input": port, "output": output}
        edges.append(edge)
        inputs[target][port] = edge
        sorter.add(target, source)
    try:
        ordered = list(sorter.static_order())
    except CycleError as error:
        raise ValueError(f"Fusion connections contain a cycle: {error.args[1]}") from error
    lines = ["{", "  Tools = ordered() {"]
    for name in ordered:
        node = named[name]
        lines.extend([f"    {name} = {node['type']} {{", "      Inputs = {"])
        for port, value in node["inputs"].items():
            lines.append(f"        {port} = Input {{ Value = {lua_value(value)}, }},")
        for port, wire in inputs[name].items():
            lines.append(f"        {port} = Input {{ SourceOp = {lua_value(wire['source'])}, "
                         f"Source = {lua_value(wire['output'])}, }},")
        lines.extend(["      },", f"      ViewInfo = OperatorInfo {{ Pos = {lua_value(node['position'])} }},", "    },"])
    lines.extend(["  },", "}", ""])
    return {"nodes": [named[name] for name in ordered], "connections": edges, "setting": "\n".join(lines)}


def fusion_tools(comp):
    return {tool.GetAttrs("TOOLS_Name"): tool for tool in sequence(comp.GetToolList(False))}


def verify_fusion_plan(comp, plan):
    tools = fusion_tools(comp)
    for node in plan["nodes"]:
        key = node["id"]
        if key not in tools or tools[key].GetAttrs("TOOLS_RegID") != node["type"]:
            raise ValueError(f"Fusion node readback differs for {key}")
    for link in plan["connections"]:
        target = tools[link["target"]]
        port = next((value for value in sequence(target.GetInputList())
                     if value.GetAttrs("INPS_ID") == link["input"]), None)
        output = port.GetConnectedOutput() if port else None
        if not output or output.GetTool().GetAttrs("TOOLS_Name") != link["source"] or (
            output.GetAttrs("OUTS_ID") != link["output"]
        ):
            raise ValueError(f"Fusion link readback differs for {link['target']}.{link['input']}")
    return list(tools)


def export_fusion_comp(item, path, comp_index=1):
    path = Path(path)
    if path.exists():
        raise FileExistsError(f"Fusion export already exists: {path}")
    method(item, "ExportFusionComp")(str(path), comp_index)
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"Resolve did not export a usable Fusion composition: {path}")


def import_fusion_comp(item, path):
    imported = method(item, "ImportFusionComp")(str(path))
    if not imported:
        raise RuntimeError(f"Resolve did not attach the exported Fusion composition: {path}")
    return imported


def apply_fusion_plan(comp, plan, persist_item=None, project_manager=None, temp_dir=None, *, comp_index=1):
    """Build the graph, optionally reattach its native export and save the active project."""
    if persist_item is not None:
        integer(comp_index, 1, 1000, "comp_index")
    planned = [node["id"] for node in plan["nodes"]]
    created = {}
    comp.Lock()
    try:
        if set(planned) & fusion_tools(comp).keys():
            raise ValueError("A requested Fusion node name already exists")
        comp.StartUndo("Creative Agent Fusion nodes")
        try:
            for node in plan["nodes"]:
                tool = comp.AddTool(node["type"], *node["position"])
                if not tool:
                    raise ValueError(f"Fusion did not create {node['type']}")
                created[node["id"]] = tool
                tool.SetAttrs({"TOOLS_Name": node["id"]})
                for port, value in node["inputs"].items():
                    if tool.SetInput(port, value) is False:
                        raise ValueError(f"Fusion rejected {node['id']}.{port}")
            for link in plan["connections"]:
                created[link["target"]].ConnectInput(link["input"], created[link["source"]], link["output"])
            verify_fusion_plan(comp, plan)
        except Exception:
            for tool in reversed(list(created.values())):
                comp.DeleteTool(tool)
            raise
        finally:
            comp.EndUndo(True)
    finally:
        comp.Unlock()
    result = {"ok": True, "verified_nodes": planned, "verified_connections": plan["connections"]}
    if persist_item is not None:
        with TemporaryDirectory(prefix="resolve-fusion-", dir=temp_dir) as directory:
            path = Path(directory) / "composition.comp"
            export_fusion_comp(persist_item, path, comp_index)
            verify_fusion_plan(import_fusion_comp(persist_item, path), plan)
            if project_manager is not None and not method(project_manager, "SaveProject")():
                raise RuntimeError("Resolve attached the Fusion composition, but project save failed")
        result.update(reattached=True, project_saved=project_manager is not None)
    return result


def verify_three_layers(layer, snapshot=None, policy=None, before=None, after=None,
                        media_path=None, profile=None, color_contract=None, roi_output=None):
    supplied = {key for key, value in locals().items() if key != "layer" and value is not None}
    required, optional = {
        "structure": ({"snapshot"}, {"policy"}),
        "reopen": ({"before", "after"}, set()),
        "deliverable": ({"media_path", "profile"}, {"color_contract", "roi_output"}),
    }[layer]
    if required - supplied or supplied - (required | optional):
        raise ValueError(f"{layer} requires {sorted(required)} and accepts {sorted(optional)}")
    if layer == "structure":
        return verify_project_structure(snapshot, policy)
    if layer == "reopen":
        return verify_reopen_state(before, after)
    if color_contract is not None:
        report = ColorPipelineContract.validate(color_contract, base_dir=Path(media_path).absolute().parent)
        if not report["passed"]:
            return {"layer": layer, **report, "metrics": {}}
    report = verify_deliverable_physical(
        media_path, profile, color_contract, roi_output=roi_output,
        ffmpeg_bin=os.getenv("FFMPEG_BIN"), ffprobe_bin=os.getenv("FFPROBE_BIN"),
    )

    def encode(value):
        if isinstance(value, Rational):
            return float(value)
        raise TypeError(f"Unsupported verification metadata: {type(value).__name__}")

    return json.loads(json.dumps(report, default=encode, allow_nan=False))


def daemon_connection(ensure_running=False):
    if ensure_running:
        return ensure_daemon_running()
    state = read_daemon_state()
    if state is None:
        raise ValueError("No creative host daemon was published")
    client = DaemonClient(state)
    health = client.health()
    if any(health.get(key) != state[key] for key in ("pid", "startedAt", "protocolVersion")):
        raise ValueError("Daemon health does not match the published identity")
    return client


def validated_key(key):
    key = string(key, "operation_key")
    if key != key.strip() or len(key) > 240 or re.search(r"[\x00-\x1f]", key):
        raise ValueError("Invalid operation_key")
    return key


def daemon_control(action, operation_key=None, ensure_running=False, dry_run=False):
    if (action in ("get_job", "claim_job")) != (operation_key is not None):
        raise ValueError("Supply operation_key only for get_job or claim_job")
    if operation_key is not None:
        validated_key(operation_key)
    if dry_run:
        return {"ok": True, "dry_run": True, "action": action, "operation_key": operation_key,
                "ensure_running": ensure_running}
    client = daemon_connection(ensure_running)
    if action == "get_job":
        return {"ok": True, "job": client.get_job_by_key(operation_key)}
    if action == "claim_job":
        try:
            prior = client.get_job_by_key(operation_key)
        except DaemonHttpError as error:
            if error.status != 404:
                raise
            prior = None
        if prior and prior["spec"]["hostApp"] != "resolve":
            raise ValueError("The operation_key belongs to another desktop host")
        spec = prior["spec"] if prior else {
            "operation_key": operation_key, "executor": "noop", "mode": "read", "hostApp": "resolve",
            "payload": {"operation": "daemon_control"},
        }
        return {"ok": True, **client.submit_or_reclaim_job(spec, wait_for_dispatch=False)}
    health = client.health()
    return {"ok": True, "vram": health["vram"]} if action == "vram" else {"ok": True, "health": health}


def run_matte_with_daemon(operation_key, spec, run):
    client = daemon_connection()
    external = {"operation_key": validated_key(operation_key), "executor": "external", "hostApp": "resolve",
                "mode": "write", "sourcePaths": spec["sources"], "timeoutMs": 900000, "payload": spec["payload"]}
    claimed = client.submit_or_reclaim_job(external, wait_for_dispatch=True, timeout_s=75)
    job, reclaimed = claimed["job"], claimed["reclaimed"]
    if reclaimed or job["state"] != "Dispatched":
        return {**(job["result"] or {}), "ok": job["state"] in ("Landed", "ReopenVerified"),
                "daemon": {"job_id": job["id"], "state": job["state"], "reclaimed": reclaimed}}
    started = False
    try:
        with client.vram_lease(estimated_vram_mib=3072, owner_id=job["id"]) as lease:
            started = True
            result = run(lease)
            lease.check_active()
        state = "Landed" if result["ok"] else "Failed"
        finished = client.transition_job(job["id"], {"state": state, "result": result,
                                                     "receipt": {"operation": "track_subject_matte"}})
    except Exception as error:
        try:
            finished = client.transition_job(job["id"], {"state": "Unknown" if started else "Failed",
                                                         "receipt": {"error": str(error)}})
        except Exception as transition_error:
            error.add_note(f"Daemon reconciliation failed: {transition_error}")
            raise error from transition_error
        if not isinstance(error, VramLeaseUnavailable):
            raise
        result = fail("VRAM_LEASE_UNAVAILABLE", str(error), scheduling=error.status)
    return {**result, "daemon": {"job_id": job["id"], "state": finished["state"], "reclaimed": False}}


def register_pro_recipes(mcp, get_resolve):
    @mcp.tool()
    def resolve_clip_effects_212(
        action: Literal["available", "list", "add", "delete"],
        category: Literal["fusion", "ofx", "audio"] | None = None,
        item_id: str | None = None, effect_id: str | None = None,
        indices: list[int] | None = None, media_type: Literal["video", "audio", "photo"] | None = None,
    ) -> dict:
        """List available clip effects or inspect, apply and remove effects on an identified clip."""
        return clip_effects(native_app(get_resolve), action, category, item_id, effect_id, indices, media_type)

    @mcp.tool()
    def resolve_timeline_ops_212(action: Literal[
        "set_right_offset", "copy_attributes", "ripple_delete_silence", "analyze_audio_levels",
        "start_clone", "clone_status", "status",
    ], params: dict | None = None) -> dict:
        """Trim or copy attributes by item ID, remove silence, analyze audio or read clone and job status."""
        return timeline_ops(native_app(get_resolve), action, {} if params is None else params)

    @mcp.tool()
    def resolve_photo_album_212(action: Literal[
        "list", "get", "create_empty", "create_from_photos", "add", "delete", "set_render_settings", "render",
    ], params: dict | None = None) -> dict:
        """Manage photo albums with native readback, diagnose empty changes and export to an empty directory."""
        return photo_album(native_app(get_resolve), action, {} if params is None else params)

    @mcp.tool()
    def resolve_describe_grade_i18n(item_id: str, lut_root: str | None = None, color_contract: dict | None = None) -> dict:
        """Describe native grade tools, CDL and LUTs for an identified timeline clip."""
        app = native_app(get_resolve)
        clip = item_by_id(timeline_items(timeline_for(current_project(app))), item_id)
        return describe_grade(clip, lut_root, color_contract)

    @mcp.tool()
    def resolve_fusion_comp_builder(
        nodes: list[dict], connections: list[dict] | None = None, dry_run: bool = True,
        item_id: str | None = None, comp_index: int = 1,
    ) -> dict:
        """Plan a validated Fusion setting or build and read it back in the identified existing composition."""
        plan = build_fusion_plan(nodes, [] if connections is None else connections)
        if dry_run:
            return {"ok": True, "dry_run": True, **plan}
        app = native_app(get_resolve)
        clip = item_by_id(timeline_items(timeline_for(current_project(app))), item_id)
        comp = method(clip, "GetFusionCompByIndex")(integer(comp_index, 1, 1000, "comp_index"))
        if not comp:
            return fail("FUSION_COMP_UNAVAILABLE", "No existing Fusion composition at that index")
        return {**apply_fusion_plan(comp, plan), "setting": plan["setting"]}

    @mcp.tool()
    def resolve_verify_deliverable_3layer(
        layer: Literal["structure", "reopen", "deliverable"], snapshot: dict | None = None, policy: dict | None = None,
        before: dict | None = None, after: dict | None = None, media_path: str | None = None,
        profile: str | dict | None = None, color_contract: dict | None = None, roi_output: str | None = None,
    ) -> dict:
        """Run one independent project-structure, native reopen snapshot or physical deliverable check."""
        return verify_three_layers(layer, snapshot, policy, before, after, media_path, profile, color_contract, roi_output)

    @mcp.tool()
    def resolve_daemon_control(
        action: Literal["health", "vram", "get_job", "claim_job"] = "health",
        operation_key: str | None = None, ensure_running: bool = False, dry_run: bool = False,
    ) -> dict:
        """Query creative daemon, VRAM or keyed job status, or claim a ledger probe."""
        return daemon_control(action, operation_key, ensure_running, dry_run)
