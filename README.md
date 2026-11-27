<div align="center">

# DaVinci Resolve Agent · Creative Studio OS

**Production-grade local MCP server for DaVinci Resolve Studio 21.2.0.6+ — 53 tools, headless `-nogui` Fusion/DRX persistence, i18n color semantics, single-writer daemon & 3-layer FFmpeg physical DRC.**

[![MCP](https://img.shields.io/badge/Protocol-MCP-1f6feb?style=flat-square)](https://modelcontextprotocol.io/)
[![Release](https://img.shields.io/badge/Release-v0.2.0-2da44e?style=flat-square)](https://github.com/Nolanlaw/davinci-resolve-agent/releases/tag/v0.2.0)
[![Host](https://img.shields.io/badge/DaVinci%20Resolve%20Studio-21.2.0.6%2B-ff6b35?style=flat-square)](https://www.blackmagicdesign.com/products/davinciresolve)
[![Live E2E](https://img.shields.io/badge/Headless%20Live%20E2E-8%2F8%20PASS-2da44e?style=flat-square)](#verified-real-host-benchmarks)
[![License](https://img.shields.io/badge/License-All%20Rights%20Reserved-6e7781?style=flat-square)](LICENSE)

**English** · [简体中文](README.zh-CN.md) · [Changelog](CHANGELOG.md) · [Agent Skill](SKILL.md)

---

**Creative Studio OS Suite:**
[Photoshop Agent](https://github.com/Nolanlaw/photoshop-agent) ·
[Lightroom Classic Agent](https://github.com/Nolanlaw/lightroom-classic-agent) ·
[**DaVinci Resolve Agent**](https://github.com/Nolanlaw/davinci-resolve-agent)

</div>

---

## Why DaVinci Resolve Agent?

Community Resolve MCP servers break on non-English UI locales, lose Fusion comps after `-nogui` project reloads, suffer playhead drift when grabbing preview frames, apply uncalibrated DRX parameters blindly, and never run physical FFmpeg/EBU R128 checks on rendered deliverables.

**DaVinci Resolve Agent** integrates a hardened 53-tool MCP stack verified live on **DaVinci Resolve Studio 21.2.0.6 (`-nogui`)**:

| Dimension | Typical Resolve MCP Wrappers | DaVinci Resolve Agent (`v0.2.0`) |
| :--- | :--- | :--- |
| **Resolve 21.2 Native APIs** | Outdated 19/20 bindings; broken Photo Album API | **Native 21.2 suite**: 95+ OFX management, `AnalyzeAudioLevels`, `CopyAttributes`, `SetLeft/RightOffset`, Photo Album `#336` guard + `create_from_photos` bypass |
| **Localized UI Handling** | Hardcoded English node names fail on Chinese UI | **`resolve_describe_grade_i18n`** canonicalizes localized tool names (e.g., `一级平衡` → `primary_balance`) alongside live CDL/LUT readback |
| **Headless `-nogui` Fusion** | Comps vanish after Save/Close/Reopen | **Proven double-reopen persistence** (`ExportFusionComp → Reopen → OpenPage("fusion") → ImportFusionComp → SaveProject`) |
| **Tiered DRX Calibration** | Writes uncalibrated binary fields | **`resolve_drx_grade_tiered`** enforces empirical calibration tiers + blocks unannotated `.cube` LUTs + codec round-trip verification |
| **Zero-Drift Frame Preview** | Grabs shift the timeline playhead | **`resolve_export_frame_fixed`** restores exact playhead TC with zero drift |
| **3-Layer Deliverable DRC** | No render decode or loudness audit | **`resolve_verify_deliverable_3layer`**: full-frame FFmpeg decode, NCLC/CICP tags, black/freeze/color-bar anomaly detection & ITU-R BS.1770 LUFS/True Peak (calibrated to `0.05 LU / 0.01 dB`) |

---

## Architecture

```mermaid
flowchart LR
  Client["AI Client<br/>Claude / Cursor / Codex / Antigravity"] -->|"MCP stdio (53 tools)"| Facade["resolve-mcp-local.py<br/>37 Upstream + 16 Local Pro/Recipe Tools"]
  Facade -->|"Idempotent Job / GPU Lease"| Daemon["Single-Writer Daemon<br/>SQLite WAL · VRAM Arbiter"]
  Facade -->|"DaVinciResolveScript + DRP/DRX"| Host["DaVinci Resolve Studio 21.2 (-nogui / GUI)"]
  Host -->|"Save → Close → Reopen + NVENC Render"| Readback["Native Project Readback<br/>OFX · Fusion .comp · DRX CDL · Playhead TC"]
  Readback -->|"Rendered MP4 / MOV / WAV"| DRC["3-Layer Physical DRC (verify_engine.py + FFmpeg)<br/>Full Decode · NCLC/CICP · Anomaly Scan · EBU R128"]
```

---

## Visual Demo (Pre-Public Media Slot)

> _Repository is currently **Private**. Before any public release, drop 2–3 real workflow visuals or clips here:_
> - `docs/media/demo-smartswitch-multicam.gif` — YuNet wide-angle ranking + SmartSwitch multicam cut & DRP persistence
> - `docs/media/demo-fusion-drx.png` — Headless Fusion `.comp` + tier-1 DRX grade reopen readback
> - `docs/media/demo-3layer-drc.png` — Real NVENC H.264 render passing 84-frame full decode + EBU R128 report

---

## Capability Matrix (53 MCP Tools)

| Layer | Count | Key Capabilities |
| :--- | :---: | :--- |
| **Resolve 21.2 Pro & Verification Tools** | **9** | `resolve_clip_effects_212`, `resolve_timeline_ops_212`, `resolve_photo_album_212`, `resolve_describe_grade_i18n`, `resolve_fusion_comp_builder`, `resolve_drx_grade_tiered`, `resolve_export_frame_fixed`, `resolve_verify_deliverable_3layer`, `resolve_daemon_control` |
| **Commercial Post-Production Workflows** | **7** | `resolve_rank_wide_camera` (YuNet), `resolve_smart_switch`, `resolve_edit_clip_drp` (drpkit), `resolve_track_subject_matte` (SAM 2.1), `resolve_apply_subject_matte`, `resolve_render_vst_stem` (Pedalboard VST3), `resolve_verify_render` |
| **Upstream Resolve MCP Core** | **37** | Project/folder/database management, media pool & storage, timeline/markers/AI/versioning, color groups, gallery stills, Fusion/Fuse/LUT/DCTL, render presets & queue |

---

## 1-Minute Quickstart

### Prerequisites
- **Windows 10/11 (x64)** with **DaVinci Resolve Studio 21.2.0.6+** (`Preferences → System → General → External scripting using: Local`)
- **Python 3.12**, **Node.js 22+**, and **FFmpeg / ffprobe** on `PATH` (or `CREATIVE_FFMPEG_DIR`)

### 1. Install Dependencies
```powershell
python -m pip install -r requirements.txt
```

### 2. Register in Your MCP Client

<details open>
<summary><b>Claude Desktop / Cursor / Antigravity (<code>mcp.config.example.json</code>)</b></summary>

Replace `${CREATIVE_AGENT_ROOT}`, `${PYTHON_BIN}`, and `${NODE_BIN}` with absolute paths (see [mcp.config.example.json](mcp.config.example.json)):

```json
{
  "mcpServers": {
    "creative_resolve": {
      "command": "${PYTHON_BIN}",
      "args": ["-B", "-X", "utf8", "${CREATIVE_AGENT_ROOT}/scripts/resolve-mcp-local.py"],
      "cwd": "${CREATIVE_AGENT_ROOT}",
      "env": {
        "NODE_BIN": "${NODE_BIN}",
        "RESOLVE_MCP_LOG_FILE": "",
        "DAVINCI_RESOLVE_MCP_UPDATE_MODE": "off"
      }
    }
  }
}
```
</details>

<details>
<summary><b>Codex CLI (<code>codex.config.example.toml</code>)</b></summary>

Copy [codex.config.example.toml](codex.config.example.toml) into `~/.codex/config.toml` and replace path placeholders.
</details>

### Environment Variables

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `CREATIVE_FFMPEG_DIR` | No | `PATH` | Directory containing `ffmpeg.exe` & `ffprobe.exe` for Layer 3 DRC |
| `RESOLVE_INSTALL_DIR` | No | Standard Blackmagic path | Custom DaVinci Resolve installation directory |
| `RESOLVE_SCRIPT_API` | No | Standard Blackmagic SDK path | Custom Resolve Scripting `Modules` parent folder |
| `NODE_BIN` | No | `node` | Node.js binary used by the DRX codec & daemon client |
| `DAVINCI_RESOLVE_MCP_UPDATE_MODE` | No | `off` | Disables runtime update network calls |

---

## Verified Real-Host Benchmarks

Measured directly on **Windows x64 + DaVinci Resolve Studio `21.2.0.6` (`-nogui`) + RTX 4060 NVENC + FFmpeg 9.0.2**:

| Verification Suite | Scope | Measured Result |
| :--- | :--- | :--- |
| **Isolated Headless `-nogui` Live E2E** | OFX (95 enumerated, Gaussian Blur reopen/delete), Timeline (`-20.70 LUFS / -4.14 dBTP`, `CopyAttributes`, `SetRightOffset`), Chinese i18n grade, Fusion `.comp` double-reopen, tier-1 DRX reopen (`Saturation=1.34`), zero-drift frames, real NVENC H.264 `1920×1080 24fps bt709` MP4 (84 frames, 0 anomalies, `-21.2 LUFS / -4.2 dBTP`), Photo Album `#336` guard | **8 / 8 PASS** · Production `config.dat` & `dblist.conf` SHA-256 unchanged · 0 stray PIDs |
| **MCP Stdio Surface Benchmark** | 53 tools (`initialize` / `tools/list` / warm recipe call) | Init `5.42s` · List `4.60 ms` · Warm call `6.44 ms` · 163.6 KB schema |
| **Metamorphic & Differential Calibration** | Synthetic anomaly injection (red/black/color-bars/true-peak) + FFmpeg oracle cross-check | **42 / 42 Python PASS** · Loudness delta `0.05 LU`, True Peak delta `0.01 dB` |

---

## Safety Guarantees & Known Boundaries

- **Production Preference Guard**: Isolated E2E verifies `config.dat` and `dblist.conf` SHA-256 unchanged before and after every run.
- **Deliver Context Restoration**: Explicitly re-binds `SetCurrentTimeline()` and `ColorSpaceTag/GammaTag="Rec.709"` before queuing Deliver jobs so Photo Album operations never hijack renders into JPEG stills.
- **Honest Host Boundaries**:
  - `AddToPhotoAlbum` returns `null` in Resolve 21.2 (upstream `#336`); guarded with `PHOTO_ALBUM_EMPTY_RETURN` and bypassed via `create_from_photos`.
  - `RippleDeleteSilence` is not callable in `-nogui` timeline context (recorded honestly as `callable: false`).
  - USD Hydra 2.0 3D scene graphs and full-length feature multi-cam + SAM 2.1 + VST3 chained studio runs are queued for next-stage showcase verification.

---

## Testing

```powershell
# Offline regression + FFmpeg metamorphic/differential calibration
python -m unittest discover -s tests -p "test_*.py"

# Isolated headless -nogui live E2E (close any running Resolve first)
python scripts/spikes/live-e2e-resolve.py --dry-run
python scripts/spikes/live-e2e-resolve.py --out-dir ./runs/live-resolve
```

---

## Roadmap

- [ ] Full-length commercial showcase chaining SmartSwitch + SAM 2.1 + VST3 + HDR10 PQ delivery
- [ ] Cross-app `Lightroom Classic ↔ Photoshop ↔ DaVinci Resolve` live studio pipeline
- [ ] `uvx` packaging & GitHub Actions CI prior to public release

## Third-Party Notices & License

- Third-party open-source dependencies (MIT; optional SAM 2 Apache-2.0) are documented in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and `licenses/`.
- Original code in this private repository is currently **All Rights Reserved** — see [LICENSE](LICENSE).
