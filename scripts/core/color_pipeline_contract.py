"""Color contract v1. The schema and CICP/profile tables live in the JS sibling."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re


def _read_spec():
    module = Path(__file__).with_name("color-pipeline-contract.mjs").read_text(encoding="utf-8")
    start = "const CONTRACT_SPEC = JSON.parse(String.raw" + chr(96) + "\n"
    _, found, body = module.partition(start)
    if not found:
        raise RuntimeError("Shared ColorPipelineContract schema was not found")
    content, found, _ = body.partition("\n" + chr(96) + ");")
    if not found:
        raise RuntimeError("Shared ColorPipelineContract schema was not terminated")
    return json.loads(content)


_SPEC = _read_spec()
COLOR_PIPELINE_SCHEMA = _SPEC["schema"]
DELIVERY_PROFILES = _SPEC["profiles"]
_SCALAR_TYPES = {"object": dict, "array": list, "string": str, "null": type(None)}
_UNSPECIFIED = {"", "unknown", "unspecified", "reserved", "n/a"}
_DATA_LINE = re.compile(r"^\s*[+-]?(?:[0-9]|\.[0-9])")
_CUBE_SPACE = re.compile(
    r"^\s*#?\s*@?(INPUT|OUTPUT)[_\s-]+(?:COLOR[_\s-]*)?SPACE(?:\s*[:=]\s*|\s+)(.*?)\s*$", re.I)
_UNDECLARED_SPACE = re.compile(r"unknown(?:[ _-]space)?|unspecified|n/a|none", re.I)


def _report(violations):
    return {"passed": not violations, "violations": violations, "warnings": []}


def _issue(code, path, **details):
    return {"code": code, "path": path, **details}


def _check_schema(value, schema, path, violations):
    if "$ref" in schema:
        schema = COLOR_PIPELINE_SCHEMA["$defs"][schema["$ref"].rsplit("/", 1)[1]]
    allowed = schema.get("enum")
    if allowed is not None and (isinstance(value, bool) or value not in allowed):
        violations.append(_issue("SCHEMA_ENUM", path, expected=allowed))
    kind = schema.get("type")
    if kind and not any(isinstance(value, _SCALAR_TYPES[name])
                        for name in (kind if isinstance(kind, list) else [kind])):
        violations.append(_issue("SCHEMA_TYPE", path, expected=kind))
        return
    if isinstance(value, str):
        if schema.get("minLength") and not value.strip():
            violations.append(_issue("SCHEMA_EMPTY", path))
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            violations.append(_issue("SCHEMA_PATTERN", path))
    elif isinstance(value, dict) and "properties" in schema:
        for key in schema.get("required", ()):
            if key not in value:
                violations.append(_issue("SCHEMA_REQUIRED", f"{path}.{key}"))
        for key, child in value.items():
            field = f"{path}.{key}"
            if key in schema["properties"]:
                _check_schema(child, schema["properties"][key], field, violations)
            elif schema.get("additionalProperties") is False:
                violations.append(_issue("SCHEMA_UNKNOWN_FIELD", field))
    elif isinstance(value, list) and "items" in schema:
        for index, child in enumerate(value):
            _check_schema(child, schema["items"], f"{path}[{index}]", violations)


def _normalized(field, value, *, cicp=False):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return value
    text = str(value).strip().lower()
    codes = _SPEC["cicp"].get(field)
    if cicp and codes and re.fullmatch(r"[0-9]+", text):
        return codes.get(text)
    return _SPEC["aliases"].get(field, {}).get(text, text)


def _space(value):
    return value.strip().lower()


def inspect_cube_lut(path):
    data = Path(path).read_bytes()
    metadata = {"input_space": None, "output_space": None}
    conflicts = set()
    header = data[:65536].decode("utf-8-sig", errors="replace")
    for line in re.split(r"\r?\n", header):
        if _DATA_LINE.match(line):
            break
        match = _CUBE_SPACE.match(line)
        if not match:
            continue
        key = f"{match[1].lower()}_space"
        value = match[2].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1].strip()
        if not value or _UNDECLARED_SPACE.fullmatch(value):
            continue
        if metadata[key] and _space(metadata[key]) != _space(value):
            conflicts.add(key)
        metadata[key] = value
    for key in conflicts:
        metadata[key] = None
    status = "ANNOTATED" if all(metadata.values()) else "UNKNOWN_SPACE"
    return {"status": status, **metadata, "sha256": sha256(data).hexdigest()}


def _check_relationships(contract, violations):
    primaries = _normalized("primaries", contract["primaries"])
    transfer = _normalized("transfer_function", contract["transfer_function"])
    matrix = _normalized("matrix_coefficients", contract["matrix_coefficients"])
    white = _normalized("white_point", contract["white_point"])
    hdr = transfer in ("pq", "hlg")
    matrix_is_2020 = matrix in ("bt2020nc", "bt2020c", "ictcp")
    if ((matrix == "bt709" and primaries != "bt709") or (matrix_is_2020 and primaries != "bt2020")
            or (primaries == "bt2020" and not matrix_is_2020 and matrix != "rgb")
            or (primaries == "bt709" and matrix not in ("rgb", "bt709"))
            or (primaries == "bt2020" and transfer in ("bt709", "srgb"))
            or (primaries == "bt709" and (hdr or transfer in ("bt2020-10", "bt2020-12")))
            or (hdr and matrix != "rgb" and not matrix_is_2020) or (matrix == "ictcp" and not hdr)
            or ((matrix == "rgb") != (contract["chroma_subsampling"] == "rgb"))
            or (matrix == "cmyk" and (transfer != "icc" or primaries != "icc" or not contract["icc_profile_sha256"]))):
        violations.append(_issue("COLOR_ENCODING_MISMATCH", "$", primaries=primaries,
                                 transfer_function=transfer, matrix_coefficients=matrix))
    expected_white = _SPEC["white_points"].get(primaries)
    if expected_white and white != expected_white:
        violations.append(_issue("WHITE_POINT_MISMATCH", "$.white_point", expected=expected_white, actual=white))
    if hdr and contract["bit_depth"] < 10:
        violations.append(_issue("HDR_BIT_DEPTH_INSUFFICIENT", "$.bit_depth",
                                 expected_min=10, actual=contract["bit_depth"]))


def validate_color_pipeline_contract(contract, *, base_dir=None, check_lut_files=True):
    violations = []
    _check_schema(contract, COLOR_PIPELINE_SCHEMA, "$", violations)
    if violations:
        return _report(violations)
    _check_relationships(contract, violations)
    if check_lut_files:
        base = Path.cwd() if base_dir is None else Path(base_dir)
        for index, lut in enumerate(contract["luts"]):
            path = f"$.luts[{index}]"
            file = base / lut["path"]
            is_cube = file.suffix.lower() == ".cube"
            try:
                metadata = inspect_cube_lut(file) if is_cube else {
                    "sha256": sha256(file.read_bytes()).hexdigest()}
            except (OSError, ValueError):
                violations.append(_issue("LUT_UNREADABLE", path, file=lut["path"]))
                continue
            if is_cube and metadata["status"] == "UNKNOWN_SPACE":
                violations.append(_issue("UNANNOTATED_LUT_FORBIDDEN", path, status="UNKNOWN_SPACE", file=lut["path"]))
            elif is_cube and any(_space(metadata[key]) != _space(lut[key])
                                 for key in ("input_space", "output_space")):
                violations.append(_issue("LUT_SPACE_MISMATCH", path, input_space=metadata["input_space"],
                                         output_space=metadata["output_space"]))
            if metadata["sha256"] != lut["sha256"]:
                violations.append(_issue("LUT_HASH_MISMATCH", path, expected=lut["sha256"], actual=metadata["sha256"]))
    return _report(violations)


class ColorContractError(ValueError):
    def __init__(self, report):
        self.report = report
        first = report["violations"][0]
        self.code = first["code"]
        super().__init__(f"{self.code} at {first['path']}")


class ColorPipelineContract:
    def __init__(self, contract, **options):
        validation = validate_color_pipeline_contract(contract, **options)
        if not validation["passed"]:
            raise ColorContractError(validation)
        self._value = deepcopy(contract)

    @property
    def value(self):
        return deepcopy(self._value)

    validate = staticmethod(validate_color_pipeline_contract)


def verify_delivery_profile(source, target, profile_name, *, authorization=None, **options):
    violations = []
    for name, actual in (("source", source), ("target", target)):
        for problem in validate_color_pipeline_contract(actual, **options)["violations"]:
            violations.append({**problem, "path": f"$.{name}" + problem["path"][1:]})
    if not isinstance(profile_name, str) or profile_name not in DELIVERY_PROFILES:
        violations.append(_issue("UNKNOWN_DELIVERY_PROFILE", "$.profile"))
    if violations:
        return _report(violations)
    for field, expected in DELIVERY_PROFILES[profile_name].items():
        actual = target[field] if field == "bit_depth" else _normalized(field, target[field])
        if actual not in (expected if isinstance(expected, list) else [expected]):
            violations.append(_issue("DELIVERY_PROFILE_MISMATCH", f"$.target.{field}",
                                     expected=expected, actual=target[field]))
    authorization = authorization if isinstance(authorization, dict) else {}
    reason = authorization.get("reason")
    declared = isinstance(reason, str) and bool(reason.strip())
    if target["bit_depth"] < source["bit_depth"] and not (declared and authorization.get("bit_depth_reduction") is True):
        violations.append(_issue("BIT_DEPTH_DOWNGRADE_FORBIDDEN", "$.target.bit_depth",
                                 source=source["bit_depth"], target=target["bit_depth"]))
    if (_normalized("primaries", target["primaries"]) != _normalized("primaries", source["primaries"])
            and not (declared and authorization.get("gamut_conversion") is True)):
        violations.append(_issue("GAMUT_CONVERSION_UNAUTHORIZED", "$.target.primaries",
                                 source=source["primaries"], target=target["primaries"]))
    return _report(violations)


def pixel_format_depth(fmt):
    if not isinstance(fmt, str):
        return None
    named = (re.fullmatch(r"(?:yuva?j?[0-9]{3}p|gbrap?|gray|nv20)(9|10|12|14|16)(?:le|be)?", fmt, re.I)
             or re.fullmatch(r"p[024](10|12|16)(?:le|be)", fmt, re.I))
    if named:
        return int(named[1])
    if re.fullmatch(r"(?:gbrap?|gray)f32(?:le|be)", fmt, re.I):
        return 32
    if re.fullmatch(r"(?:rgb48|bgr48|rgba64|bgra64|ya16)(?:le|be)", fmt, re.I):
        return 16
    if re.fullmatch(r"(?:yuva?j?[0-9]{3}p|gbrap?|gray8?|ya8|rgb24|bgr24|rgba|bgra|argb|abgr|nv12|nv21|yuyv422|uyvy422)", fmt, re.I):
        return 8
    return None


def verify_deliverable_color_tags(ffprobe_stream, contract):
    validation = validate_color_pipeline_contract(contract, check_lut_files=False)
    if not validation["passed"]:
        return validation
    if not isinstance(ffprobe_stream, dict):
        return _report([_issue("VIDEO_STREAM_MISSING", "$")])
    violations = []
    for target_field, probe_field in _SPEC["ffprobe_fields"].items():
        actual = _normalized(target_field, ffprobe_stream.get(probe_field), cicp=True)
        expected = _normalized(target_field, contract[target_field])
        if actual != expected:
            missing = actual is None or (isinstance(actual, str) and actual in _UNSPECIFIED)
            violations.append(_issue("COLOR_TAG_MISSING" if missing else "COLOR_TAG_MISMATCH",
                                     f"$.{probe_field}", expected=expected, actual=actual))
    raw = None
    for field in ("bits_per_raw_sample", "bits_per_sample"):
        text = str(ffprobe_stream.get(field))
        if re.fullmatch(r"[0-9]+", text) and int(text) > 0:
            raw = int(text)
            break
    pixel_depth = pixel_format_depth(ffprobe_stream.get("pix_fmt"))
    actual = raw if raw is not None else pixel_depth
    if actual != contract["bit_depth"] or (pixel_depth is not None and pixel_depth != actual):
        violations.append(_issue("COLOR_TAG_MISSING" if actual is None else "COLOR_BIT_DEPTH_MISMATCH",
                                 "$.bit_depth", expected=contract["bit_depth"], actual=actual,
                                 pixel_format_depth=pixel_depth))
    return _report(violations)
