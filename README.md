# DaVinci Resolve Agent

Windows 本机达芬奇工作流。针对 DaVinci Resolve Studio 21.2.0.6 验证。通过 Resolve Scripting 创建和编辑原生时间线，DRP 保留机位、音轨和可继续修改的对象。FFmpeg 用于素材检查和交付质检。

## 设置

1. 安装并启动已有的 Resolve Studio，在偏好设置中把 External scripting using 设为 Local。可以用 Resolve 的 `-nogui` 启动已设置好的工作环境。
2. 使用 Python 3.12 和带 FFprobe 的 FFmpeg。设置 `FFMPEG_BIN` 为 FFmpeg 的 bin 文件夹，或者把它加入 PATH。非默认安装位置请设置 `RESOLVE_INSTALL_DIR`。如需手动指向脚本 SDK，设置 `RESOLVE_SCRIPT_API` 为含 `Modules` 的文件夹。
3. 使用独立的磁盘项目库。DRP 编辑需 `python -m pip install -r requirements.txt`。Agent 也可以按需启用固定版 `davinci-resolve-mcp@5.2.2` 的查询、标记和时间线工具。请从已关闭其他渲染任务的本机 Resolve 开始。

## 工作流

| 任务 | 入口 |
| --- | --- |
| 已同步双机位或多机位自动切换 | `scripts/workflows/resolve/resolve-smart-switch.py` |
| 指定一段的机位或对音频片段写音量曲线 | `scripts/workflows/resolve/edit-resolve-clip.py` |
| Fairlight 原生 24 位／48 kHz WAV | `scripts/workflows/resolve/export-fairlight-wave.py` |
| 按同一时间线收集原生候选视频 | `scripts/workflows/resolve/render-candidates.py` |
| 帧级检查，自动处理有多数一致帧的移动彩条 | `scripts/check-resolve-frames.py`、`scripts/assemble-verified-render.py` |
| 本机宽景候选建议 | `scripts/workflows/resolve/rank-wide-camera.py` |
| 本机主体追踪、可编辑 Fusion 合成 | `track-subject-matte.py`、`apply-subject-matte.py` |
| VST3 离线效果音轨 | `scripts/workflows/resolve/render-vst-stem.py` |

```powershell
python scripts/workflows/resolve/resolve-smart-switch.py --library 'Agent Local' --project 'Interview project' --timeline 'Synced master' --output-timeline 'SmartSwitch v1' --wide-angle 'Angle 3' --wide-frequency high --drp .\output\interview-v1.drp
python scripts/workflows/resolve/export-fairlight-wave.py --library 'Agent Local' --project 'Interview project' --timeline 'SmartSwitch v1' --out .\output\mix-v1.wav
python scripts/workflows/resolve/render-candidates.py 'Agent Local' .\output\candidates 'Interview project' 'SmartSwitch v1' 'interview' 5 no-captions
python scripts/assemble-verified-render.py --help
```

同一访谈先验证各机位的同期声和时间码。SmartSwitch 接受 Resolve 里显示的宽景角度名。以命令输出的时间线名、有变化的切点和重开的机位为准。自动宽景需逐素材核验。DRP 修改使用新文件，导入后保存、重开并检查播放。

Fairlight 复用 drpkit 的混音器读写，使用固定版支持的轨道与总线参数。片段音量关键帧与音轨、总线一起保留。任意第三方插件参数和轨道自动化曲线需要各自兼容性验证。

主体遮罩需要 [固定版 SAM 2](https://github.com/facebookresearch/sam2/tree/2b90b9f5ceec907a1c18123530e92e794ad901a4)、兼容的 PyTorch 及 `pillow`、`numpy`。下载 [官方 SAM 2.1 tiny 权重](https://dl.fbaipublicfiles.com/segment_anything_2/092824/sam2.1_hiera_tiny.pt)，SHA-256 为 `7402e0d864fa82708a20fbd15bc84245c2f26dff0eb43a4b5b93452deb34be69`。每次追踪一镜，用 0–1000 的矩形坐标种下第一帧提示。挑选关键帧检查边缘和遮挡，再用于合成。

用 `rank-wide-camera.py --model` 调用本机 [YuNet](models/yunet-source.json)，基于多帧里的脸数和面积推荐宽景。接着把建议的实际角度显示名传给 SmartSwitch，复核原生切点。

`apply-subject-matte.py` 把 PNG 序列组装成原生 Fusion 节点，另存 DRP 和原生合成预览。需要保留原始镜头和 PNG 序列作为工程媒体。它面向从第一帧开始的单镜头，长镜头建议先拆成多个测试段。

VST3 路径使用 `python -m pip install pedalboard==0.9.26`。Windows 传入插件包中的 `Contents/x86_64-win` 插件文件，先用 `--list` 读原始参数。结果为时间对齐的 24 位、48 kHz 立体声音频，可作为独立 FX 轨导入原生工程。实测使用 [Dragonfly Early Reflections 3.2.10](https://github.com/michaelwillis/dragonfly-reverb/releases/tag/3.2.10)。

遇到输出彩条先比较原片与多次原生渲染。只有不同次数的渲染互相印证时才用帧修复，保留原音频并用完整解码验证交付件。测试覆盖 24 fps Rec.709 原生输出和 30000/1001 的 10 位 PQ、HLG 测试片。10 位走显式 `--color-mode hdr10-pq` 或 `--color-mode hdr-hlg`，同时复核交付所需的母版和动态 HDR 元数据。来源包括 [Blackmagic SmartSwitch 参考](https://documents.blackmagicdesign.com/SupportNotes/DaVinci_Resolve_20_New_Features_Guide.pdf) 和 [移动彩条的社区复现](https://creativecow.net/forums/thread/color-stripe-appears-on-some-frames-in-exported-vi/)。

## 恢复

撤回某次修改时使用原时间线或上一个 DRP。将结果移动到新电脑时保留素材的相对位置，按 Resolve 的重链接流程恢复。项目和模型文件由使用者单独管理。各来源许可见 [Third-party notices](THIRD_PARTY_NOTICES.md)。