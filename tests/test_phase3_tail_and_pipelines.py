import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from xml.dom import minidom

from scripts.mcp.resolve_drx_tiered import NODE, resolve_drx_grade_tiered
from scripts.workflows.lightroom import hdr_and_handoff as lr, xmp_sidecar as xmp


ROOT = Path(__file__).resolve().parents[1]


def hdr_contract(profile):
    return {
        "reference_domain": "display_referred" if profile == "hdr10-pq" else "scene_referred",
        "primaries": "bt2020", "white_point": "d65",
        "transfer_function": "pq" if profile == "hdr10-pq" else "hlg",
        "matrix_coefficients": "bt2020nc", "code_range": "legal", "bit_depth": 10,
        "chroma_subsampling": "4:2:0", "alpha_mode": "none", "icc_profile_sha256": None,
        "ocio_config_sha256": None, "input_transform": None, "output_transform": None, "luts": [],
    }


def sha(data):
    return hashlib.sha256(data).hexdigest()


class TieredDrxTests(unittest.TestCase):
    def test_calibrated_keys_and_structural_tiers(self):
        live = {
            "lift": {"r": 0.2, "master": 0.1}, "rgbMixer": {"rr": 1}, "lumMixSlider": 0,
            "hueRotate": 60, "softClipLowSoft": 10, "contrastHighRange": 0.7,
            "customCurves": {"y": [{"x": 0.2, "y": 0.3}, {"x": 0.8, "y": 0.85}]},
            "window": {"shape": "circle", "size": 60, "pan": 35},
            "qualifier": {"hueCenter": 33.1, "hueWidth": 22},
            "hdrDark": {"exposure": 0.8}, "hdrHighlight": {"exposure": -0.8},
            "hslCurves": {"satVsSat": [{"x": 0.25, "y": 1.4}, {"x": 0.5, "y": 1}]},
            "hslCurveMeta": {"satVsSat": 2}, "colorSlice": {"density": 0.3, "hue": 0.25},
        }
        response = resolve_drx_grade_tiered(live)
        self.assertTrue(response["ok"], response)
        self.assertFalse(response["reopen_verification_required"])
        self.assertEqual(set(response["tier_audit"]["live_verified"]), (set(live) - {"window"}) | {"window.circle"})
        self.assertEqual(response["grade"]["window"]["type"], 1)
        rgb = resolve_drx_grade_tiered({"rgbQualifier": {"rLow": 12, "rHigh": 88}})
        self.assertEqual(rgb["tier_audit"]["live_verified"], ["rgbQualifier"])
        for shape in ("linear", "gradient"):
            response = resolve_drx_grade_tiered({
                "window": {"shape": shape, "softness": 5},
                "lumaQualifier": {"lumLow": 20, "lumHigh": 80},
                "matteFinesse": {"denoise": 10},
                "colorWarper": {"pins": [{"srcX": 0, "srcY": 0, "dstX": 0.1, "dstY": 0.1}]},
            })
            self.assertTrue(response["ok"], response)
            self.assertTrue(response["reopen_verification_required"])
            self.assertEqual(response["tier_audit"]["codec_roundtrip"],
                             ["colorWarper", "lumaQualifier", "matteFinesse", f"window.{shape}"])
            self.assertTrue(any("Resolve 21" in warning for warning in response["warnings"]))

    def test_registry_candidates_require_explicit_opt_in(self):
        candidates = {
            "ofx": {"pluginId": "com.blackmagicdesign.resolvefx.filmgrain", "params": {"grainAmount": 0.4}},
            "window": {"shape": "polygon", "vertices": [{"x": -0.2, "y": -0.2},
                       {"x": 0.2, "y": -0.2}, {"x": 0.1, "y": 0.2}]},
        }
        self.assertEqual(resolve_drx_grade_tiered(candidates)["code"], "EXPERIMENTAL_DRX_BLOCKED")
        permitted = resolve_drx_grade_tiered(candidates, allow_experimental=True)
        self.assertTrue(permitted["ok"], permitted)
        self.assertTrue(permitted["reopen_verification_required"])
        self.assertEqual(permitted["tier_audit"]["registry_candidate"], ["ofx", "window.polygon"])
        self.assertTrue(any("High risk" in warning for warning in permitted["warnings"]))
        self.assertEqual(resolve_drx_grade_tiered(candidates, allow_experimental="true")["code"], "INVALID_DRX_INPUT")
        for malformed in (
            {"temperature": float("inf")}, {"saturation": True}, {"unknown": 1}, {"matteFinesse": {"guess": 50}},
            {"qualifier": {"hueWidth": 10}, "lumaQualifier": {"lumLow": 15}},
            {"customCurves": {"y": [{"x": 0.5, "y": 0.6}, {"x": 0.1, "y": 0.2}]}},
            {"window": {"shape": "polygon", "vertices": [{"x": 0.1, "y": 0.2}]}},
        ):
            with self.subTest(malformed=malformed):
                self.assertEqual(resolve_drx_grade_tiered(malformed, allow_experimental=True)["code"], "INVALID_DRX_INPUT")

    def test_real_codec_and_exclusive_output(self):
        with tempfile.TemporaryDirectory(prefix="phase3-drx-") as directory:
            folder = Path(directory)
            source, output = folder / "original.drx", folder / "new.drx"
            source.write_bytes(b"protected input")
            grade = {"window": {"shape": "circle", "size": 60, "pan": 35, "tilt": 75, "soft1": 5},
                     "saturation": 55, "rgbQualifier": {"rLow": 12, "rHigh": 88}}
            run = lambda path: resolve_drx_grade_tiered(grade, dry_run=False,
                                                       output_drx_path=str(path), source_drx_path=str(source))
            self.assertEqual(run(source)["code"], "OUTPUT_ALIASES_SOURCE")
            alias = folder / "alias.drx"
            os.link(source, alias)
            self.assertEqual(run(alias)["code"], "OUTPUT_ALIASES_SOURCE")
            self.assertTrue(resolve_drx_grade_tiered(grade, output_drx_path=str(output))["ok"])
            self.assertFalse(output.exists())
            result = run(output)
            self.assertTrue(result["ok"], result)
            self.assertTrue(result["codec_roundtrip_passed"])
            self.assertEqual(result["sha256"], sha(output.read_bytes()))
            inspector = subprocess.run([NODE, str(ROOT / "scripts/resolve-local-grade.mjs"), "inspect", str(output)],
                                       cwd=ROOT, capture_output=True, check=False, text=True)
            self.assertEqual(inspector.returncode, 0, inspector.stderr)
            nodes = json.loads(inspector.stdout)["nodes"]
            self.assertEqual(len(nodes), 1)
            self.assertAlmostEqual(nodes[0]["window"]["size"], 60, places=4)
            self.assertAlmostEqual(nodes[0]["window"]["pan"], 35, places=4)
            self.assertEqual(run(output)["code"], "OUTPUT_EXISTS")
            self.assertEqual(source.read_bytes(), b"protected input")

    def test_unannotated_lut_blocked_before_encoding(self):
        with tempfile.TemporaryDirectory(prefix="phase3-drx-lut-") as directory:
            cube = Path(directory) / "unknown.cube"
            data = b"LUT_3D_SIZE 2\n0 0 0\n"
            cube.write_bytes(data)
            contract = hdr_contract("hdr10-pq")
            contract["luts"] = [{"path": str(cube), "sha256": sha(data), "input_space": "sRGB", "output_space": "PQ"}]
            result = resolve_drx_grade_tiered({"saturation": 60}, color_contract=contract)
            self.assertEqual(result["code"], "UNANNOTATED_LUT_FORBIDDEN", result)


class LightroomTailTests(unittest.TestCase):
    SIDECAR = b"""<m:xmpmeta xmlns:m="adobe:ns:meta/" xmlns:r="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
        xmlns:develop="http://ns.adobe.com/camera-raw-settings/1.0/" xmlns:custom="urn:custom">
      <r:RDF><r:Description develop:ProcessVersion="15.4" custom:keep="yes">
        <develop:Look><r:Description develop:Name="Adaptive Color" develop:UUID="keep-uuid">
          <develop:Amount>1.0</develop:Amount><custom:preserve>keep inside profile</custom:preserve>
        </r:Description></develop:Look>
      </r:Description></r:RDF></m:xmpmeta>"""

    def test_hdr_xmp_preserves_nested_profile_and_acr(self):
        with tempfile.TemporaryDirectory(prefix="phase3-lr-hdr-") as directory:
            folder = Path(directory)
            source, acr, raw, output = (folder / name for name in ("photo.xmp", "photo.acr", "photo.dng", "work.xmp"))
            source.write_bytes(self.SIDECAR)
            acr.write_bytes(b"acr opaque bytes")
            raw.write_bytes(b"immutable RAW")
            update = {"crs:HDREditMode": True, "crs:HDRMaxValue": 4.0, "crs:SDRBrightness": -15,
                      "crs:SDRContrast": 12, "crs:PresetAmount": 135, "crs:Look": "Adaptive Color", "crs:Amount": 0.75}
            args = {"mode": "patch-copy", "source_path": str(source), "raw_path": str(raw), "require_acr": True,
                    "output_path": str(output), "updates": update, "delivery_profile": "hdr10-pq",
                    "color_contract": hdr_contract("hdr10-pq")}
            report = lr.hdr_and_profiles(args)
            self.assertTrue(report["ok"], report)
            self.assertTrue(report["color_validation"]["passed"])
            self.assertEqual(report["look"], {"name": "Adaptive Color", "amount": 0.75})
            self.assertEqual(report["process_versions"], ["15.4"])
            self.assertEqual(report["catalog_handoff"]["tool"], "set_develop_settings")
            self.assertIn("toggleHdrEditMode", report["s2_evidence"])
            reread = lr.hdr_and_profiles({"mode": "inspect", "source_path": str(output), "require_acr": True,
                                          "delivery_profile": "hdr-hlg", "color_contract": hdr_contract("hdr-hlg")})
            self.assertEqual(reread["hdr_profile_fields"][0],
                             {"HDREditMode": "True", "HDRMaxValue": "4.0", "SDRBrightness": "-15",
                              "SDRContrast": "12", "PresetAmount": "135"})
            self.assertEqual(reread["look"], report["look"])
            content = minidom.parseString(output.read_bytes())
            self.assertTrue(content.getElementsByTagNameNS(xmp.CRS, "Look").length)
            self.assertIn("keep inside profile", content.toxml())
            self.assertIn("keep-uuid", content.toxml())
            self.assertEqual(output.with_suffix(".acr").read_bytes(), acr.read_bytes())
            self.assertEqual(raw.read_bytes(), b"immutable RAW")
            self.assertEqual(source.read_bytes(), self.SIDECAR)
            with self.assertRaises(FileExistsError):
                lr.hdr_and_profiles(args)

    def test_hdr_guard_rejects_mismatches_and_wrong_target(self):
        with tempfile.TemporaryDirectory(prefix="phase3-lr-guard-") as directory:
            folder = Path(directory)
            source = folder / "source.xmp"
            source.write_bytes(self.SIDECAR)
            alias = folder / "alias.xmp"
            os.link(source, alias)
            args = {"mode": "patch-copy", "source_path": str(source), "output_path": str(alias),
                    "updates": {"crs:Amount": 1.1}}
            with self.assertRaisesRegex(FileExistsError, "aliases"):
                lr.hdr_and_profiles(args)
            args["output_path"] = str(folder / "absent.xmp")
            with self.assertRaisesRegex(ValueError, "HDR delivery contract"):
                lr.hdr_and_profiles({**args, "updates": {"crs:HDREditMode": True}})
            report = lr.hdr_and_profiles({**args, "delivery_profile": "hdr10-pq", "color_contract": hdr_contract("hdr-hlg")})
            self.assertFalse(report["ok"])
            self.assertEqual(report["code"], "DELIVERY_PROFILE_MISMATCH")
            self.assertFalse(Path(args["output_path"]).exists())
            with self.assertRaisesRegex(ValueError, "intended installed Look"):
                lr.hdr_and_profiles({**args, "updates": {"crs:Look": "Unrelated Look"}})
            source.write_bytes(b"<!DOCTYPE x [<!ENTITY unsafe 'value'>]>" + self.SIDECAR)
            with self.assertRaisesRegex(ValueError, "document type"):
                lr.hdr_and_profiles({"mode": "inspect", "source_path": str(source)})

    def test_watch_intake_is_deterministic_and_non_destructive(self):
        with tempfile.TemporaryDirectory(prefix="phase3-lr-watch-") as directory:
            folder = Path(directory)
            raw, tiff = folder / "new.CR3", folder / "seen.tiff"
            raw.write_bytes(b"new RAW")
            tiff.write_bytes(b"prior TIFF")
            (folder / "ignore.jpg").write_bytes(b"not a watched type")
            args = {"mode": "watch_intake", "watch_directory": str(folder),
                    "known_sources": {str(tiff): sha(b"prior TIFF")}, "initial_settings": {"Exposure2012": 0.4}}
            plan = lr.watch_intake(args)
            self.assertFalse(plan["camera_shutter_control"])
            self.assertEqual(len(plan["items"]), 1)
            job = plan["items"][0]
            self.assertEqual(job["source"]["sha256"], sha(raw.read_bytes()))
            self.assertTrue(job["source_immutable"])
            self.assertEqual(job["steps"][0]["tool"], "create_virtual_copies")
            self.assertEqual(job["steps"][1]["target"], "returned_copy_id")
            out = folder / "intake.json"
            lr.watch_intake({**args, "manifest_path": str(out)})
            self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["items"], plan["items"])
            with self.assertRaises(FileExistsError):
                lr.watch_intake({**args, "manifest_path": str(out)})

    def test_print_album_checks_actual_dpi_icc_and_bleed(self):
        from PIL import Image, ImageCms

        with tempfile.TemporaryDirectory(prefix="phase3-lr-print-") as directory:
            folder = Path(directory)
            image, low_dpi, short_bleed, no_icc = (folder / name for name in ("page.tif", "dpi.tif", "bleed.tif", "no-icc.tif"))
            icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
            page = Image.new("RGB", (80, 72), (10, 20, 30))
            page.save(image, dpi=(300, 300), icc_profile=icc)
            page.save(low_dpi, dpi=(300, 299), icc_profile=icc)
            page.save(no_icc, dpi=(300, 300))
            Image.new("RGB", (20, 20)).save(short_bleed, dpi=(300, 300), icc_profile=icc)
            out = folder / "album.json"
            args = {"mode": "print_album_handoff", "images": [str(image)], "trim_width_mm": 4,
                    "trim_height_mm": 4, "bleed_mm": 1, "icc_profile_sha256": sha(icc)}
            receipt = lr.print_album_handoff({**args, "manifest_path": str(out)})
            self.assertEqual(receipt["target_apps"], ["Photoshop", "Acrobat"])
            self.assertEqual(receipt["pages"][0]["minimum_with_bleed_px"], [71, 71])
            self.assertEqual(receipt["pages"][0]["size_px"], [80, 72])
            self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["pages"][0]["image"]["sha256"], sha(image.read_bytes()))
            for path, reason in ((low_dpi, "DPI"), (short_bleed, "bleed"), (no_icc, "ICC")):
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, reason):
                    lr.print_album_handoff({**args, "images": [str(path)]})


if __name__ == "__main__":
    unittest.main()
