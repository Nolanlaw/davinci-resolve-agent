import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
EDIT = ROOT / "scripts/workflows/resolve/edit-resolve-clip.py"
SEQUENCE = "SeqContainer/main.xml"
TIMELINE = "Synthetic & Cam"
AUDIO_START = 96
VIDEO_START = 72


def drp_modules():
    paths = [str(ROOT / "upstream/drpkit"), str(ROOT / "runtime/resolve/drpkit-deps")]
    sys.path[:0] = [path for path in paths if path not in sys.path]
    from drpkit import compose, reader
    return compose, reader


def angle_table_blob(name):
    key = "AngleId".encode("utf-16-be")
    value = name.encode("utf-16-be")
    return (struct.pack(">III", 1, 1, len(key)) + key
            + struct.pack(">IBI", 10, 0, len(value)) + value).hex()


def make_drp(path, *, multicam=False, malformed=False):
    video = native = effects = ""
    if multicam:
        compose, _ = drp_modules()
        selector = compose.pbpack([(3, 2, b"cam-a"), (44, 2, b"preserve inner")])
        fields = compose.pack_blob(compose.pbpack([(1, 2, selector), (22, 0, 349)]))
        effects = compose.pack_blob(compose.pbpack([(29, 2, b"preserve foreign effect")]))
        video = f"""
        <Sm2TiTrack Role="camera"><Type>0</Type><Items><Wrapper>
          <Sm2TiVideoClip DbId="video">
            <Audit><Sm2TiVideoClip><Start>{VIDEO_START}</Start></Sm2TiVideoClip></Audit>
            <!-- video note --><Start>{VIDEO_START}</Start><MediaRef>multicam</MediaRef>
            <FieldsBlob keep="attribute">{fields}</FieldsBlob><VendorData flag="x">do not alter</VendorData>
          </Sm2TiVideoClip>
        </Wrapper></Items></Sm2TiTrack>"""
        native = ("<Seq><Sequence>bbbb</Sequence><Tracks>" + "".join(
            f'<Sm2TiTrack><Type>0</Type><FieldsBlob>{angle_table_blob(name)}</FieldsBlob><Items /></Sm2TiTrack>'
            for name in ("cam-a", "cam-b")
        ) + "</Tracks></Seq>")
    audio_effect = f"<EffectFiltersBA>{effects}</EffectFiltersBA>" if effects else ""
    source_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!-- header comment --><Seq xmlns:unknown="urn:example" revision="1"><Sequence>aaaa</Sequence>
 <Tracks>{video}
  <Sm2TiTrack Role="dialogue"><Type>1</Type><Items>
   <Sm2TiAudioClip reason="decoy"><Metadata><Start>{AUDIO_START}</Start></Metadata><Start>23</Start><Duration>10</Duration></Sm2TiAudioClip>
   <Sm2TiAudioClip Role="target">
     <!-- audio note --><Start>{AUDIO_START}</Start><In>12</In><Duration>48</Duration>{audio_effect}
     <unknown:Extension detail="&amp;">preserved</unknown:Extension>
   </Sm2TiAudioClip>
  </Items></Sm2TiTrack>
 </Tracks>
</Seq><!-- footer comment -->"""
    pool_xml = """<Pool><!-- untouched folder -->
 <Sm2Timeline><Name>Synthetic &amp; Cam</Name><Container><Sm2Sequence DbId="aaaa"/></Container></Sm2Timeline>
 <Sm2MpMulticamClip unrelated="keep" DbId="multicam"><Sm2Sequence DbId="bbbb"/></Sm2MpMulticamClip>
</Pool>"""
    with ZipFile(path, "w") as archive:
        archive.comment = b"fixture archive comment"
        archive.writestr("MediaPool/MpFolder.xml", pool_xml)
        archive.writestr(SEQUENCE, source_xml.replace("</Items>", "</Broken>", 1) if malformed else source_xml)
        if native:
            archive.writestr("SeqContainer/native.xml", native)
        info = ZipInfo("Undocumented/file.bin")
        info.comment = b"opaque member"
        archive.writestr(info, b"\x00\xffunchanged")
    return path


def edit(source, output, *args, start=AUDIO_START):
    return subprocess.run(
        [sys._base_executable, "-B", "-X", "utf8", str(EDIT), str(source), str(output),
         "--timeline", TIMELINE, "--start", str(start), *args],
        cwd=ROOT, capture_output=True, encoding="utf-8",
    )


class EditDrpTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="drp-phase0-")
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.source = self.dir / "Original.drp"

    def test_nested_xml_and_unknown_fields_survive_both_edits(self):
        make_drp(self.source, multicam=True)
        before = self.source.read_bytes()
        switched = self.dir / "Camera.drp"
        result = edit(self.source, switched, "--angle", "2", start=VIDEO_START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["previous_angle"], 1)
        volume = self.dir / "Volume.drp"
        result = edit(switched, volume, "--volume-keys", "[[12,-8],[59,3]]")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["volume_keys"], [[12, -8], [59, 3]])
        self.assertEqual(self.source.read_bytes(), before)
        compose, reader = drp_modules()
        with ZipFile(self.source) as original, ZipFile(volume) as final:
            self.assertEqual(final.namelist(), original.namelist())
            self.assertEqual(final.comment, original.comment)
            for name in original.namelist():
                if name != SEQUENCE:
                    self.assertEqual(final.read(name), original.read(name), name)
                    self.assertEqual(final.getinfo(name).comment, original.getinfo(name).comment)
            xml = final.read(SEQUENCE)
            self.assertTrue(xml.startswith(b"<?xml"))
            for comment in (b"header comment", b"video note", b"audio note", b"footer comment"):
                self.assertIn(b"<!-- " + comment + b" -->", xml)
            root = ET.fromstring(xml)
            fields = root.find(".//Sm2TiVideoClip/FieldsBlob")
            self.assertEqual(fields.attrib, {"keep": "attribute"})
            outer = reader._pb(compose.unpack_blob(fields.text))
            self.assertIn((22, 0, 349), outer)
            selector = reader._pb(outer[0][2])
            self.assertIn((3, 2, b"cam-b"), selector)
            self.assertIn((44, 2, b"preserve inner"), selector)
            audio = root.find(".//Sm2TiAudioClip[@Role='target']")
            self.assertEqual(audio.find("{urn:example}Extension").get("detail"), "&")
            effects = reader._pb(compose.unpack_blob(audio.findtext("EffectFiltersBA")))
            self.assertIn((29, 2, b"preserve foreign effect"), effects)
            gain = reader._pb(next(data for field, wire, data in effects if (field, wire) == (1, 2)))
            params = [reader._pb(data) for field, wire, data in gain if (field, wire) == (9, 2)]
            level = next(param for param in params if (1, 0, 95) in param)
            keyframes = next(data for field, wire, data in level if (field, wire) == (10, 2))
            self.assertEqual([(point["frame"], point["value"]) for point in reader.decode_keyframes(keyframes)],
                             [(12, -8), (59, 3)])

    def test_malformed_xml_refuses_to_write(self):
        make_drp(self.source, malformed=True)
        before = self.source.read_bytes()
        output = self.dir / "Invalid.drp"
        result = edit(self.source, output, "--volume-keys", "[[12,-3]]")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Malformed XML in " + SEQUENCE, result.stderr)
        self.assertFalse(output.exists())
        self.assertEqual(self.source.read_bytes(), before)

    def test_original_and_existing_paths_cannot_be_overwritten(self):
        make_drp(self.source)
        before = self.source.read_bytes()
        existing = self.dir / "Existing.drp"
        existing.write_bytes(b"sentinel")
        linked = self.dir / "HardLink.drp"
        os.link(self.source, linked)
        candidates = [self.source, existing, linked, self.source.with_name("original.DRP"),
                      self.dir / "nested" / ".." / self.source.name]
        for candidate in candidates:
            with self.subTest(output=candidate):
                result = edit(self.source, candidate, "--volume-keys", "[[12,-3]]")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("choose a new .drp output", result.stderr)
                self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(existing.read_bytes(), b"sentinel")


if __name__ == "__main__":
    unittest.main()
