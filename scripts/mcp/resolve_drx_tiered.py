"""Audit the local DRX write surface and create new files with the pinned codec."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess

if __package__ == "scripts.mcp":
    from scripts.core.color_pipeline_contract import validate_color_pipeline_contract
else:
    from core.color_pipeline_contract import validate_color_pipeline_contract


ROOT = Path(__file__).resolve().parents[2]
CODEC = ROOT / "upstream/resolve/resolve-advanced/vendor/drx-codec"
CALIBRATION = "upstream/resolve/resolve-advanced/vendor/drx-parameters/CALIBRATION-STATUS.md"
NODE = os.environ.get("NODE_BIN", "node")
LIVE, ROUNDTRIP, EXPERIMENTAL = "live_verified", "codec_roundtrip", "registry_candidate"
WINDOW_TYPES = {"circle": 1, "linear": 2, "polygon": 3, "curve": 4, "gradient": 5}
WINDOW_NAMES = {value: key for key, value in WINDOW_TYPES.items()}
SCALARS = frozenset("""
    saturation contrast pivot temperature tint midtoneDetail colorBoost softClipHigh softClipLow
    softClipHighSoft softClipLowSoft contrastLowRange contrastHighRange blackOffset highlights
    shadows lumMixSlider hueRotate
""".split())
WHEELS = {"lift": "r g b master", "gamma": "r g b master", "gain": "r g b master",
          "offset": "r g b", "logShadow": "r g b", "logMid": "r g b", "logHigh": "r g b",
          "rgbMixer": "rr rg rb gr gg gb br bg bb"}
LUMA = "lumLow lumHigh lumLowSoft lumHighSoft"
QUALIFIERS = {
    "qualifier": f"hueCenter hueWidth hueSymmetry hueSoft satLow satHigh satLowSoft satHighSoft {LUMA}",
    "rgbQualifier": "rLow rHigh rLowSoft rHighSoft gLow gHigh gLowSoft gHighSoft bLow bHigh bLowSoft bHighSoft",
    "lumaQualifier": LUMA,
}
HDR_ZONES = frozenset("hdrBlack hdrDark hdrShadow hdrLight hdrHighlight hdrSpecular hdrGlobal".split())
HDR_FIELDS = "exposure saturation colorBalanceX colorBalanceY hueSat hueAngle falloff"
HSL_CURVES = frozenset("satVsSat hueVsHue hueVsSat hueVsLum lumVsSat satVsLum".split())
MATTE = "denoise blackClip whiteClip inOutRatio cleanBlack cleanWhite morphRadius preFilter postFilter shadow midtone highlight"
SLICE = "density densityDepth sat satBalance satDepth hue"

# Read the encoded output back before publication. stdout belongs solely to the DRX body.
ENCODE = """
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { join } from 'node:path';
const root = process.argv[1];
const { default: codec } = await import(pathToFileURL(join(root, 'drx-generator.js')));
const { default: parser } = await import(pathToFileURL(join(root, 'drx-parser.js')));
const grade = JSON.parse(readFileSync(0, 'utf8'));
const xml = await codec.generateDRX(grade);
const decoded = await parser.parseDRXContent(xml);
if (decoded.nodes.length !== 1 || !decoded.nodes.some(node => node.correctors?.length || node.ofxTools?.length)) {
  throw new Error('The requested grade did not produce a readable DRX correction');
}
process.stdout.write(xml);
"""


def invalid(code, message, **detail):
    return {"ok": False, "code": code, "error": message, **detail}


def number_map(value, keys):
    if (not isinstance(value, dict) or not value or not value.keys() <= keys or
            any(type(v) not in (int, float) or not -3.4e38 <= v <= 3.4e38 for v in value.values())):
        raise ValueError("Expect nonempty typed numeric fields: " + ", ".join(sorted(keys)))
    return dict(value)


def coordinate_points(value, *, minimum, increasing=False):
    if not isinstance(value, list) or not minimum <= len(value) <= 256:
        raise ValueError(f"Expected {minimum} to 256 coordinate points")
    points = [number_map(point, {"x", "y"}) for point in value]
    if any(point.keys() != {"x", "y"} for point in points):
        raise ValueError("Each point requires both x and y")
    if increasing and (any(not 0 <= p["x"] <= 1 or not 0 <= p["y"] <= 1 for p in points) or
                       any(a["x"] >= b["x"] for a, b in zip(points, points[1:]))):
        raise ValueError("Custom curve points must be in [0,1] with increasing x")
    return points


def normalize_window(value):
    if not isinstance(value, dict) or ("shape" in value) == ("type" in value):
        raise ValueError("Supply one window shape or numeric type")
    params = dict(value)
    if "shape" in params:
        shape = params.pop("shape")
        kind = WINDOW_TYPES.get(shape) if isinstance(shape, str) else None
    else:
        kind = params.pop("type")
    if type(kind) is not int or kind not in WINDOW_NAMES:
        raise ValueError("Use circle, linear, gradient, polygon or curve")
    polygon = kind in (3, 4)
    vertices = params.pop("vertices", None)
    if ("vertices" in value) != polygon:
        raise ValueError("Polygon and curve windows require vertices")
    if "softness" in params:
        if "soft1" in params:
            raise ValueError("Supply one of softness and soft1")
        params["soft1"] = params.pop("softness")
    fields = "rotate size aspect pan tilt opacity soft1 soft2" if kind != 5 else "rotate pan tilt opacity soft1"
    result = {"type": kind, **(number_map(params, set(fields.split())) if params else {"soft1": 0})}
    if polygon:
        result["vertices"] = coordinate_points(vertices, minimum=3)
    tier = EXPERIMENTAL if polygon else ROUNDTRIP if kind in (2, 5) else LIVE
    return result, tier, "window." + WINDOW_NAMES[kind]


def normalize_warper(value):
    if not isinstance(value, dict) or not value.keys() <= {"pins", "configA", "configB", "mode"}:
        raise ValueError("Color Warper accepts R21 chroma pin data")
    if value.get("mode", "chroma") != "chroma":
        raise ValueError("Only R21 chroma pins are calibrated for encoding")
    pins = value.get("pins")
    if not isinstance(pins, list) or not 1 <= len(pins) <= 256:
        raise ValueError("Supply 1 to 256 R21 chroma pins")
    required = {"srcX", "srcY", "dstX", "dstY"}
    normalized = []
    for pin in pins:
        data = number_map(pin, required | {"id", "chromaRange", "exposure", "tonalLow", "tonalHigh", "tonalPivot"})
        if not required <= data.keys():
            raise ValueError("Pins require srcX, srcY, dstX and dstY")
        normalized.append(data)
    for key in ("configA", "configB"):
        if key in value and (type(value[key]) is not int or not 0 <= value[key] <= 65535):
            raise ValueError(f"{key} must be a nonnegative 16-bit integer")
    return {**{key: value[key] for key in ("configA", "configB") if key in value}, "pins": normalized}


def normalize_ofx(value):
    if not isinstance(value, dict) or value.keys() != {"pluginId", "params"}:
        raise ValueError("OFX requires pluginId and params")
    plugin_id, params = value["pluginId"], value["params"]
    if not isinstance(plugin_id, str) or not re.fullmatch(r"com\.blackmagicdesign\.resolvefx\.[A-Za-z0-9_.-]{1,120}", plugin_id):
        raise ValueError("Use a Blackmagic ResolveFX plugin identifier")
    if not isinstance(params, dict) or not 1 <= len(params) <= 128:
        raise ValueError("Supply 1 to 128 OFX parameters")
    for key, item in params.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_ .-]{1,120}", key):
            raise ValueError("Invalid OFX parameter name")
        if type(item) in (int, float) and -3.4e38 <= item <= 3.4e38:
            continue
        if not isinstance(item, str) or not 1 <= len(item) <= 256 or re.search(r"[\x00-\x1f]", item):
            raise ValueError("OFX parameters must be finite numbers or enum strings")
    return {"pluginId": plugin_id, "params": dict(params)}


def audited_grade(grade):
    if not isinstance(grade, dict) or not grade.keys() - {"space", "hslCurveMeta"}:
        raise ValueError("grade must contain at least one correction")
    space = grade.get("space", "ui")
    if space not in ("ui", "drx"):
        raise ValueError("space must be ui or drx")
    if len(grade.keys() & QUALIFIERS.keys()) > 1:
        raise ValueError("The codec writes one qualifier per node")
    result = {"space": space}
    audit = {tier: [] for tier in (LIVE, ROUNDTRIP, EXPERIMENTAL)}
    for key, value in grade.items():
        tier, control = LIVE, key
        if key == "space":
            continue
        if key in SCALARS:
            normalized = number_map({key: value}, {key})[key]
        elif key in WHEELS or key in QUALIFIERS or key in HDR_ZONES or key in ("colorSlice", "matteFinesse"):
            fields = {**WHEELS, **QUALIFIERS, "colorSlice": SLICE, "matteFinesse": MATTE}
            normalized = number_map(value, set(fields.get(key, HDR_FIELDS).split()))
            if key in ("lumaQualifier", "matteFinesse"):
                tier = ROUNDTRIP
            if key in QUALIFIERS:
                for component in ("sat", "lum", "r", "g", "b"):
                    low, high = normalized.get(component + "Low"), normalized.get(component + "High")
                    if low is not None and high is not None and low > high:
                        raise ValueError(f"{key} {component} low exceeds high")
        elif key in ("customCurves", "hslCurves"):
            allowed = {"y", "r", "g", "b"} if key == "customCurves" else HSL_CURVES
            if not isinstance(value, dict) or not value or not value.keys() <= allowed:
                raise ValueError(f"Invalid {key} channels")
            normalized = {name: coordinate_points(points, minimum=2, increasing=key == "customCurves")
                          for name, points in value.items()}
        elif key == "hslCurveMeta":
            curves = grade.get("hslCurves")
            if not isinstance(curves, dict):
                raise ValueError("hslCurveMeta requires hslCurves")
            normalized = number_map(value, curves.keys() & HSL_CURVES)
            if any(type(v) is not int or not 0 <= v <= 65535 for v in normalized.values()):
                raise ValueError("hslCurveMeta requires nonnegative 16-bit integers")
        elif key == "window":
            normalized, tier, control = normalize_window(value)
        elif key == "colorWarper":
            normalized, tier = normalize_warper(value), ROUNDTRIP
        elif key == "ofx":
            normalized, tier = normalize_ofx(value), EXPERIMENTAL
        else:
            raise ValueError(f"Unsupported DRX control: {key}")
        result[key] = normalized
        audit[tier].append(control)
    return result, {tier: sorted(controls) for tier, controls in audit.items()}


def drx_path(value):
    p = Path(value)
    if (p.suffix.lower() != ".drx" or not p.is_absolute() or ".." in p.parts or
            (os.name == "nt" and (p.drive.startswith("\\\\") and p.drive[2:3] in (".", "?") or
                                    any(":" in part or part.endswith((" ", ".")) or
                                        Path(part).is_reserved() for part in p.parts[1:])))):
        raise ValueError("Use an ordinary absolute .drx file path")
    return p


def resolve_drx_grade_tiered(
    grade: dict, dry_run: bool = True, allow_experimental: bool = False,
    output_drx_path: str | None = None, source_drx_path: str | None = None,
    color_contract: dict | None = None,
) -> dict:
    """Validate one node, report the DRX evidence tiers and optionally encode a new DRX."""
    if type(dry_run) is not bool or type(allow_experimental) is not bool:
        return invalid("INVALID_DRX_INPUT", "dry_run and allow_experimental must be booleans")
    try:
        normalized, audit = audited_grade(grade)
        warnings = []
        if audit[ROUNDTRIP]:
            warnings.append("Reopen in Resolve and confirm the requested palette controls and render.")
        if "colorWarper" in normalized:
            warnings.append("Color Warper pins require the Resolve 21 wire format.")
        if HSL_CURVES & {"hueVsHue", "hueVsSat", "hueVsLum"} & normalized.get("hslCurves", {}).keys():
            warnings.append("Hue-axis curves require canonical control cage geometry. Reopen on a scratch project.")
        status = {"dry_run": dry_run, "tier_audit": audit, "calibration_source": CALIBRATION,
                  "reopen_verification_required": bool(audit[ROUNDTRIP] or audit[EXPERIMENTAL]),
                  "warnings": warnings}
        if audit[EXPERIMENTAL]:
            if not allow_experimental:
                return invalid("EXPERIMENTAL_DRX_BLOCKED", "Registry candidates require allow_experimental=True", **status)
            warnings.append("High risk: reopen only on a scratch project and verify the affected controls and render.")
        if color_contract is not None:
            report = validate_color_pipeline_contract(color_contract)
            if not report["passed"]:
                return invalid(report["violations"][0]["code"], "Color contract validation failed", color_validation=report)
            status["color_validation"] = report
        source = drx_path(source_drx_path) if source_drx_path is not None else None
        if source is not None and not source.is_file():
            raise ValueError("source_drx_path must name an existing file")
        output = drx_path(output_drx_path) if output_drx_path is not None else None
        if output is not None:
            if source and (source.resolve() == output.resolve() or
                           (output.exists() and source.samefile(output))):
                return invalid("OUTPUT_ALIASES_SOURCE", "Output resolves to the protected DRX")
            if os.path.lexists(output):
                return invalid("OUTPUT_EXISTS", "Output already exists")
        if dry_run:
            return {"ok": True, **status, "grade": normalized}
        if output is None:
            raise ValueError("output_drx_path is required when dry_run is false")
        data = json.dumps(normalized, ensure_ascii=False, allow_nan=False).encode("utf-8")
        child = subprocess.run([NODE, "--input-type=module", "--eval", ENCODE, str(CODEC)], input=data,
                               capture_output=True, cwd=ROOT, timeout=45, check=False,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if child.returncode != 0:
            return invalid("DRX_CODEC_FAILED", child.stderr.decode("utf-8", errors="replace").strip(), **status)
        with output.open("xb") as stream:
            stream.write(child.stdout)
        return {"ok": True, **status, "output_drx_path": str(output), "codec_roundtrip_passed": True,
                "sha256": sha256(child.stdout).hexdigest(), "bytes": len(child.stdout)}
    except FileExistsError:
        return invalid("OUTPUT_EXISTS", "Output already exists")
    except (TypeError, ValueError, OSError, subprocess.TimeoutExpired) as error:
        return invalid("INVALID_DRX_INPUT", str(error))
