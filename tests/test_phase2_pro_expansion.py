"""Offline and stdio acceptance for the Phase 2 local creative tools."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
import tempfile
from threading import Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "mcp"), str(SCRIPTS / "workflows" / "lightroom")]
from daemon.daemon_client import DaemonClient, read_daemon_state
from resolve_pro_212 import (
    apply_fusion_plan, build_fusion_plan, clip_effects, describe_grade, photo_album, timeline_ops,
)
from xmp_sidecar import NS, inspect_sidecar, patch_copy
from test_resolve_mcp_local import LOCAL


NODE = os.environ.get("CREATIVE_PHASE2_NODE") or ("node" if os.name == "nt" else "node")
PHASE2_TOOLS = {
    "resolve_clip_effects_212", "resolve_timeline_ops_212", "resolve_photo_album_212",
    "resolve_describe_grade_i18n", "resolve_fusion_comp_builder", "resolve_verify_deliverable_3layer",
    "resolve_daemon_control",
}


@contextmanager
def isolated_daemon(directory):
    server = SCRIPTS / "daemon" / "creative-host-daemon.mjs"
    with subprocess.Popen([NODE, str(server), "--state-dir", str(directory)], cwd=ROOT,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        client = None
        try:
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline and process.poll() is None:
                state = read_daemon_state(directory)
                if state:
                    client = DaemonClient(state)
                    if client.health()["pid"] != process.pid:
                        raise AssertionError("Daemon PID differs from the launched process")
                    break
                time.sleep(0.05)
            if client is None:
                raise AssertionError(f"Node test daemon did not start (exit {process.poll()})")
            yield process, client
        finally:
            try:
                if client is not None:
                    client.shutdown()
                    if process.wait(timeout=8):
                        raise AssertionError(f"Node test daemon exited with {process.returncode}")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()


@contextmanager
def resolve_stdio(directory, state):
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "RESOLVE_MCP_LOG_FILE": "",
           "RESOLVE_MCP_RESULT_ENVELOPE": "off", "DAVINCI_RESOLVE_MCP_UPDATE_MODE": "off",
           "CREATIVE_HOST_DAEMON_STATE_DIR": str(state)}
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=directory) as stderr, subprocess.Popen(
        [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "resolve-mcp-local.py")],
        cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, encoding="utf-8",
    ) as process:
        messages = Queue()

        def receive():
            try:
                for line in process.stdout:
                    messages.put(line)
            finally:
                messages.put(None)

        thread = Thread(target=receive, daemon=True)
        thread.start()
        request_id = 0

        def send(method, **params):
            nonlocal request_id
            request_id += 1
            envelope = {"jsonrpc": "2.0", "method": method, "params": params}
            is_notification = method.startswith("notifications/")
            if not is_notification:
                envelope["id"] = request_id
            process.stdin.write(json.dumps(envelope) + "\n")
            process.stdin.flush()
            if is_notification:
                return None
            try:
                line = messages.get(timeout=30)
            except Empty:
                line = None
            if line is None:
                stderr.seek(0)
                raise AssertionError(f"{method} returned no stdio response: {stderr.read()}")
            result = json.loads(line)
            if result.get("id") != request_id or "error" in result:
                raise AssertionError(result)
            return result["result"]

        try:
            send("initialize", protocolVersion="2025-03-26", capabilities={},
                 clientInfo={"name": "phase2-acceptance", "version": "1"})
            send("notifications/initialized")
            yield send
        finally:
            process.stdin.close()
            try:
                if process.wait(timeout=10):
                    stderr.seek(0)
                    raise AssertionError(stderr.read())
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise
            finally:
                thread.join(timeout=5)


def tool(send, name, **arguments):
    response = send("tools/call", name=name, arguments=arguments)
    if response.get("isError"):
        raise AssertionError(response)
    return response.get("structuredContent") or json.loads(response["content"][0]["text"])


NODES = [
    {"id": "Plate", "type": "Background", "inputs": {"TopLeftBlue": 0.7}, "position": [0, 0]},
    {"id": "Subtitle", "type": "TextPlus", "inputs": {"StyledText": '标题 "A"\nB', "Size": 0.05}},
    {"id": "Mixer", "type": "Merge", "inputs": {"Blend": 1}},
    {"id": "OutputNode", "type": "MediaOut"},
]
WIRES = [
    {"source": "Plate", "target": "Mixer", "input": "Background"},
    {"source": "Subtitle", "target": "Mixer", "input": "Foreground"},
    {"source": "Mixer", "target": "OutputNode", "input": "Input"},
]


class StdioTest(unittest.TestCase):
    def test_52_tools_resolve_fusion_drc_and_cross_process_daemon(self):
        with tempfile.TemporaryDirectory(dir=ROOT, prefix=".phase2-python-") as temp:
            directory = Path(temp)
            state = directory / "daemon"
            with isolated_daemon(state) as (process, daemon), resolve_stdio(directory, state) as send:
                tools = send("tools/list")["tools"]
                names = {record["name"] for record in tools}
                self.assertEqual(len(names), len(tools))
                self.assertEqual(len(names), 53)
                self.assertEqual(len(names - LOCAL), 37)
                self.assertTrue(LOCAL <= names)
                self.assertTrue(PHASE2_TOOLS <= names)
                result = tool(send, "resolve_fusion_comp_builder", nodes=NODES, connections=WIRES, dry_run=True)
                self.assertTrue(result["dry_run"])
                self.assertEqual([node["id"] for node in result["nodes"]], ["Plate", "Subtitle", "Mixer", "OutputNode"])
                self.assertIn("Tools = ordered()", result["setting"])
                self.assertIn('SourceOp = "Subtitle", Source = "Output"', result["setting"])
                self.assertIn(r'\"A\"\010B', result["setting"])
                for nodes, wires, error in (
                    (NODES, [{"source": "Missing", "target": "Mixer", "input": "Foreground"}], "Dangling"),
                    ([{"id": "A", "type": "Transform"}, {"id": "B", "type": "Transform"}],
                     [{"source": "A", "target": "B", "input": "Input"},
                      {"source": "B", "target": "A", "input": "Input"}], "cycle"),
                ):
                    response = send("tools/call", name="resolve_fusion_comp_builder",
                                    arguments={"nodes": nodes, "connections": wires})
                    self.assertTrue(response.get("isError"))
                    self.assertIn(error, response["content"][0]["text"])
                snap = {"nodes": [{"id": "Grade01"}]}
                structure = tool(send, "resolve_verify_deliverable_3layer", layer="structure", snapshot=snap)
                self.assertTrue(structure["passed"], structure)
                reopened = tool(send, "resolve_verify_deliverable_3layer", layer="reopen", before=snap, after=snap)
                self.assertTrue(reopened["passed"], reopened)
                dropped = tool(send, "resolve_verify_deliverable_3layer", layer="reopen",
                               before=snap, after={"nodes": []})
                self.assertFalse(dropped["passed"])
                from PIL import Image
                media = directory / "photo.png"
                Image.new("RGB", (20, 18), (20, 71, 126)).save(media)
                physical = tool(send, "resolve_verify_deliverable_3layer", layer="deliverable",
                                media_path=str(media), profile={"media_kind": "image", "width": 20, "height": 18})
                self.assertTrue(physical["passed"], physical)
                print_media = directory / "print.tiff"
                Image.new("CMYK", (20, 18)).save(print_media, dpi=(96, 96))
                proof = tool(send, "resolve_verify_deliverable_3layer", layer="deliverable",
                             media_path=str(print_media), profile="print-cmyk")
                self.assertIn("PRINT_DPI_TOO_LOW", {issue["code"] for issue in proof["violations"]})
                self.assertEqual(proof["metrics"]["image"]["dpi"], [96, 96])
                health = tool(send, "resolve_daemon_control")["health"]
                self.assertEqual(health["pid"], process.pid)
                self.assertNotEqual(health["pid"], os.getpid())
                self.assertIn("probeStatus", tool(send, "resolve_daemon_control", action="vram")["vram"])
                claimed = tool(send, "resolve_daemon_control", action="claim_job", operation_key="resolve-phase2")
                found = tool(send, "resolve_daemon_control", action="get_job", operation_key="resolve-phase2")
                self.assertEqual(claimed["job"]["id"], found["job"]["id"])
                self.assertEqual(found["job"]["id"], daemon.get_job_by_key("resolve-phase2")["id"])
                again = tool(send, "resolve_daemon_control", action="claim_job", operation_key="resolve-phase2")
                self.assertTrue(again["reclaimed"])


def timeline_fixture():
    a, b = Mock(), Mock()
    a.GetUniqueId.return_value = "clip-a"
    b.GetUniqueId.return_value = "clip-b"
    timeline = Mock()
    timeline.GetTrackCount.side_effect = lambda kind: 1 if kind == "video" else 0
    timeline.GetItemListInTrack.return_value = [a, b]
    project = Mock()
    project.GetCurrentTimeline.return_value = timeline
    app = Mock()
    app.GetProjectManager.return_value.GetCurrentProject.return_value = project
    return app, project, timeline, a, b


class Resolve212MockTest(unittest.TestCase):
    def test_effect_catalog_apply_list_and_delete_use_native_effect_objects(self):
        app, _, _, clip, _ = timeline_fixture()
        metadata = {"category": "ofx", "id": "vendor.blur", "name": "Blur"}
        app.GetEffectsList.return_value = [metadata]
        effect = Mock()
        effect.GetInfo.return_value = metadata
        clip.AddEffect.return_value = effect
        clip.GetEffects.side_effect = [[effect], [effect], [effect], []]
        clip.DeleteEffects.return_value = True
        self.assertEqual(clip_effects(app, "available", "ofx")["effects"], [metadata])
        app.GetEffectsList.assert_called_once_with()
        self.assertEqual(clip_effects(app, "add", "ofx", "clip-a", effect_id="vendor.blur")["effects"][0]["id"], "vendor.blur")
        clip.AddEffect.assert_called_once_with("ofx", "vendor.blur")
        self.assertEqual(clip_effects(app, "list", "ofx", "clip-a")["effects"][0]["index"], 1)
        self.assertEqual(clip_effects(app, "delete", "ofx", "clip-a", indices=[1])["effects"], [])
        clip.DeleteEffects.assert_called_once_with([effect])
        with self.assertRaisesRegex(ValueError, "category"):
            clip_effects(app, "available", "plugin")
        with self.assertRaisesRegex(ValueError, "absent"):
            clip_effects(app, "add", "ofx", "clip-a", effect_id="not-listed")
        clip.AddEffect.return_value = None
        empty = clip_effects(app, "add", "ofx", "clip-a", effect_id="vendor.blur")
        self.assertEqual(empty["code"], "EFFECT_EMPTY_RETURN")

    def test_timeline_edit_copy_audio_job_status_and_clone(self):
        app, project, timeline, clip, other = timeline_fixture()
        clip.GetRightOffset.side_effect = [0, 12]
        clip.SetRightOffset.return_value = True
        report = timeline_ops(app, "set_right_offset", {"item_id": "clip-a", "offset": 12})
        self.assertEqual(report["after"], 12)
        clip.SetRightOffset.assert_called_once_with(12, False, True)
        clip.CopyAttributes.return_value = True
        copied = timeline_ops(app, "copy_attributes", {"item_id": "clip-a", "target_item_ids": ["clip-b"],
                                                       "options": {"opacity": True, "audioVolume": True}})
        self.assertTrue(copied["ok"])
        clip.CopyAttributes.assert_called_once_with([other], {"opacity": True, "audioVolume": True})
        timeline.RippleDeleteSilence.return_value = True
        removed = timeline_ops(app, "ripple_delete_silence", {"options": {"threshold": -31, "crossFadeAudio": True}})
        self.assertEqual(removed["scope"], "timeline")
        self.assertIs(removed["native_return"], True)
        timeline.RippleDeleteSilence.assert_called_once_with({"threshold": -31, "crossFadeAudio": True})
        timeline.RippleDeleteSilence.return_value = None
        not_acknowledged = timeline_ops(app, "ripple_delete_silence", {})
        self.assertFalse(not_acknowledged["ok"])
        self.assertIsNone(not_acknowledged["native_return"])
        timeline.GetNormalizeAudioModes.return_value = ["EBU R128", "True Peak"]
        clip.AnalyzeAudioLevels.return_value = {"integrated": -23.1}
        self.assertEqual(timeline_ops(app, "analyze_audio_levels", {"item_id": "clip-a", "standard": "EBU R128"})
                         ["levels"]["integrated"], -23.1)
        clip.AnalyzeAudioLevels.assert_called_once_with("EBU R128")
        project.GetSmartReframeStatus.return_value = {"JobStatus": "Running"}
        self.assertEqual(timeline_ops(app, "status", {"task": "smart_reframe"})["status"]["JobStatus"], "Running")
        storage = app.GetMediaStorage.return_value
        storage.StartCloneMedia.return_value = True
        storage.GetCloneStatus.return_value = {"JobStatus": "Cloning", "CompletionPercentage": 3}
        with tempfile.TemporaryDirectory(dir=ROOT, prefix=".phase2-clone-") as temp:
            source, target = Path(temp) / "Source", Path(temp) / "Copy"
            source.mkdir()
            target.mkdir()
            self.assertTrue(timeline_ops(app, "start_clone", {"source_dir": str(source), "target_dirs": [str(target)]})["ok"])
            storage.StartCloneMedia.assert_called_once_with(source.resolve().as_posix(), [target.resolve().as_posix()])
            with self.assertRaisesRegex(ValueError, "unique and separate"):
                timeline_ops(app, "start_clone", {"source_dir": str(source), "target_dirs": [str(source)]})
        self.assertEqual(timeline_ops(app, "clone_status", {})["status"]["JobStatus"], "Cloning")

    def test_photo_album_full_mock_and_issue_336_readback(self):
        app, project, _, _, _ = timeline_fixture()
        pool = project.GetMediaPool.return_value
        root = pool.GetRootFolder.return_value
        photo = Mock()
        photo.GetUniqueId.return_value = "still-1"
        root.GetClipList.return_value = [photo]
        root.GetSubFolderList.return_value = []
        album = Mock()
        album.GetUniqueId.return_value = "album-1"
        album.GetName.return_value = "Proof"
        album.GetPhotoList.return_value = []
        project.GetPhotoAlbumCount.return_value = 1
        project.GetPhotoAlbumByIndex.return_value = album
        self.assertEqual(photo_album(app, "list", {})["albums"][0]["name"], "Proof")
        self.assertEqual(photo_album(app, "get", {"index": 1})["album"]["id"], "album-1")
        pool.CreateEmptyPhotoAlbum.return_value = album
        self.assertEqual(photo_album(app, "create_empty", {"name": "Proof"})["album"]["photo_count"], 0)
        project.GetCurrentPhotoAlbum.return_value = album
        for empty in (None, []):
            pool.AddToPhotoAlbum.return_value = empty
            status = photo_album(app, "add", {"album_id": "album-1", "photo_ids": ["still-1"]})
            self.assertFalse(status["ok"])
            self.assertEqual(status["code"], "PHOTO_ALBUM_EMPTY_RETURN")
            self.assertIn("/issues/336", status["reference"])
            self.assertEqual((status["before"], status["after"]), (0, 0))
        album.GetPhotoList.side_effect = [[], [photo]]
        pool.AddToPhotoAlbum.return_value = [photo]
        self.assertEqual(photo_album(app, "add", {"album_id": "album-1", "photo_ids": ["still-1"]})["added"], 1)
        album.GetPhotoList.side_effect = None
        album.GetPhotoList.return_value = [photo]
        pool.CreatePhotoAlbumFromPhotos.return_value = album
        created = photo_album(app, "create_from_photos", {"name": "Proof", "photo_ids": ["still-1"]})
        self.assertEqual(created["album"]["photo_count"], 1)
        pool.CreatePhotoAlbumFromPhotos.assert_called_once_with("Proof", [photo])
        app.PHOTO_FORMAT_TIFF = 99
        project.SetPhotoRenderSettings.return_value = True
        self.assertTrue(photo_album(app, "set_render_settings", {"settings": {"Format": "TIFF", "BitDepth": 16}})["ok"])
        project.SetPhotoRenderSettings.assert_called_once_with({"Format": 99, "BitDepth": 16})
        project.GetPhotoQuickExportRenderPresets.return_value = ["TIFF"]
        project.RenderPhotosWithQuickExport.return_value = {"JobStatus": "Rendering"}
        with tempfile.TemporaryDirectory(dir=ROOT, prefix=".phase2-quickexport-") as target:
            response = photo_album(app, "render", {"preset": "TIFF", "settings": {"TargetDir": target, "CustomName": "Proof"}})
            self.assertEqual(response["status"]["JobStatus"], "Rendering")
        project.GetPhotoAlbumCount.side_effect = [1, 1, 0]
        pool.DeletePhotoAlbums.return_value = True
        self.assertEqual(photo_album(app, "delete", {"indices": [1]})["count"], 0)
        pool.DeletePhotoAlbums.assert_called_once_with([album])

    def test_grade_normalizes_actual_probe_names_and_rejects_unlabelled_cube(self):
        report = json.loads((ROOT / "runs/phase0-spikes-20261126/resolve-212/spike-resolve-212.json").read_text(encoding="utf-8"))
        source = report["probes"]["describe_grade_node_graph"]
        clip = Mock()
        clip.GetCDL.return_value = source["get_cdl"]["value"]
        graph = clip.GetNodeGraph.return_value
        graph.GetNumNodes.return_value = 2
        graph.GetNodeLabel.return_value = "Balance"
        graph.GetNodeEnabled.return_value = True
        graph.GetToolsInNode.side_effect = {
            1: source["node1_tools_after"]["value"],
            2: ["Primary Balance", "Saturation, Hue & Lum Mix"],
        }.get
        graph.GetLUT.return_value = None
        normal = describe_grade(clip)
        self.assertTrue(normal["ok"])
        for node in normal["nodes"]:
            self.assertEqual([entry["tool_id"] for entry in node["tools"]], ["primary_balance", "sat_hue_lum_mix"])
            self.assertEqual(node["cdl"]["Slope"], source["get_cdl"]["value"]["Slope"])
        with tempfile.TemporaryDirectory(dir=ROOT, prefix=".phase2-lut-") as tmp:
            lut = Path(tmp) / "native.cube"
            lut.write_text("LUT_3D_SIZE 2\n0 0 0\n", encoding="utf-8")
            graph.GetLUT.side_effect = {1: lut.name, 2: ""}.get
            denied = describe_grade(clip, tmp)
            self.assertEqual(denied["code"], "UNANNOTATED_LUT_FORBIDDEN")
            lut.write_text("# input_space: bt709\n# output_space: display-p3\nLUT_3D_SIZE 2\n0 0 0\n", encoding="utf-8")
            allowed = describe_grade(clip, tmp)
            self.assertTrue(allowed["ok"], allowed)
            self.assertEqual(allowed["nodes"][0]["lut"]["output_space"], "display-p3")

    def test_fusion_builds_and_reads_back_topology_under_mock(self):
        tools = {}
        comp = Mock()
        comp.GetToolList.side_effect = lambda _: list(tools.values())

        def create(kind, *_):
            attrs, incoming = {"TOOLS_RegID": kind}, {}
            tool = Mock()
            tool.GetAttrs.side_effect = attrs.get
            tool.SetAttrs.side_effect = lambda values: (attrs.update(values), tools.update({values["TOOLS_Name"]: tool}))
            tool.ConnectInput.side_effect = lambda port, source, output: incoming.update({port: (source, output)})
            tool.GetInputList.side_effect = lambda: [
                SimpleNamespace(GetAttrs=lambda _, name=port: name,
                                GetConnectedOutput=lambda src=source, out=output: SimpleNamespace(
                                    GetTool=lambda: src, GetAttrs=lambda _: out))
                for port, (source, output) in incoming.items()
            ]
            return tool

        comp.AddTool.side_effect = create
        plan = build_fusion_plan(NODES, WIRES)
        result = apply_fusion_plan(comp, plan)
        self.assertEqual(result["verified_nodes"], ["Plate", "Subtitle", "Mixer", "OutputNode"])
        self.assertEqual(len(result["verified_connections"]), 3)
        comp.StartUndo.assert_called_once()
        comp.EndUndo.assert_called_once_with(True)
        comp.Unlock.assert_called_once()
        comp.DeleteTool.assert_not_called()
        self.assertNotIn("project_saved", result)

        tools.clear()
        order = []
        item, manager = Mock(), Mock()
        comp.Unlock.side_effect = lambda: order.append("unlock")

        def export(path, index):
            order.append(("export", index))
            Path(path).write_text(plan["setting"], encoding="utf-8")
            return True

        def attach(path):
            order.append("import")
            self.assertEqual(Path(path).read_text(encoding="utf-8"), plan["setting"])
            return comp

        item.ExportFusionComp.side_effect = export
        item.ImportFusionComp.side_effect = attach
        manager.SaveProject.side_effect = lambda: order.append("save") or True
        with tempfile.TemporaryDirectory(dir=ROOT, prefix=".phase2-fusion-persist-") as directory:
            result = apply_fusion_plan(comp, plan, persist_item=item, project_manager=manager, temp_dir=directory)
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertTrue(result["reattached"])
        self.assertTrue(result["project_saved"])
        self.assertEqual(order, ["unlock", ("export", 1), "import", "save"])


class XmpTest(unittest.TestCase):
    def test_namespace_process_version_and_acr_are_preserved_with_exclusive_copy(self):
        namespaces = " ".join(f'xmlns:{prefix}="{uri}"' for prefix, uri in NS.items())
        xmp = ('<?xpacket begin="﻿"?>\n' + f'<x:xmpmeta {namespaces} xmlns:vendor="urn:vendor"><rdf:RDF>'
               '<rdf:Description rdf:about="" crs:ProcessVersion="15.4" crs:Exposure2012="0.25" '
               'xmp:Rating="1" photoshop:Credit="© Source"><dc:subject><rdf:Bag><rdf:li>保留</rdf:li></rdf:Bag>'
               '</dc:subject><vendor:node vendor:a="opaque">unchanged</vendor:node>'
               '<crs:Contrast2012>12</crs:Contrast2012></rdf:Description><!--keep--></rdf:RDF></x:xmpmeta>'
               '\n<?xpacket end="w"?>').encode()
        with tempfile.TemporaryDirectory(dir=ROOT, prefix=".phase2-xmp-") as temp:
            root = Path(temp)
            raw, source, output = root / "original.nef", root / "original.xmp", root / "a-copy.xmp"
            raw.write_bytes(b"raw bytes")
            source.write_bytes(xmp)
            acr = root / "original.ACR"
            acr.write_bytes(b"\x00\x7fopaque Lightroom AI data\xff")
            original = inspect_sidecar(source, raw, True)
            patched = patch_copy(source, output, {"crs:Exposure2012": -0.375, "crs:Contrast2012": 20,
                                                  "xmp:Rating": 4}, raw, True)
            self.assertEqual(patched["process_versions"], ["15.4"])
            self.assertEqual(patched["namespaces"], original["namespaces"])
            self.assertEqual(patched["output_acr"]["sha256"], original["acr_companions"][0]["sha256"])
            self.assertEqual(output.with_suffix(".acr").read_bytes(), acr.read_bytes())
            written = output.read_bytes()
            self.assertIn(b'crs:ProcessVersion="15.4"', written)
            self.assertIn(b"<?xpacket end=", written)
            self.assertIn(b"<!--keep-->", written)
            tree = ET.fromstring(written)
            self.assertEqual(tree.find(".//dc:subject/rdf:Bag/rdf:li", NS).text, "保留")
            self.assertEqual(tree.find(".//{urn:vendor}node").text, "unchanged")
            self.assertEqual(tree.find(".//crs:Contrast2012", NS).text, "20")
            with self.assertRaisesRegex(FileExistsError, "protected"):
                patch_copy(source, source, {"xmp:Rating": 3}, raw)
            alias = root / "alias.xmp"
            os.link(source, alias)
            with self.assertRaisesRegex(FileExistsError, "protected"):
                patch_copy(source, alias, {"xmp:Rating": 3}, raw)
            with self.assertRaisesRegex(FileExistsError, "exists"):
                patch_copy(source, output, {"xmp:Rating": 3}, raw)
            with self.assertRaisesRegex(ValueError, "protected"):
                patch_copy(source, root / "wrong.xmp", {"crs:ProcessVersion": "5.0"}, raw)
            no_companion = root / "no-companion.xmp"
            no_companion.write_bytes(xmp)
            with self.assertRaisesRegex(ValueError, "Required .acr"):
                inspect_sidecar(no_companion, require_acr=True)
            dangerous = root / "doctype.xmp"
            dangerous.write_bytes(b"<!DOCTYPE x [<!ENTITY injected 'x'>]><x/>")
            with self.assertRaisesRegex(ValueError, "document type"):
                inspect_sidecar(dangerous)
            self.assertEqual(source.read_bytes(), xmp)
            self.assertEqual(raw.read_bytes(), b"raw bytes")
            self.assertEqual(output.read_bytes(), written)


if __name__ == "__main__":
    unittest.main()
