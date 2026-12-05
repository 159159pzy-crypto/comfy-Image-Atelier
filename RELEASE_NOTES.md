# Comfy Image Atelier 1.8.6 — CUDA 13.2 托管环境

Windows 启动器新建独立环境时使用 CPython 3.14.10 和 PyTorch 2.15.0 的 CUDA 13.2 构建。预检核对实际选择的 NVIDIA GPU 和驱动能力。构建计划固定 wheel 与校验值，已有托管环境及导入环境继续使用自己的 Python、GPU 依赖和模型库。需要新基线时，在安装向导选择另一个目录创建独立环境。

受管运行时固定 TorchVision 0.29.2、TorchAudio 2.11.1、setuptools 84.2.1 和 PyAV 19.0.2。受支持设备可以独立验证 Triton 3.9 和 NVIDIA VFX 0.2.0.0 的 VSR。DLSS 5 原生组件未通过发布者签名验证，启动器暂停安装和修复该组件，并保留已装环境和旧任务的文件。 [安装指南](launcher/README.md) · [依赖与审计](docs/dependencies.md)

官方 PyAV 和图像反推依赖的 Windows wheel 均携带 FFmpeg 9.0.2。实装审计识别到受新公告影响的原生组件，修复前暂停正式发布。TorchAudio 文件解码还需用通过审计的共享 FFmpeg 与 TorchCodec 组合验收。 [FFmpeg VMD 公告](https://www.cve.org/CVERecord?id=CVE-2026-135710) · [FFmpeg Ogg 公告](https://www.cve.org/CVERecord?id=CVE-2026-135709)

## 此前的离线提示词编辑改进

在单图台、随机台、词条编辑、提示词助手和反推结果中，用中文、英文或别名搜索标签。内置字典收录 343,222 个词条，首次使用即可离线查询。候选右侧显示词典引用数，悬停可查看完整数字。用 ↑、↓ 选择候选，Tab 或 Enter 确认，Esc 关闭。[操作指南](docs/guide.md#离线标签补全)

## 模型与设置

- Anima 默认开启补全，兼容工作流可用 Ctrl+↑ / ↓ 调整当前标签权重，默认步长为 0.1。
- MOSS-Image 在标签模式提供候选，保留布局语法。Krea 2 可在启动器「设置 → 提示词编辑增强」中手动开启。
- 同一设置区可调整中文释义、别名搜索和候选数量，也可导入、移除标签或翻译 CSV。用户字典随工作台数据保存，升级后继续生效。

## 使用 1.8.5 源码

从本仓库运行 `python run.py`，或安装从本版源码构建的 wheel 后运行 `python -m anima_webui`。Windows 启动器可按仓库中的构建说明生成。[源码运行指南](docs/guide.md#源码运行) · [启动器构建说明](launcher/README.md#开发与构建)

1.8.5 还包含作品原图和抹除元数据导出、批量 ZIP、按筛选范围取消词池勾选，以及本地 LoRA 识别和图片参数读取改进。此前的 MOSS-Image 布局与 Krea 2 多人穿搭等更新保留在[完整更新日志](CHANGELOG.md)中。

## 1.8.5 验证范围

本地验收覆盖 Chromium 的五类编辑场景、中文输入法、单步撤销及三种模型的切换。在 ComfyUI 离线的条件下验证了首次查词，并在隔离数据目录中验证了 CSV 错误回滚、移除和恢复默认。本次验收聚焦提示词编辑及启动器更新，不包含完整 GPU 生图流程。
