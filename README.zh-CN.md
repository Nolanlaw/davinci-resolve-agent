<div align="center">

# DaVinci Resolve Agent · Creative Studio OS

**面向 DaVinci Resolve Studio 21.2.0.6+ 的生产级本机 MCP 服务器 —— 53 个工具、无头 `-nogui` Fusion/DRX 持久化、中英文节点语义规范化、单写者守护进程与三层 FFmpeg 物理 DRC。**

[![MCP](https://img.shields.io/badge/Protocol-MCP-1f6feb?style=flat-square)](https://modelcontextprotocol.io/)
[![Release](https://img.shields.io/badge/Release-v0.2.0-2da44e?style=flat-square)](https://github.com/Nolanlaw/davinci-resolve-agent/releases/tag/v0.2.0)
[![Host](https://img.shields.io/badge/DaVinci%20Resolve%20Studio-21.2.0.6%2B-ff6b35?style=flat-square)](https://www.blackmagicdesign.com/products/davinciresolve)
[![Live E2E](https://img.shields.io/badge/无头实机实测-8%2F8%20全绿-2da44e?style=flat-square)](#实机基准与验证结果)
[![License](https://img.shields.io/badge/License-All%20Rights%20Reserved-6e7781?style=flat-square)](LICENSE)

[English](README.md) · **简体中文** · [更新日志](CHANGELOG.md) · [Agent Skill](SKILL.md)

---

**Creative Studio OS 三仓套件：**
[Photoshop Agent](https://github.com/Nolanlaw/photoshop-agent) ·
[Lightroom Classic Agent](https://github.com/Nolanlaw/lightroom-classic-agent) ·
[**DaVinci Resolve Agent**](https://github.com/Nolanlaw/davinci-resolve-agent)

</div>

---

## 为什么选择 DaVinci Resolve Agent？

常见社区达芬奇 MCP 在中文 UI 节点名下失效、无头 `-nogui` 重开工程后 Fusion 合成丢失、抓帧审视会漂移播放头、盲写未校准 DRX 字段，且不对渲染成片执行物理级 FFmpeg 与响度验收。**DaVinci Resolve Agent** 在真实 **DaVinci Resolve Studio 21.2.0.6 (`-nogui`)** 上打通了 53 工具完整生产栈：

| 对比维度 | 普通社区达芬奇 MCP | DaVinci Resolve Agent (`v0.2.0`) |
| :--- | :--- | :--- |
| **Resolve 21.2 原生能力** | 停留 19/20 旧接口；Photo 相册踩坑 | **原生 21.2 全套**：95+ OFX 管理、`AnalyzeAudioLevels`、`CopyAttributes`、`SetLeft/RightOffset`、Photo 相册 `#336` 保护 + `create_from_photos` 绕行 |
| **中文界面适配** | 硬编码英文工具名在中文版报错 | **`resolve_describe_grade_i18n`** 自动把本地化工具名（如 `一级平衡` → `primary_balance`）规范化并读回实时 CDL/LUT |
| **无头 `-nogui` Fusion 持久化** | 重开工程后 Fusion 合成清空 | **已实测的双重重开闭环**（`ExportFusionComp → 重开 → OpenPage("fusion") → ImportFusionComp → SaveProject`） |
| **三层校准 DRX 调色** | 盲写未校准二进制节点参数 | **`resolve_drx_grade_tiered`** 依据实测校准表分级准入 + 拦截无声明 `.cube` LUT + 编解码往返校验 |
| **零漂移定帧审视** | 抓帧导致时间线播放头移位 | **`resolve_export_frame_fixed`** 严格恢复原播放头时间码，零漂移 |
| **三层成片物理 DRC** | 无解码与响度硬门禁 | **`resolve_verify_deliverable_3layer`**：FFmpeg 全帧解码、NCLC/CICP 色彩信令、黑帧/冻结/彩条检测与 EBU R128 响度（经校准误差 `0.05 LU / 0.01 dB`） |

---

## 系统架构

```mermaid
flowchart LR
  Client["AI 客户端<br/>Claude / Cursor / Codex / Antigravity"] -->|"MCP stdio（53 工具）"| Facade["resolve-mcp-local.py<br/>37 上游 + 16 本地专业/配方工具"]
  Facade -->|"幂等作业 / GPU 租约"| Daemon["单写者守护进程<br/>SQLite WAL · VRAM 仲裁"]
  Facade -->|"DaVinciResolveScript + DRP/DRX"| Host["DaVinci Resolve Studio 21.2 (-nogui / GUI)"]
  Host -->|"保存 → 关闭 → 重开 + NVENC 渲染"| Readback["原生工程回读<br/>OFX · Fusion .comp · DRX CDL · 播放头 TC"]
  Readback -->|"成品 MP4 / MOV / WAV"| DRC["三层物理 DRC (verify_engine.py + FFmpeg)<br/>全帧解码 · NCLC/CICP · 异常帧扫描 · EBU R128"]
```

---

## 视觉演示区（公开前预留）

> 当前仓库为 **Private 私有状态**，公开前可在此放入 2–3 组实测截图或演示 GIF：
> - `docs/media/demo-smartswitch-multicam.gif` —— YuNet 宽景排序 + SmartSwitch 多机位切点与 DRP 持久化
> - `docs/media/demo-fusion-drx.png` —— 无头 Fusion `.comp` + tier-1 DRX 调色重开回读
> - `docs/media/demo-3layer-drc.png` —— 真实 NVENC H.264 渲染通过 84 帧全解 + EBU R128 验收报告

---

## 能力矩阵（53 MCP 工具）

| 层级 | 数量 | 核心能力 |
| :--- | :---: | :--- |
| **Resolve 21.2 专业与验收工具** | **9** | `resolve_clip_effects_212`、`resolve_timeline_ops_212`、`resolve_photo_album_212`、`resolve_describe_grade_i18n`、`resolve_fusion_comp_builder`、`resolve_drx_grade_tiered`、`resolve_export_frame_fixed`、`resolve_verify_deliverable_3layer`、`resolve_daemon_control` |
| **商业影视后期工作流** | **7** | `resolve_rank_wide_camera`（YuNet）、`resolve_smart_switch`、`resolve_edit_clip_drp`（drpkit）、`resolve_track_subject_matte`（SAM 2.1）、`resolve_apply_subject_matte`、`resolve_render_vst_stem`（Pedalboard VST3）、`resolve_verify_render` |
| **上游 Resolve MCP 核心** | **37** | 工程/文件夹/数据库管理、媒体池与存储、时间线/标记/AI/版本管理、调色组、画廊静帧、Fusion/Fuse/LUT/DCTL、渲染预设与队列 |

---

## 1 分钟快速上手

### 环境要求
- **Windows 10/11 (x64)** + **DaVinci Resolve Studio 21.2.0.6+**（偏好设置中开启 `External scripting using: Local`）
- **Python 3.12**、**Node.js 22+** 与带 `ffprobe` 的 **FFmpeg**（加入 `PATH` 或设置 `CREATIVE_FFMPEG_DIR`）

### 1. 安装依赖
```powershell
python -m pip install -r requirements.txt
```

### 2. 配置 MCP 客户端

<details open>
<summary><b>Claude Desktop / Cursor / Antigravity（参考 <code>mcp.config.example.json</code>）</b></summary>

将 `${CREATIVE_AGENT_ROOT}`、`${PYTHON_BIN}`、`${NODE_BIN}` 替换为本机绝对路径：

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
<summary><b>Codex CLI（参考 <code>codex.config.example.toml</code>）</b></summary>

复制 [codex.config.example.toml](codex.config.example.toml) 到 `~/.codex/config.toml` 并替换路径占位符。
</details>

### 环境变量

| 变量名 | 必填 | 默认值 | 说明 |
| :--- | :---: | :--- | :--- |
| `CREATIVE_FFMPEG_DIR` | 否 | `PATH` | 含 `ffmpeg.exe` / `ffprobe.exe` 的目录（用于 Layer 3 物理 DRC） |
| `RESOLVE_INSTALL_DIR` | 否 | Blackmagic 默认路径 | 自定义 DaVinci Resolve 安装目录 |
| `RESOLVE_SCRIPT_API` | 否 | Blackmagic 默认 SDK | 自定义 Resolve Scripting `Modules` 上级目录 |
| `NODE_BIN` | 否 | `node` | DRX 编解码器与守护进程客户端使用的 Node.js |
| `DAVINCI_RESOLVE_MCP_UPDATE_MODE` | 否 | `off` | 禁止运行时联网检查更新 |

---

## 实机基准与验证结果

在 **Windows x64 + DaVinci Resolve Studio `21.2.0.6` (`-nogui`) + RTX 4060 NVENC + FFmpeg 9.0.2** 上实测：

| 验证套件 | 覆盖范围 | 实测数据 |
| :--- | :--- | :--- |
| **隔离无头 `-nogui` 真机 E2E** | 95 个 OFX（高斯模糊重开持久化/删除）、时间线（`-20.70 LUFS / -4.14 dBTP`、`CopyAttributes`、`SetRightOffset`）、中文节点名规范化、Fusion `.comp` 双重重开、tier-1 DRX 重开（`Saturation=1.34`）、零漂移定帧、真实 NVENC H.264 `1920×1080 24fps bt709` MP4（84 帧零异常，`-21.2 LUFS / -4.2 dBTP`）、Photo 相册 `#336` 保护 | **8 / 8 全绿** · 生产 `config.dat` 与 `dblist.conf` 哈希零变动 · 零残留进程 |
| **MCP Stdio 表面基准** | 53 工具（初始化 / 列举 / 热调用） | 初始化 `5.42s` · 列举 `4.60 ms` · 热调用 `6.44 ms` · 163.6 KB schema |
| **蜕变与差分神谕校准** | 合成红帧/黑帧/彩条/超峰值注入 + FFmpeg 独立差分核对 | **42 / 42 Python 通过** · 响度误差 `0.05 LU`、真峰值误差 `0.01 dB` |

---

## 安全守则与客观边界

- **生产偏好零污染**：隔离 E2E 在运行前后对 `config.dat` 与 `dblist.conf` 做 SHA-256 守卫校验。
- **交付渲染上下文恢复**：排队渲染前显式重新绑定 `SetCurrentTimeline()` 并传入 `ColorSpaceTag/GammaTag="Rec.709"`，杜绝 Photo 相册切换 Deliver 上下文导致输出静帧。
- **诚实的宿主边界**：
  - Resolve 21.2 `AddToPhotoAlbum` 存在上游 `#336` 空返回缺陷，已内置 `PHOTO_ALBUM_EMPTY_RETURN` 检测并通过 `create_from_photos` 绕行。
  - `RippleDeleteSilence` 在 `-nogui` 时间线上下文不可调用，测试与回执如实记录为 `callable: false`。
  - USD Hydra 2.0 3D 合成与长片级多机位 + SAM 2.1 + VST3 串联列为后续商业重型样片验收项。

---

## 运行测试

```powershell
# 离线回归 + FFmpeg 蜕变/差分校准
python -m unittest discover -s tests -p "test_*.py"

# 隔离无头 -nogui 真机全量 E2E（请先关闭运行中的 Resolve）
python scripts/spikes/live-e2e-resolve.py --dry-run
python scripts/spikes/live-e2e-resolve.py --out-dir ./runs/live-resolve
```

---

## 第三方声明与版权许可

- 上游第三方开源组件（MIT；可选 SAM 2 为 Apache-2.0）详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 与 `licenses/`。
- 本私有仓库自研代码当前保留全部权利（**All Rights Reserved**），详见 [LICENSE](LICENSE)。
