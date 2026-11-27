import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock
from xml.etree import ElementTree as ET
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts" / "mcp"), str(Path(__file__).resolve().parent)]
from resolve_recipes import compute_offset_timecode, export_frame_fixed
from test_edit_resolve_clip import AUDIO_START, SEQUENCE, TIMELINE, make_drp


LOCAL = {
    "resolve_rank_wide_camera", "resolve_smart_switch", "resolve_edit_clip_drp",
    "resolve_track_subject_matte", "resolve_apply_subject_matte", "resolve_render_vst_stem",
    "resolve_verify_render", "resolve_export_frame_fixed",
    "resolve_clip_effects_212", "resolve_timeline_ops_212", "resolve_photo_album_212",
    "resolve_describe_grade_i18n", "resolve_fusion_comp_builder", "resolve_verify_deliverable_3layer",
    "resolve_daemon_control", "resolve_drx_grade_tiered",
}


class ResolveStdioTest(unittest.TestCase):
    def test_compound_tools_and_offline_drp_call(self):
        with tempfile.TemporaryDirectory(prefix="resolve-stdio-phase0-") as temp:
            folder = Path(temp)
            source = make_drp(folder / "original.drp")
            output = folder / "copy.drp"
            original = source.read_bytes()
            self.run_stdio(source, output, folder / "server.stderr")
            self.assertEqual(source.read_bytes(), original)
            with ZipFile(output) as result:
                xml = ET.fromstring(result.read(SEQUENCE))
                clip = xml.find(".//Sm2TiAudioClip[@Role='target']")
                self.assertEqual(clip.findtext("Start"), str(AUDIO_START))
                self.assertTrue(clip.findtext("EffectFiltersBA"))
                self.assertEqual(clip.find("{urn:example}Extension").text, "preserved")
                self.assertIsNone(xml.find(".//Sm2TiAudioClip[@reason='decoy']/EffectFiltersBA"))

    def run_stdio(self, source, output, stderr_path):
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "RESOLVE_MCP_LOG_FILE": "",
               "RESOLVE_MCP_RESULT_ENVELOPE": "off", "DAVINCI_RESOLVE_MCP_UPDATE_MODE": "off"}
        script = ROOT / "scripts" / "resolve-mcp-local.py"
        with stderr_path.open("w+", encoding="utf-8") as stderr, subprocess.Popen(
            [sys.executable, "-B", "-X", "utf8", str(script)], cwd=ROOT, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, encoding="utf-8",
        ) as process:
            messages = Queue()

            def read_stdout():
                for line in process.stdout:
                    messages.put(line)
                messages.put(None)

            reader = Thread(target=read_stdout, daemon=True)
            reader.start()

            def send(method, params, request_id=None):
                request = {"jsonrpc": "2.0", "method": method, "params": params}
                if request_id is not None:
                    request["id"] = request_id
                process.stdin.write(json.dumps(request) + "\n")
                process.stdin.flush()
                if request_id is None:
                    return
                try:
                    response = messages.get(timeout=25)
                except Empty:
                    self.fail(f"{method} timed out: {stderr_path.read_text(encoding='utf-8', errors='replace')}")
                self.assertIsNotNone(response, stderr_path.read_text(encoding="utf-8", errors="replace"))
                decoded = json.loads(response)
                self.assertEqual(decoded.get("id"), request_id, decoded)
                self.assertNotIn("error", decoded)
                return decoded["result"]

            try:
                initialized = send("initialize", {
                    "protocolVersion": "2025-03-26", "capabilities": {},
                    "clientInfo": {"name": "creative-phase0", "version": "1"},
                }, 1)
                self.assertIn("tools", initialized["capabilities"])
                send("notifications/initialized", {})
                listed = send("tools/list", {}, 2)
                names = {tool["name"] for tool in listed["tools"]}
                self.assertTrue(LOCAL <= names, sorted(LOCAL - names))
                self.assertEqual(len(names - LOCAL), 37)
                self.assertEqual(len(names), len(listed["tools"]))
                self.assertEqual(len(LOCAL), 16)
                self.assertEqual(len(names), 53)
                self.assertTrue({"resolve_control", "timeline_frame", "fusion_comp"} <= names)
                result = send("tools/call", {"name": "resolve_edit_clip_drp", "arguments": {
                    "source": str(source), "output": str(output), "timeline": TIMELINE,
                    "start": AUDIO_START, "volume_keys": [[12, -5.0], [30, 1.0]],
                }}, 3)
                self.assertFalse(result.get("isError"), result)
                payload = result.get("structuredContent") or json.loads(result["content"][0]["text"])
                self.assertEqual(payload["volume_keys"], [[12, -5.0], [30, 1.0]])
                invalid = send("tools/call", {"name": "resolve_edit_clip_drp", "arguments": {
                    "source": str(source), "output": str(output), "timeline": TIMELINE,
                    "start": AUDIO_START, "angle": 1, "volume_keys": [[12, 0]],
                }}, 4)
                self.assertTrue(invalid.get("isError"))
                tiered = send("tools/call", {"name": "resolve_drx_grade_tiered", "arguments": {
                    "grade": {"saturation": 55, "window": {"shape": "gradient", "soft1": 5}},
                }}, 5)
                self.assertFalse(tiered.get("isError"), tiered)
                grade = tiered.get("structuredContent") or json.loads(tiered["content"][0]["text"])
                self.assertEqual(grade["tier_audit"]["live_verified"], ["saturation"])
                self.assertEqual(grade["tier_audit"]["codec_roundtrip"], ["window.gradient"])
                self.assertTrue(grade["reopen_verification_required"])
                process.stdin.close()
                self.assertEqual(process.wait(timeout=15), 0, stderr_path.read_text(encoding="utf-8", errors="replace"))
                reader.join(timeout=5)
                self.assertIsNone(messages.get(timeout=5))
            finally:
                if process.poll() is None:
                    if not process.stdin.closed:
                        process.stdin.close()
                    try:
                        process.wait(timeout=6)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                reader.join(timeout=5)


class TimecodeTest(unittest.TestCase):
    def test_integer_ndf_and_df_offsets(self):
        cases = [
            ("01:00:00:23", 1, 24, "01:00:01:00"),
            ("01:02:03:00", -1, 25, "01:02:02:24"),
            ("00:59:59:28", 2, 30, "01:00:00:00"),
            ("01:00:59:29", 1, "29.97", "01:01:00:00"),
            ("01:01:00:00", -1, 29.97, "01:00:59:29"),
            ("01:00:59;29", 1, 29.97, "01:01:00;02"),
            ("01:01:00;02", -1, "30000/1001", "01:00:59;29"),
            ("01:09:59;29", 1, "29.97 DF", "01:10:00;00"),
            ("01:00:00;00", 17982, 29.97, "01:10:00;00"),
            ("00:00:00;00", -1, 29.97, "23:59:59;29"),
        ]
        for start, offset, fps, expected in cases:
            with self.subTest(start=start, offset=offset, fps=fps):
                self.assertEqual(compute_offset_timecode(start, offset, fps), expected)
        with self.assertRaisesRegex(ValueError, "skipped"):
            compute_offset_timecode("00:01:00;00", 0, 29.97)

    def test_explicit_export_offset_labels_the_exported_frame(self):
        app = Mock()
        project = app.GetProjectManager.return_value.GetCurrentProject.return_value
        timeline = project.GetCurrentTimeline.return_value
        timeline.GetStartTimecode.return_value = "01:00:59;29"
        timeline.GetSetting.return_value = "29.97"
        timeline.GetCurrentTimecode.return_value = "01:18:00;12"
        timeline.ExportFrame.return_value = {"success": True, "width": 100, "height": 80, "data": "AA=="}
        result = export_frame_fixed(lambda: app, frame_offset=1, image_format="png", max_dimension=128)
        self.assertTrue(result["ok"])
        self.assertEqual(result["timecode"], "01:01:00;02")
        self.assertEqual(result["frame_offset"], 1)
        timeline.GetCurrentTimecode.assert_not_called()
        timeline.ExportFrame.assert_called_once_with(1, {
            "outputType": "encodedString", "encodedImageFormat": "png", "maxDimension": 128,
        })
        timeline.GetCurrentTimecode.return_value = "01:01:00;03"
        result = export_frame_fixed(lambda: app)
        self.assertEqual((result["frame_offset"], result["timecode"]), (2, "01:01:00;03"))
        unavailable = export_frame_fixed(lambda: None, frame_offset=1)
        self.assertFalse(unavailable["ok"])
        self.assertEqual(unavailable["code"], "resolve_unavailable")


if __name__ == "__main__":
    unittest.main()
