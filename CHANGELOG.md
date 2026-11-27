# Changelog

## v0.2.0 (2026-11-27) — Creative Studio OS & DaVinci Resolve Studio 21.2 全栈升级

### 新增能力
- **53 工具统一 MCP 界面（`scripts/resolve-mcp-local.py`）**：整合上游 `davinci-resolve-mcp` 能力与 15 项本地专业配方工具：
  - `resolve_clip_effects_212`（Resolve 21.2 原生 95+ OFX 枚举、挂载、保存重开持久化核对与删除）
  - `resolve_timeline_ops_212`（ITU-R BS.1770 `AnalyzeAudioLevels`、`CopyAttributes` 属性复制、`SetLeft/RightOffset` 精确修剪与上下文守卫）
  - `resolve_photo_album_212`（Resolve 21.2 Photo 页面相册管理，内置官方 `#336` `AddToPhotoAlbum` 空返回检测与 `create_from_photos` 绕行路径）
  - `resolve_describe_grade_i18n`（中/英文 UI 节点工具名自动规范化为 canonical ID + CDL/LUT 读回）
  - `resolve_fusion_comp_builder`（确定性 Fusion DAG 构建与 `ExportFusionComp` / `ImportFusionComp` 双重重开持久化闭环）
  - `resolve_drx_grade_tiered`（基于实测校准表的三层 DRX 调色准入 + 未标注 LUT 拦截 + 编解码往返校验）
  - `resolve_export_frame_fixed`（零播放头漂移定帧审视）
  - `resolve_verify_deliverable_3layer`（FFmpeg 全帧解码 + NCLC/CICP 色彩信令 + 黑帧/冻结/彩条异常检测 + EBU R128 LUFS/TruePeak 物理 DRC）
  - `resolve_daemon_control`（单写者主机守护进程与 VRAM 仲裁控制）
  - 完整收编既有商业工具：`resolve_rank_wide_camera`、`resolve_smart_switch`、`resolve_edit_clip_drp`、`resolve_track_subject_matte`、`resolve_apply_subject_matte`、`resolve_render_vst_stem`、`resolve_verify_render`。
- **核心内核与蜕变/差分校准**：新增 `scripts/core/verify_engine.py`、`color_pipeline_contract.py`、`scripts/daemon/daemon_client.py` 及 `tests/test_metamorphic_and_differential.py`（经 FFmpeg 9.0.2 校准，响度误差 0.05 LU、真峰值 0.01 dB）。
- **无头隔离真机全量 E2E（`scripts/spikes/live-e2e-resolve.py`）**：在真实 DaVinci Resolve Studio 21.2.0.6（`-nogui`）跑通 **8/8 全绿**，含真实 NVENC H.264 成片（`1920×1080, 24 fps, yuv420p, bt709, tv`，84 帧零异常，`-21.2 LUFS / -4.2 dBTP`），生产偏好 SHA-256 零变动，退出零残留进程。

### 关键修复
- 解决 `-nogui` 模式下 Fusion 合成重开丢失问题：采用经验证的 `ExportFusionComp` → 重开工程 → `OpenPage("fusion")` → `ImportFusionComp` → `SaveProject` 持久化闭环。
- 解决 Photo 相册切换 Deliver 渲染上下文导致输出 JPEG 静帧的问题：交付渲染前显式 `SetCurrentTimeline()` 并传入 `ColorSpaceTag="Rec.709"` / `GammaTag="Rec.709"`。
- 明确隔离并实测记录 Resolve 21.2 `#336`（`AddToPhotoAlbum` 返回 null）与 `-nogui` 下 `RippleDeleteSilence` 不可调用的客观边界。
