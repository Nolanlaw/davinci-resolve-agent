# DaVinci Resolve Agent v0.2.0

面向 **DaVinci Resolve Studio 21.2.0.6+** 的专业级本机 MCP 代理与 **Creative Studio OS** 核心工作流。提供 **53 个 MCP 工具**、无头（`-nogui`）自动化支持、中英文节点语义规范化、三层校准 DRX 调色、Fusion `.comp` 双重重开持久化、单写者主机守护进程与三层物理 DRC 交付验收。

## 实机验收结果（DaVinci Resolve Studio 21.2.0.6 `-nogui`）

- **隔离真机全量 E2E（`scripts/spikes/live-e2e-resolve.py`）**：**8/8 全绿通过**，且生产偏好文件 SHA-256 零变动、退出零残留进程：
  1. `resolve_clip_effects_212`：枚举 95 个 OFX，挂载“高斯模糊”，保存并重开工程读回持久化效果后干净删除
  2. `resolve_timeline_ops_212`：`AnalyzeAudioLevels`（`-20.70 LUFS / -4.14 dBTP`）、`CopyAttributes`（`opacity=93.0`）、`SetRightOffset` 精确修剪与恢复
  3. `resolve_describe_grade_i18n`：中文 UI 工具名（“一级平衡”、“饱和度，色相与亮度 混合”）规范化为 canonical ID 并读回 CDL
  4. `resolve_fusion_comp_builder`：`ExportFusionComp` + `ImportFusionComp` 双重重开持久化读回 `Phase4Title` 与 `Phase4Transform`
  5. `resolve_drx_grade_tiered`：生成 tier-1 DRX（1,487B）、实机 `ApplyGradeFromDRX` 并保存重开读回 `Saturation=1.34`
  6. `resolve_export_frame_fixed`：offset 0 与 10 出帧，播放头零漂移且帧间像素差异明确
  7. `resolve_verify_deliverable_3layer`：真实 NVENC H.264 渲染 `1920×1080 24fps bt709` MP4，通过 84 帧全解零异常 + `-21.2 LUFS / -4.2 dBTP` 三层物理 DRC
  8. `resolve_photo_album_212`：实机复现官方 `#336` 保护并验证 `create_from_photos` 成功建册。

## 核心架构与目录

| 模块 | 路径 | 说明 |
| --- | --- | --- |
| MCP 统一入口（53 工具） | `scripts/resolve-mcp-local.py`、`scripts/mcp/resolve_recipes.py` | 暴露上游 + 15 项本地专业工具 |
| Resolve 21.2 专业能力 | `scripts/mcp/resolve_pro_212.py`、`resolve_drx_tiered.py` | OFX、时间线、Photo 相册、i18n 节点语义、Fusion 持久化、三层 DRX |
| 既有影视后期工作流 | `scripts/workflows/resolve/`、`assemble-verified-render.py` | SmartSwitch 多机位、DRP 片段/音频关键帧、Fairlight WAV、SAM2 主体追踪、VST3 离线渲染、彩条修复 |
| 核心物理验证与守护进程 | `scripts/core/verify_engine.py`、`color_pipeline_contract.py`、`scripts/daemon/` | FFmpeg 全帧/NCLC/EBU R128 物理 DRC 与单写者守护进程客户端 |

## 安装与配置

1. 安装 **DaVinci Resolve Studio 21.2+**，在偏好设置中开启 `External scripting using: Local`。
2. 安装 **Python 3.12**、**Node.js 22+** 与带 `ffprobe` 的 **FFmpeg**（设置 `CREATIVE_FFMPEG_DIR` 或加入 `PATH`；非默认 Resolve 路径请设置 `RESOLVE_INSTALL_DIR`）：
   ```powershell
   python -m pip install -r requirements.txt
   ```
3. 复制 [`mcp.config.example.json`](mcp.config.example.json) 或 [`codex.config.example.toml`](codex.config.example.toml)，将 `${CREATIVE_AGENT_ROOT}`、`${PYTHON_BIN}`、`${NODE_BIN}` 替换为本机绝对路径后注册到 MCP 客户端。

## 验证命令

```powershell
# 离线单测 + 蜕变/差分校准（需可用 FFmpeg）
python -m unittest tests/test_core_kernel.py tests/test_edit_resolve_clip.py tests/test_resolve_mcp_local.py tests/test_phase3_tail_and_pipelines.py tests/test_metamorphic_and_differential.py

# 隔离无头真机全量 E2E（需先关闭运行中的 Resolve）
python scripts/spikes/live-e2e-resolve.py --dry-run
python scripts/spikes/live-e2e-resolve.py --out-dir ./runs/live-resolve
```

## 恢复与许可

所有剪辑修改应针对新副本时间线或导出新 DRP；回滚请直接切回原时间线或上一个 DRP。SAM 2.1 与 YuNet 模型权重按需单独下载。第三方许可见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
