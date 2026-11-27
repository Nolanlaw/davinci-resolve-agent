---
name: davinci-resolve-agent
description: 通过本机 DaVinci Resolve Studio 21.2 MCP（53 工具）完成无头/本地剪辑、OFX 效果、中英文节点语义调色、三层校准 DRX 调色、Fusion .comp 持久化合成、SmartSwitch 多机位、SAM2 主体追踪、Fairlight 混音与三层物理 DRC 出片。
---

先核对磁盘项目库、项目名、时间线名与外部脚本设置（Local）。所有剪辑与调色操作须在独立工作时间线或备份工程上执行，交付成片必须经 `resolve_verify_deliverable_3layer`（FFmpeg 全帧解码 + NCLC/CICP + EBU R128 响度 + 异常帧检测）闭环核验。

完整架构、53 工具清单与本机配置见 [README.md](README.md) 与 [CHANGELOG.md](CHANGELOG.md)。
