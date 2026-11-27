from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.core.color_pipeline_contract import (
    ColorPipelineContract,
    ColorContractError,
    inspect_cube_lut,
    validate_color_pipeline_contract,
    verify_deliverable_color_tags,
    verify_delivery_profile,
)
from scripts.core.verify_engine import verify_deliverable_physical, verify_project_structure, verify_reopen_state
from scripts.daemon.daemon_client import (
    DaemonClient, DaemonHttpError, VramLeaseUnavailable, ensure_daemon_running, read_daemon_state,
)

NODE = Path("node")
NODE = str(NODE) if NODE.is_file() else (shutil.which("node") or "node")
FFMPEG_DIR = ROOT / "runtime" / "ffmpeg" / "ffmpeg-9.0.2-essentials_build" / "bin"
COLOR = {
    "reference_domain": "display_referred", "primaries": "bt709", "white_point": "d65",
    "transfer_function": "bt709", "matrix_coefficients": "bt709", "code_range": "legal",
    "bit_depth": 8, "chroma_subsampling": "4:2:0", "alpha_mode": "none", "icc_profile_sha256": None,
    "ocio_config_sha256": None, "input_transform": None, "output_transform": None, "luts": [],
}


def codes(report):
    return {problem["code"] for problem in report["violations"]}


def checked_child(args, **kwargs):
    process = subprocess.run(args, cwd=ROOT, capture_output=True, timeout=20, **kwargs)
    if process.returncode:
        raise AssertionError(f"{args[0]} exited {process.returncode} "
                             f"(0x{process.returncode & 0xffffffff:08X}): {process.stderr!r}")
    return process.stdout


def wait_until(predicate, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.025)
    raise AssertionError("Condition did not become true before timeout")


class DaemonInteropTests(unittest.TestCase):
    def test_published_state_and_detached_cli_start(self):
        with tempfile.TemporaryDirectory(prefix="creative-daemon-cli-") as state:
            self.assertIsNone(read_daemon_state(state))
            client = ensure_daemon_running(state, NODE)
            try:
                health = client.health()
                self.assertEqual(health["protocolVersion"], 1)
                self.assertEqual(ensure_daemon_running(state, NODE).health()["pid"], health["pid"])
                self.assertEqual(read_daemon_state(state)["pid"], health["pid"])
            finally:
                client.shutdown()
            self.assertIsNone(read_daemon_state(state))

    def test_python_and_node_claim_lifecycle_and_competing_8gib_leases(self):
        script = """
import { startCreativeHostDaemon } from './scripts/daemon/creative-host-daemon.mjs';
await startCreativeHostDaemon({
  stateDir: process.argv[1], probeIntervalMs: 30,
  probeGpuMemory: async () => ({ totalMiB: 8192, usedMiB: 512, freeMiB: 7680 }),
});
"""
        node_claim = """
import { DaemonClient, readDaemonState } from './scripts/daemon/daemon-client.mjs';
const client = new DaemonClient(readDaemonState(process.argv[1]));
const claim = await client.submitOrReclaimJob(JSON.parse(process.argv[2]));
process.stdout.write(JSON.stringify({ id: claim.job.id, reclaimed: claim.reclaimed }));
"""
        other_leaser = """
import json
import sys
from scripts.daemon.daemon_client import DaemonClient, read_daemon_state
with DaemonClient(read_daemon_state(sys.argv[1])).vram_lease(
        estimated_vram_mib=5250, owner_id='second-process', ttl_ms=900, poll_interval_s=.035) as lease:
    print(json.dumps({'id': lease.lease_id, 'decision': lease.status['decision']}))
"""
        with tempfile.TemporaryDirectory(prefix="creative-daemon-interop-") as directory:
            process = subprocess.Popen(
                [NODE, "--input-type=module", "-e", script, directory], cwd=ROOT,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
            client = None
            contender = None
            try:
                state = wait_until(lambda: read_daemon_state(directory))
                client = DaemonClient(state)
                self.assertEqual(client.health()["pid"], process.pid)
                self.assertEqual(client.health()["vram"]["memory"]["totalMiB"], 8192)
                spec = {"operation_key": "python/节点:claim", "executor": "delayed", "mode": "write",
                        "hostApp": "resolve", "payload": {"delayMs": 80}}
                claim = client.submit_or_reclaim_job(spec, wait_for_dispatch=True)
                job_id = claim["job"]["id"]
                self.assertFalse(claim["reclaimed"])
                peer_claim = json.loads(checked_child(
                    [NODE, "--input-type=module", "-e", node_claim, directory, json.dumps(spec)]))
                self.assertEqual(peer_claim, {"id": job_id, "reclaimed": True})
                self.assertEqual(client.get_job_by_key(spec["operation_key"])["id"], job_id)
                self.assertEqual(client.wait_for_job(job_id)["state"], "Landed")
                verified = client.transition_job(job_id, {"state": "ReopenVerified", "receipt": {"source": "cross-process-test"}})
                self.assertEqual(verified["state"], "ReopenVerified")
                with self.assertRaises(DaemonHttpError) as missing:
                    client.get_job("test-missing-job")
                self.assertEqual((missing.exception.status, missing.exception.code), (404, "JOB_NOT_FOUND"))

                slow = client.submit_or_reclaim_job({**spec, "operation_key": "single-writer-first",
                                                     "payload": {"delayMs": 450}}, wait_for_dispatch=True)["job"]
                self.assertEqual(slow["state"], "Dispatched")
                follow = client.submit_or_reclaim_job({**spec, "operation_key": "single-writer-second"},
                                                     wait_for_dispatch=False)["job"]
                queued = client.submit_or_reclaim_job({**spec, "operation_key": "single-writer-cancel"},
                                                     wait_for_dispatch=False)["job"]
                self.assertEqual(follow["state"], "Queued")
                self.assertEqual(client.cancel_job(queued["id"])["state"], "Cancelled")
                self.assertEqual(client.wait_for_job(follow["id"])["state"], "Landed")
                self.assertEqual(client.get_job(slow["id"])["state"], "Landed")

                with client.vram_lease(estimated_vram_mib=5250, owner_id="first-process", ttl_ms=450) as held:
                    expires = held.status["lease"]["expiresAt"]
                    contender = subprocess.Popen(
                        [sys.executable, "-B", "-c", other_leaser, directory], cwd=ROOT,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    )
                    wait_until(lambda: any(row["ownerId"] == "second-process" for row in client.health()["vram"]["queued"]))
                    wait_until(lambda: held.status["lease"]["expiresAt"] >= expires + 450)
                    held.check_active()
                    self.assertIsNone(contender.poll())
                    self.assertEqual(client.health()["vram"]["lease"]["leaseId"], held.lease_id)
                stdout, stderr = contender.communicate(timeout=8)
                self.assertEqual(contender.returncode, 0, stderr)
                peer_lease = json.loads(stdout)
                self.assertEqual(peer_lease["decision"], "granted")
                self.assertNotEqual(peer_lease["id"], held.lease_id)
                self.assertIsNone(client.health()["vram"]["lease"])
                with self.assertRaises(VramLeaseUnavailable) as proxy:
                    with client.vram_lease(estimated_vram_mib=9000, on_insufficient="recommend_proxy_first"):
                        self.fail("the work body must not start on a proxy recommendation")
                self.assertEqual(proxy.exception.decision, "recommend_proxy_first")
                self.assertEqual(proxy.exception.status["memory"]["totalMiB"], 8192)
                self.assertEqual(client.health()["vram"]["queued"], [])
                with self.assertRaisesRegex(RuntimeError, "intentional body failure"):
                    with client.vram_lease(estimated_vram_mib=30):
                        raise RuntimeError("intentional body failure")
                self.assertIsNone(client.health()["vram"]["lease"])
            finally:
                if contender is not None:
                    if contender.poll() is None:
                        contender.kill()
                    contender.communicate(timeout=5)
                try:
                    if client and process.poll() is None:
                        client.shutdown()
                finally:
                    if process.poll() is None:
                        try:
                            process.wait(timeout=6)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
                    process.stderr.close()
            self.assertEqual(process.returncode, 0)
            self.assertFalse((Path(directory) / "daemon.json").exists())


class ColorContractTests(unittest.TestCase):
    def test_lut_annotations_and_nclc_mismatches(self):
        with tempfile.TemporaryDirectory(prefix="creative-color-") as folder:
            path = Path(folder) / "unsafe.cube"
            raw = b'TITLE "LogC to Rec709"\nLUT_3D_SIZE 2\n0 0 0\n'
            path.write_bytes(raw)
            lut = {"path": str(path), "sha256": sha256(raw).hexdigest(), "input_space": "LogC", "output_space": "Rec.709"}
            self.assertEqual(inspect_cube_lut(path)["status"], "UNKNOWN_SPACE")
            with self.assertRaises(ColorContractError) as caught:
                ColorPipelineContract({**COLOR, "luts": [lut]})
            self.assertEqual(caught.exception.code, "UNANNOTATED_LUT_FORBIDDEN")
            raw = b'# INPUT_SPACE LogC\n# OUTPUT_COLOR_SPACE=Rec.709\n' + raw
            path.write_bytes(raw)
            lut["sha256"] = sha256(raw).hexdigest()
            self.assertTrue(validate_color_pipeline_contract({**COLOR, "luts": [lut]})["passed"])
        hdr = {**COLOR, "bit_depth": 10, "primaries": "bt2020", "transfer_function": "pq", "matrix_coefficients": "bt2020nc"}
        self.assertEqual(codes(verify_delivery_profile(hdr, COLOR, "broadcast-rec709")),
                         {"BIT_DEPTH_DOWNGRADE_FORBIDDEN", "GAMUT_CONVERSION_UNAUTHORIZED"})
        self.assertEqual(codes(validate_color_pipeline_contract({**hdr, "transfer_function": "bt709"})),
                         {"COLOR_ENCODING_MISMATCH"})
        stream = {"color_primaries": 9, "color_transfer": "smpte2084", "color_space": "bt2020nc",
                  "color_range": "tv", "pix_fmt": "yuv420p10le"}
        self.assertTrue(verify_deliverable_color_tags(stream, hdr)["passed"])
        wrong = verify_deliverable_color_tags({**stream, "color_primaries": "bt709", "pix_fmt": "yuv420p"}, hdr)
        self.assertEqual(codes(wrong), {"COLOR_TAG_MISMATCH", "COLOR_BIT_DEPTH_MISMATCH"})
        self.assertEqual(codes(verify_deliverable_color_tags({**stream, "color_range": "unknown"}, hdr)),
                         {"COLOR_TAG_MISSING"})

    def test_python_and_js_use_identical_schema_and_validation(self):
        script = """
import { COLOR_PIPELINE_SCHEMA, validateColorPipelineContract } from './scripts/core/color-pipeline-contract.mjs';
let input = '';
for await (const chunk of process.stdin) input += chunk;
process.stdout.write(JSON.stringify({ schema: COLOR_PIPELINE_SCHEMA,
  results: JSON.parse(input).map(contract => validateColorPipelineContract(contract)) }));
"""
        from scripts.core.color_pipeline_contract import COLOR_PIPELINE_SCHEMA
        cases = [COLOR, {**COLOR, "transfer_function": "smpte2084"}, {**COLOR, "bit_depth": True},
                 {**COLOR, "icc_profile_sha256": "x" * 64}, {**COLOR, "luts": [{}]},
                 {**COLOR, "white_point": "D50", "extra": 1}]
        actual = json.loads(checked_child([NODE, "--input-type=module", "-e", script], input=json.dumps(cases).encode()))
        self.assertEqual(actual["schema"], COLOR_PIPELINE_SCHEMA)
        self.assertEqual(actual["results"], [validate_color_pipeline_contract(case) for case in cases])


class ProjectLayerTests(unittest.TestCase):
    def test_structure_enumerates_gaps_and_preserves_one_frame_cut(self):
        snapshot = {
            "timeline_start_frame": 0, "timeline_end_frame": 20, "gaps": [[1, 8]],
            "tracks": [{"id": "V1", "kind": "video", "clips": [
                {"id": "single", "start_frame": 0, "end_frame": 1, "media_id": "s1"},
                {"id": "body", "start_frame": 8, "end_frame": 20, "media_id": "s1"},
            ]}],
            "layers": [{"id": "title", "font_id": "f1"}], "nodes": [{"id": 9}],
            "media": [{"id": "s1", "offline": False}],
            "fonts": [{"id": "f1", "requested": "Aptos", "actual": "Aptos"}],
        }
        policy = {"allow_single_frame_cuts": True, "allowed_intentional_black_ranges": [[1, 4], [4, 8]]}
        passed = verify_project_structure(snapshot, policy)
        self.assertTrue(passed["passed"], passed)
        self.assertEqual(passed["metrics"]["gaps"], [{"start_frame": 1, "end_frame": 8, "intentional": True}])
        broken = deepcopy(snapshot)
        broken["tracks"][0]["solo"] = True
        broken["tracks"][0]["clips"][1]["start_frame"] = 9
        broken["fonts"][0]["actual"] = "Fallback"
        broken["media"][0]["offline"] = True
        report = verify_project_structure(broken, policy)
        self.assertEqual(codes(report), {"UNEXPECTED_SOLO", "FONT_SUBSTITUTION", "OFFLINE_MEDIA", "UNEXPECTED_GAP"})
        self.assertIn({"start_frame": 1, "end_frame": 9, "intentional": False}, report["metrics"]["gaps"])

    def test_reopen_reports_lost_effects_and_cdl_at_field_paths(self):
        before = {"captured_at": "time-A", "host_version": "21.2", "nodes": [
            {"id": 1, "effects": ["contrast"], "cdl": {"slope": 1.04, "power": 1}},
            {"id": 2, "type": "output"},
        ]}
        unchanged = {**before, "captured_at": "time-B"}
        self.assertTrue(verify_reopen_state(before, unchanged)["passed"])
        after = deepcopy(unchanged)
        after["host_version"] = "21.1"
        after["nodes"].pop()
        del after["nodes"][0]["effects"]
        after["nodes"][0]["cdl"]["slope"] = 1.0
        report = verify_reopen_state(before, after)
        self.assertFalse(report["passed"])
        actual = {item["path"]: item["code"] for item in report["violations"]}
        self.assertEqual(actual["$.nodes[0].effects"], "FIELD_LOST_AFTER_REOPEN")
        self.assertEqual(actual["$.nodes[0].cdl.slope"], "FIELD_CHANGED_AFTER_REOPEN")
        self.assertEqual(actual["$.nodes"], "ITEM_COUNT_DECREASED")
        self.assertEqual(actual["$.host_version"], "FIELD_CHANGED_AFTER_REOPEN")
        self.assertNotIn("$.captured_at", actual)

    def test_structure_and_reopen_cli_status_and_reports(self):
        cli = ROOT / "scripts" / "core" / "verify_engine.py"
        with tempfile.TemporaryDirectory(prefix="creative-verify-cli-") as folder:
            before = Path(folder) / "before.json"
            after = Path(folder) / "after.json"
            before.write_text('{"nodes":[{"id":1,"name":"base"}]}', encoding="utf-8")
            after.write_text('{"nodes":[]}', encoding="utf-8")
            result = checked_child([sys.executable, "-B", str(cli), "structure", str(before)])
            self.assertTrue(json.loads(result)["passed"])
            process = subprocess.run(
                [sys.executable, "-B", str(cli), "reopen", str(before), str(after)],
                cwd=ROOT, capture_output=True, timeout=10,
            )
            self.assertEqual(process.returncode, 1, process.stderr)
            self.assertIn("ITEM_COUNT_DECREASED", codes(json.loads(process.stdout)))


class PhysicalDeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory(prefix="creative-drc-media-")
        cls.addClassCleanup(folder.cleanup)
        cls.directory = Path(folder.name)
        cls.media = {}
        medium_ffmpeg = Path("${CREATIVE_FFMPEG_DIR}/ffmpeg.exe")
        ffmpeg = FFMPEG_DIR / "ffmpeg.exe"
        cls.ffmpeg = (
            os.environ.get("FFMPEG_BIN")
            or (str(medium_ffmpeg) if medium_ffmpeg.is_file() else None)
            or (str(ffmpeg) if ffmpeg.is_file() else shutil.which("ffmpeg") or "ffmpeg")
        )
        cls.policy = {"name": "broadcast-rec709", "width": 160, "height": 96, "fps": "24/1",
                      "bit_depth": 8, "duration_s": 1.5, "require_audio": True, "max_true_peak_dbtp": -1.0}
        for name in ("normal", "red", "black", "peak", "bars"):
            audio_gain = "0.92" if name == "peak" else "0.12"
            command = [cls.ffmpeg, "-hide_banner", "-nostdin", "-v", "error",
                       "-f", "lavfi", "-i", "testsrc2=size=160x96:rate=24:duration=1.5",
                       "-f", "lavfi", "-i", f"aevalsrc={audio_gain}*sin(2*PI*1000*t):s=48000:d=1.5"]
            if name == "bars":
                command += ["-f", "lavfi", "-i", "smptebars=size=160x96:rate=24:duration=1.5",
                            "-filter_complex_threads", "1",
                            "-filter_complex", "[0:v][2:v]overlay=enable='eq(n,11)'[video]", "-map", "[video]", "-map", "1:a"]
            else:
                command += ["-map", "0:v", "-map", "1:a"]
                if name in ("red", "black"):
                    color, frame = ("0xc00000", 7) if name == "red" else ("black", 17)
                    command += ["-vf", f"drawbox=x=0:y=0:w=iw:h=ih:color={color}:t=fill:enable='eq(n,{frame})'"]
            path = cls.media[name] = cls.directory / (name + ".mp4")
            command += ["-c:v", "libx264", "-threads:v", "1", "-pix_fmt", "yuv420p", "-color_range", "tv",
                        "-color_primaries", "bt709", "-colorspace", "bt709", "-color_trc", "bt709",
                        "-x264-params", "colorprim=bt709:transfer=bt709:colormatrix=bt709",
                        "-c:a", "aac", "-b:a", "192k", "-shortest", str(path)]
            checked_child(command)

    def test_real_ffprobe_full_decode_ebur128_and_frame_signatures(self):
        expected = {"normal": set(), "red": {"OFFLINE_RED_FRAME"}, "black": {"UNEXPECTED_BLACK_FRAME"},
                    "peak": {"TRUE_PEAK_LIMIT_EXCEEDED"}, "bars": {"COLOR_BARS_FRAME"}}
        for name, expected_codes in expected.items():
            with self.subTest(name=name):
                measured = verify_deliverable_physical(self.media[name], self.policy, COLOR)
                self.assertEqual(codes(measured), expected_codes, measured)
                self.assertEqual(measured["passed"], not expected_codes)
                self.assertEqual(measured["metrics"]["scan"]["frames_checked"], 36)
                self.assertEqual(measured["metrics"]["video"]["color_primaries"], "bt709")
                audio = measured["metrics"]["audio"][0]
                self.assertIsNotNone(audio["integrated_lufs"])
                print(f"DRC {name}: frames={measured['metrics']['scan']['frames_checked']} "
                      f"I={audio['integrated_lufs']} LUFS peak={audio['true_peak_dbtp']} dBTP "
                      f"sample={audio['sample_peak_dbfs']} dBFS codes={sorted(expected_codes)}")
                if name == "peak":
                    self.assertGreater(audio["true_peak_dbtp"], -1)
                    self.assertLess(audio["sample_peak_dbfs"], 0)
                if name == "bars":
                    self.assertEqual(measured["violations"][0]["frame"], 11)
                if name == "red":
                    self.assertEqual(measured["violations"][0]["frame"], 7)
        intentional = {**self.policy, "allowed_intentional_black_ranges": [{"start_frame": 17, "end_frame": 18}]}
        measured = verify_deliverable_physical(self.media["black"], intentional, COLOR)
        self.assertTrue(measured["passed"], measured)

    def test_digital_clipping_is_measured_on_audio_samples(self):
        media = self.directory / "digital-clipping.wav"
        checked_child([self.ffmpeg, "-hide_banner", "-nostdin", "-v", "error",
                       "-f", "lavfi", "-i", "aevalsrc=1.1*sin(2*PI*1000*t):s=48000:d=1.25",
                       "-c:a", "pcm_s16le", str(media)])
        result = verify_deliverable_physical(media, {"media_kind": "audio", "max_true_peak_dbtp": -1.0})
        self.assertEqual(codes(result), {"DIGITAL_CLIPPING", "TRUE_PEAK_LIMIT_EXCEEDED"}, result)
        self.assertGreaterEqual(result["metrics"]["audio"][0]["sample_peak_dbfs"], 0)

    def test_deliverable_cli_on_real_mp4(self):
        cli = ROOT / "scripts" / "core" / "verify_engine.py"
        result = checked_child([sys.executable, "-B", str(cli), "deliverable", str(self.media["normal"]),
                                "--profile", "broadcast-rec709"])
        self.assertTrue(json.loads(result)["passed"])

class ImageDeliveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="creative-drc-image-")
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)

    def test_image_icc_dpi_depth_and_roi(self):
        from PIL import Image, ImageCms

        srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        source = self.directory / "web.png"
        crop = self.directory / "roi.png"
        with Image.new("RGB", (32, 24), (15, 140, 43)) as image:
            image.save(source, icc_profile=srgb, dpi=(144, 144))
        report = verify_deliverable_physical(source, {"name": "web-srgb", "width": 32, "height": 24,
                                                    "bit_depth": 8, "roi": [3, 4, 9, 8]}, roi_output=crop)
        self.assertTrue(report["passed"], report)
        with Image.open(crop) as image:
            self.assertEqual(image.size, (9, 8))
            self.assertEqual(image.getpixel((0, 0)), (15, 140, 43))
            self.assertEqual(image.info["icc_profile"], srgb)
        self.assertEqual(report["metrics"]["image"]["roi"]["scale"], 1)

        # Build a synthetic CMYK metadata fixture using an ICC v4 mluc description.
        # The fixture exercises file inspection and never substitutes for a production profile.
        title = "Synthetic CMYK QC fixture".encode("utf-16-be")
        desc = struct.pack(">4sIII2s2sII", b"mluc", 0, 1, 12, b"en", b"US", len(title), 28) + title
        header = bytearray(128)
        header[8:24] = b"\x04\x30\x00\x00prtrCMYKLab "
        header[36:40] = b"acsp"
        header[68:80] = struct.pack(">III", 0xF6D6, 0x10000, 0xD32D)
        tags = struct.pack(">I4sII", 1, b"desc", 144, len(desc))
        struct.pack_into(">I", header, 0, len(header) + len(tags) + len(desc))
        cmyk = bytes(header) + tags + desc
        print_source = self.directory / "print.tif"
        print_crop = self.directory / "print-roi.tif"
        with Image.new("CMYK", (64, 48), (15, 26, 39, 10)) as image:
            image.save(print_source, dpi=(300, 300), icc_profile=cmyk)
            image.save(self.directory / "bad-print.tif", dpi=(150, 150))
        options = {"name": "print-cmyk", "width": 64, "height": 48, "roi": [2, 4, 11, 13]}
        passed = verify_deliverable_physical(print_source, options, roi_output=print_crop)
        self.assertTrue(passed["passed"], passed)
        with Image.open(print_crop) as image:
            self.assertEqual((image.mode, image.size, image.info["icc_profile"]), ("CMYK", (11, 13), cmyk))
        bad = verify_deliverable_physical(self.directory / "bad-print.tif", options)
        self.assertEqual(codes(bad), {"ICC_PROFILE_MISSING", "PRINT_DPI_TOO_LOW"}, bad)


if __name__ == "__main__":
    unittest.main()
