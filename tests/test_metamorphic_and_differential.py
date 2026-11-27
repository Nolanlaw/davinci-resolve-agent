"""Metamorphic properties and independent calibration of the physical delivery verifier."""

from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from xml.etree import ElementTree as ET

import numpy as np
from PIL import Image, ImageCms
import tifffile


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "mcp")]
from core.color_pipeline_contract import ColorPipelineContract
from core.verify_engine import verify_deliverable_physical
from resolve_drx_tiered import CODEC, NODE, resolve_drx_grade_tiered
from resolve_pro_212 import build_fusion_plan
from workflows.lightroom.xmp_sidecar import inspect_sidecar, patch_copy


FFMPEG_DIR = Path("${CREATIVE_FFMPEG_DIR}")
FFMPEG = os.environ.get("FFMPEG_BIN") or str(FFMPEG_DIR / "ffmpeg.exe")
FFPROBE = os.environ.get("FFPROBE_BIN") or str(FFMPEG_DIR / "ffprobe.exe")
SIZE = (192, 108)
FPS = 12
DURATION = 2
COLOR = {
    "reference_domain": "display_referred", "primaries": "bt709", "white_point": "d65",
    "transfer_function": "bt709", "matrix_coefficients": "bt709", "code_range": "legal",
    "bit_depth": 8, "chroma_subsampling": "4:2:0", "alpha_mode": "none",
    "icc_profile_sha256": None, "ocio_config_sha256": None, "input_transform": None,
    "output_transform": None, "luts": [],
}
XMP = b"""<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
           xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/" xmlns:foreign="urn:phase4:foreign">
  <rdf:RDF>
    <rdf:Description crs:ProcessVersion="15.4" crs:Exposure2012="0.30" crs:Contrast2012="12">
      <crs:Look><rdf:Description crs:Name="Portrait &amp; Neutral" crs:UUID="profile-42">
        <crs:Amount>1.0</crs:Amount><foreign:Preserved>profile data</foreign:Preserved>
      </rdf:Description></crs:Look>
      <crs:ToneCurvePV2012><rdf:Seq><rdf:li>0, 0</rdf:li><rdf:li>255, 255</rdf:li></rdf:Seq></crs:ToneCurvePV2012>
    </rdf:Description>
  </rdf:RDF>
</x:xmpmeta>"""


def run(argv, *, data=None, code=0):
    child = subprocess.run([str(arg) for arg in argv], input=data, capture_output=True,
                           cwd=ROOT, timeout=60, check=False)
    if child.returncode != code:
        raise AssertionError(f"{argv!r} exited {child.returncode}, expected {code}\n"
                             f"{child.stderr.decode('utf-8', errors='replace')}\n"
                             f"{child.stdout[:1000]!r}")
    return child


class RoundTripAndOrderTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="phase4-roundtrip-")
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)

    def test_xmp_namespaces_nested_values_and_acr_order_and_idempotence(self):
        source = self.folder / "original.xmp"
        original_acr = bytes(range(256)) * 23 + b"\0\xff\xfe\0"
        source.write_bytes(XMP)
        source.with_suffix(".acr").write_bytes(original_acr)
        before = inspect_sidecar(source, require_acr=True)
        updates = {"crs:Exposure2012": 0.7, "crs:Contrast2012": -9}
        left, right, repeated = (self.folder / f"{name}.xmp" for name in ("left", "right", "repeat"))
        patch_copy(source, left, updates, require_acr=True)
        patch_copy(source, right, dict(reversed(list(updates.items()))), require_acr=True)
        patch_copy(left, repeated, updates, require_acr=True)
        namespaces = {"crs": "http://ns.adobe.com/camera-raw-settings/1.0/"}
        original = ET.fromstring(XMP)
        canonical = ET.canonicalize(from_file=left, strip_text=True)
        for path in (left, right, repeated):
            with self.subTest(path=path.name):
                after = inspect_sidecar(path, require_acr=True)
                self.assertEqual(after["namespaces"], before["namespaces"])
                self.assertEqual(after["process_versions"], before["process_versions"])
                self.assertEqual(after["camera_raw"], [{"ProcessVersion": "15.4", "Exposure2012": "0.7",
                                                       "Contrast2012": "-9"}])
                for tag in ("Look", "ToneCurvePV2012"):
                    self.assertEqual(ET.tostring(ET.parse(path).find(f".//crs:{tag}", namespaces)),
                                     ET.tostring(original.find(f".//crs:{tag}", namespaces)))
                self.assertEqual(path.with_suffix(".acr").read_bytes(), original_acr)
                self.assertEqual(after["acr_companions"][0]["sha256"], sha256(original_acr).hexdigest())
                self.assertEqual(ET.canonicalize(from_file=path, strip_text=True), canonical)
        self.assertEqual(source.read_bytes(), XMP)
        self.assertEqual(source.with_suffix(".acr").read_bytes(), original_acr)
        with self.assertRaises(FileExistsError):
            patch_copy(source, source, updates)

    def test_contract_key_order_preserves_production_canonical_digest(self):
        contracts = [ColorPipelineContract(value).value for value in
                     (COLOR, dict(reversed(list(COLOR.items()))))]
        self.assertEqual(contracts[0], contracts[1])
        hashes = json.loads(run([NODE, "--input-type=module", "--eval", """
import { readFileSync } from 'node:fs';
import { ColorPipelineContract } from './scripts/core/color-pipeline-contract.mjs';
console.log(JSON.stringify(JSON.parse(readFileSync(0, 'utf8')).map(value => new ColorPipelineContract(value).sha256)));
"""], data=json.dumps(contracts).encode()).stdout)
        reference = sha256(json.dumps(COLOR, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(hashes, [reference, reference])

    def test_tier_one_drx_decode_reencode_and_source_guard(self):
        grade = {"saturation": 63, "lift": {"r": 0.0375, "g": -0.0125}, "gain": {"master": 1.12}}
        reordered = {"gain": grade["gain"], "lift": {"g": -0.0125, "r": 0.0375}, "saturation": 63}
        source, copy, recoded = (self.folder / f"{name}.drx" for name in ("original", "copy", "recoded"))
        first = resolve_drx_grade_tiered(grade, dry_run=False, output_drx_path=str(source))
        self.assertTrue(first["ok"], first)
        original = source.read_bytes()
        denied = resolve_drx_grade_tiered(grade, False, output_drx_path=str(source), source_drx_path=str(source))
        self.assertEqual(denied["code"], "OUTPUT_ALIASES_SOURCE")
        second = resolve_drx_grade_tiered(reordered, False, output_drx_path=str(copy), source_drx_path=str(source))
        self.assertTrue(second["ok"], second)
        self.assertEqual(first["tier_audit"], second["tier_audit"])
        self.assertEqual(first["tier_audit"], {"live_verified": ["gain", "lift", "saturation"],
                                              "codec_roundtrip": [], "registry_candidate": []})
        self.assertEqual(first["sha256"], sha256(original).hexdigest())
        self.assertEqual(resolve_drx_grade_tiered(grade, False, output_drx_path=str(copy))["code"], "OUTPUT_EXISTS")
        graphs = json.loads(run([NODE, "--input-type=module", "--eval", """
import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
const [codec, original, copy, output] = process.argv.slice(1);
const { default: parser } = await import(pathToFileURL(join(codec, 'drx-parser.js')));
const { default: generator } = await import(pathToFileURL(join(codec, 'drx-generator.js')));
const read = file => parser.parseDRXContent(readFileSync(file, 'utf8'));
const decoded = await read(original);
const { label, width, height } = decoded;
const params = decoded.nodes[0].params;
// The codec parses saturation as its wire multiplier and encodes it in Resolve UI units.
const grade = { ...params, saturation: params.saturation * 50 };
writeFileSync(output, await generator.generateDRX(grade, { label, width, height }), { flag: 'wx' });
const graph = ({ width, height, nodes, connections }) => ({
  width, height, nodes: nodes.map(({ index, label, enabled, xPos, yPos, params, correctors }) => ({
    index, label, enabled, xPos, yPos, params,
    correctors: correctors.map(({ type, parameters }) => ({
      type, parameters: parameters.map(({ id, value }) => [id, value]).sort(([a], [b]) => a - b),
    })),
  })),
  // Topology is defined by node indices. Generated IDs may be fresh.
  connections: connections.map(edge => Object.fromEntries(Object.entries(edge).map(([key, value]) =>
    [key, nodes.some(node => node.id === value) ? nodes.findIndex(node => node.id === value) : value]))),
});
console.log(JSON.stringify([graph(decoded), graph(await read(copy)), graph(await read(output))]));
""", CODEC, source, copy, recoded]).stdout)
        self.assertEqual(len(graphs[0]["nodes"]), 1)
        node = graphs[0]["nodes"][0]["params"]
        self.assertAlmostEqual(node["saturation"], 63 / 50, places=6)
        self.assertAlmostEqual(node["lift"]["r"], 0.0375, places=5)
        self.assertAlmostEqual(node["gain"]["master"], 1.12, places=5)
        self.assertEqual(graphs[0], graphs[1])
        self.assertEqual(graphs[0], graphs[2])
        self.assertEqual(source.read_bytes(), original)

    def test_fusion_setting_is_deterministic_and_escapes_roundtrip(self):
        message = '双引号 "，反斜线 \\\\，换行\n，回车\r，制表\t，边界\x017\x7f'
        nodes = [{"id": "Deliver", "type": "MediaOut"},
                 {"id": "Title", "type": "TextPlus", "inputs": {"StyledText": message}}]
        links = [{"source": "Title", "target": "Deliver", "input": "Input"}]
        first = build_fusion_plan(nodes, links)
        self.assertEqual(first, build_fusion_plan(nodes, links))
        setting = self.folder / "title.setting"
        setting.write_bytes(first["setting"].encode("utf-8"))
        raw = setting.read_text(encoding="utf-8")
        self.assertLess(raw.index("Title = TextPlus"), raw.index("Deliver = MediaOut"))
        self.assertIn('SourceOp = "Title", Source = "Output"', raw)
        body = re.search(r'StyledText = Input \{ Value = "((?:[^"\\]|\\.)*)",', raw)[1]
        # Independent decoder for the quoted-string subset used by Lua 5.1 settings.
        self.assertIsNotNone(re.fullmatch(r'(?:[^"\\\x00-\x1f\x7f]|\\(?:["\\]|[0-9]{3}))*', body))
        decoded = re.sub(r'\\([0-9]{3}|[\\"])',
                         lambda match: chr(int(match[1])) if match[1].isdigit() else match[1], body)
        self.assertEqual(decoded, message)


class ImageOracleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="phase4-image-")
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()

    def write(self, name, samples):
        path = self.folder / (name + ".tif")
        if samples.dtype == np.uint16:
            tifffile.imwrite(path, samples, photometric="rgb", resolution=(300, 240), resolutionunit="INCH",
                             extratags=[(34675, "B", len(self.icc), self.icc, False)])
        else:
            Image.fromarray(samples).save(path, dpi=(300, 240), icc_profile=self.icc)
        return path

    def test_complement_protects_roi_and_one_pixel_leak_is_detected_at_both_depths(self):
        y, x = np.indices((16, 20))
        for depth, dtype in ((8, np.uint8), (16, np.uint16)):
            with self.subTest(depth=depth):
                mask = np.where(x < 9, (x % 5) / 4, 0)[:, :, None]
                complement = 1 - mask
                maximum = np.iinfo(dtype).max
                source = ((np.dstack((x, y, x + y)) * (maximum // 39)) + 3).astype(dtype)
                alternative = (maximum - source).astype(dtype)
                self.assertTrue(np.all(mask + complement == 1.0))
                np.testing.assert_array_equal(source * mask + source * complement, source)
                composited = np.rint(alternative * mask + source * complement).astype(dtype)
                self.assertFalse(np.array_equal(composited[:, :9], source[:, :9]))
                protected = np.s_[3:10, 12:18]
                self.assertEqual(composited[protected].tobytes(), source[protected].tobytes())
                reference = self.write(f"reference-{depth}", source[protected].copy())
                intact = self.write(f"composited-{depth}", composited)
                output = self.folder / f"exported-{depth}.tif"
                policy = {"name": "web-srgb", "roi": [12, 3, 6, 7], "bit_depth": depth,
                          "icc_profile_sha256": sha256(self.icc).hexdigest()}
                verification = verify_deliverable_physical(intact, policy, roi_output=output,
                                                           roi_reference_path=reference)
                self.assertTrue(verification["passed"], verification)
                roi = verification["metrics"]["image"]["roi"]
                self.assertEqual((roi["max_abs_diff"], roi["mean_abs_diff"], roi["changed_pixel_count"]), (0, 0, 0))
                np.testing.assert_array_equal(tifffile.imread(output), source[protected])
                with Image.open(intact) as oracle:
                    metric = verification["metrics"]["image"]
                    self.assertEqual((metric["width"], metric["height"], metric["mode"]), (*oracle.size, oracle.mode))
                    self.assertEqual(metric["bit_depth"], oracle.tag_v2[258][0])
                    for reported, direct in zip(metric["dpi"], oracle.info["dpi"], strict=True):
                        self.assertAlmostEqual(reported, direct, places=5)
                    self.assertEqual(metric["icc_profile_sha256"], sha256(oracle.info["icc_profile"]).hexdigest())
                    self.assertEqual(metric["icc_description"].lower(), "srgb built-in")
                composited[5, 13, 2] -= 1
                leaked = self.write(f"leaked-{depth}", composited)
                verification = verify_deliverable_physical(leaked, policy, roi_reference_path=reference)
                self.assertEqual([issue["code"] for issue in verification["violations"]],
                                 ["ROI_PIXEL_DIFFERENCE_EXCEEDED"], verification)
                roi = verification["metrics"]["image"]["roi"]
                self.assertEqual((roi["max_abs_diff"], roi["changed_pixel_count"]), (1, 1))
                self.assertAlmostEqual(roi["mean_abs_diff"], 1 / (6 * 7 * 3), places=12)
                self.assertTrue(verify_deliverable_physical(
                    leaked, policy, roi_reference_path=reference, roi_max_abs_diff=1)["passed"])
                with self.subTest(cli=True):
                    policy_path = self.folder / f"policy-{depth}.json"
                    policy_path.write_text(json.dumps(policy), encoding="utf-8")
                    child = run([sys.executable, "-B", SCRIPTS / "core/verify_engine.py", "deliverable",
                                 leaked, "--profile", policy_path, "--roi-reference-path", reference], code=1)
                    self.assertTrue(child.stdout, child.stderr.decode("utf-8", errors="replace"))
                    self.assertEqual(json.loads(child.stdout)["metrics"]["image"]["roi"], roi)


class VideoOracleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        version = run([FFMPEG, "-version"]).stdout.splitlines()[0].decode()
        if not version.startswith("ffmpeg version 9.0.2"):
            raise AssertionError(f"Phase 4 needs the pinned FFmpeg 9.0.2 runtime: {version}")
        directory = tempfile.TemporaryDirectory(prefix="phase4-ffmpeg-")
        cls.addClassCleanup(directory.cleanup)
        cls.folder = Path(directory.name)

    def ffmpeg(self, *args, level="error"):
        return run([FFMPEG, "-hide_banner", "-nostdin", "-v", level, *args])

    def generate(self, name, gain, grayscale=None, anomalies=False):
        path = self.folder / f"{name}.mp4"
        size = f"{SIZE[0]}x{SIZE[1]}"
        source = f"testsrc2=size={size}" if grayscale is None else f"color=c=0x{grayscale:02x}{grayscale:02x}{grayscale:02x}:s={size}"
        command = ["-f", "lavfi", "-i", f"{source}:r={FPS}:d={DURATION}",
                   "-f", "lavfi", "-i", f"sine=frequency=997:sample_rate=48000:duration={DURATION}"]
        if anomalies:
            command += ["-f", "lavfi", "-i", f"smptebars=size={size}:rate={FPS}:duration={DURATION}",
                        "-filter_complex", "[0:v]drawbox=color=black:t=fill:enable='eq(n,3)'[base];"
                        "[base][2:v]overlay=enable='eq(n,7)'[mixed]", "-map", "[mixed]", "-map", "1:a"]
        else:
            command += ["-map", "0:v", "-map", "1:a"]
        audio_codec = ["-c:a", "aac", "-b:a", "192k"] if anomalies else ["-c:a", "alac"]
        self.ffmpeg(*command, "-af", f"volume={gain}dB", "-c:v", "libx264", "-threads:v", "1", "-crf", "14",
                    "-pix_fmt", "yuv420p", "-color_range", "tv", "-color_primaries", "bt709", "-colorspace", "bt709",
                    "-color_trc", "bt709", "-x264-params", "colorprim=bt709:transfer=bt709:colormatrix=bt709",
                    *audio_codec, path)
        return path

    def verify(self, path, **policy):
        return verify_deliverable_physical(
            path, {"name": "broadcast-rec709", "require_audio": True, **policy}, COLOR,
            ffmpeg_bin=FFMPEG, ffprobe_bin=FFPROBE)

    def decoded(self, *input_args):
        raw = self.ffmpeg(*input_args, "-map", "0:v:0", "-an", "-c:v", "rawvideo", "-pix_fmt", "rgb24",
                          "-threads:v", "1", "-f", "rawvideo", "-").stdout
        return np.frombuffer(raw, np.uint8).reshape((-1, SIZE[1], SIZE[0], 3))

    def test_luma_loudness_true_peak_are_strictly_monotonic(self):
        points = []
        for gray, gain in zip((42, 105, 190), (-18, -12, -6), strict=True):
            report = self.verify(self.generate(f"gray-{gray}", gain, grayscale=gray))
            self.assertTrue(report["passed"], report)
            metrics = report["metrics"]
            audio = metrics["audio"][0]
            measurement = (metrics["scan"]["mean_luma"], audio["integrated_lufs"], audio["true_peak_dbtp"])
            self.assertAlmostEqual(measurement[0], gray / 255, delta=5 / 255)
            points.append(measurement)
        for values in zip(*points, strict=True):
            self.assertTrue(all(a < b for a, b in zip(values, values[1:])), values)
        for position in (1, 2):
            np.testing.assert_allclose(np.diff([p[position] for p in points]), [6, 6], atol=0.3, rtol=0)
        print(f"Monotonic (normalized luma, LUFS, dBTP): {points}")

    def test_ffprobe_decoded_frames_and_loudnorm_calibrate_drc(self):
        video = self.generate("differential", -12, anomalies=True)
        receipt = self.verify(video)
        metrics = receipt["metrics"]
        info = json.loads(run([FFPROBE, "-v", "error", "-count_frames", "-show_streams",
                               "-show_format", "-of", "json", video]).stdout)
        stream = next(stream for stream in info["streams"] if stream["codec_type"] == "video")
        for key in ("width", "height", "pix_fmt", "color_primaries", "color_transfer", "color_space", "color_range"):
            self.assertEqual(metrics["video"][key], stream[key])
        self.assertEqual(metrics["video"]["fps"], float(Fraction(stream["avg_frame_rate"])))
        self.assertEqual(metrics["video"]["bit_depth"], int(stream["bits_per_raw_sample"]))
        self.assertAlmostEqual(metrics["duration_s"], float(info["format"]["duration"]), places=6)
        frames = self.decoded("-i", video)
        self.assertEqual(len(frames), int(stream["nb_read_frames"]))
        self.assertEqual(metrics["scan"]["frames_checked"], len(frames))
        luma_reference = np.average(frames.mean(axis=(0, 1, 2)), weights=[0.2126, 0.7152, 0.0722]) / 255
        self.assertAlmostEqual(metrics["scan"]["mean_luma"], luma_reference, delta=0.003)
        black = np.flatnonzero(frames.max(axis=(1, 2, 3)) <= 8).tolist()
        bars_pattern = self.decoded("-f", "lavfi", "-i", f"smptebars=size=192x108:rate={FPS}:duration=0.08")[0]
        error = np.abs(frames.astype(np.int16) - bars_pattern.astype(np.int16)).mean(axis=(1, 2, 3))
        bars = np.flatnonzero(error < 3).tolist()
        self.assertEqual(black, [3])
        self.assertEqual(bars, [7])
        self.assertEqual([(item["code"], item["frame"]) for item in receipt["violations"]],
                         [("UNEXPECTED_BLACK_FRAME", black[0]), ("COLOR_BARS_FRAME", bars[0])], receipt)
        intentional = self.verify(video, allowed_intentional_black_ranges=[{"start_frame": 3, "end_frame": 4}])
        self.assertEqual(intentional["metrics"]["scan"]["anomaly_counts"], {"COLOR_BARS_FRAME": 1})
        audio = metrics["audio"][0]
        log = self.ffmpeg("-i", video, "-map", "0:a:0", "-af",
                          "loudnorm=I=-24:TP=-2:LRA=7:print_format=json", "-f", "null", "-", level="info")
        reference = json.loads(re.findall(rb'\{\s*"input_i"\s*:[^}]+\}', log.stderr)[-1])
        self.assertAlmostEqual(audio["integrated_lufs"], float(reference["input_i"]), delta=0.12)
        self.assertAlmostEqual(audio["true_peak_dbtp"], float(reference["input_tp"]), delta=0.12)
        self.assertAlmostEqual(audio["lra_lu"], float(reference["input_lra"]), delta=0.12)
        print(f"Differential luma {metrics['scan']['mean_luma']:.6f}/{luma_reference:.6f}, "
              f"LUFS {audio['integrated_lufs']}/{reference['input_i']}, "
              f"dBTP {audio['true_peak_dbtp']}/{reference['input_tp']}, black={black}, bars={bars}")


if __name__ == "__main__":
    unittest.main()
