# Comfy Image Atelier 1.8.2 — MOSS-Image 布局创作与随机词池

在单图工作台选择 MOSS-Image，可以先在画布上安排人物、物体和文字的位置，再生成图片。想探索不同搭配时，可以到随机工作台逐人搭配服装，从带封面的母题图集中选择场景和构图。

## MOSS-Image 布局与生成

- 单图与随机工作台都支持 SFT 和 Base。在单图画布拖动布局框即可调整位置与大小，文字内容和外观可分别填写。布局可导入、导出为 JSON，配置视觉 AI 后也可从参考图起草。
- 随机台可切换 Anima 的角色、服装、姿势、背景、表情五池，或 Krea 的人物、服装、母题三卡。两个工作台的文生图均支持双采样和可选的 Spectrum 首轮加速。模型与加速组件可在 Windows 启动器按需准备。

## Krea 2 多人穿搭与母题图集

- 人物、服装和母题各有一张池卡，可独立关闭、随机抽取或固定文本。人物可按行指定，服装可全员同款或逐人换装，也可关闭人物卡，仅用母题生成。
- 内置辞雪沐春的 114 篇带封面母题，包括「晨曦光」80 篇和「白垩光」34 篇。可按图集、题材或作者查找，也可用文件夹整理自己的母题，支持多段正文、模板和 JSON / CSV 导入。

## 批量抽取与历史重放

- 每个随机池独立洗牌，轮换时优先抽取近期没用过的条目。普通批次可跨重启接续近期记录。固定提示词种子，并沿用相同候选、权重与配置，可复现整批的抽取顺序。
- 新五池作品在历史与 PNG 中记录提示词片段的位置。只重抽姿势时，新姿势会替换原位置，保留其余内容的顺序。Krea 2 与 MOSS 三卡作品可按原种子复现、沿用提示词换种子，或按配置整组再抽。

## Windows 启动器

- 支持从秋叶整合包的解压目录、绘世目录或 ComfyUI 源码目录导入，自动识别包内 Python。选择「允许补齐此环境」后可先预览备份空间，中断后继续，必要时按备份恢复。
- 脸部细化插件可识别改名目录、重复启用的副本和 Git 转换过换行符的兼容安装。ComfyUI 或工作台的默认日志被占用或只读时，启动器会改用可写日志并显示其路径。

## Windows x64 下载与升级

- 日常安装或覆盖升级，下载 `AnimaRandomStudio-Setup-win-x64.exe`。升级前请等待生成队列空闲，停止工作台，从托盘退出启动器，再备份整个用户数据目录。安装版默认使用 `%LOCALAPPDATA%/AnimaRandomStudio`。
- 下载 `AnimaRandomStudio.exe` 可直接运行，`AnimaRandomStudio-portable-win-x64.zip` 内含同一份 EXE。
- `SHA256SUMS.txt` 列出三个程序附件的 SHA-256，`build-info.json` 记录版本、构建来源和工作台载荷哈希。

标签发布流程运行 Windows 与 Linux 回归测试、使用模拟 ComfyUI 服务的 Chromium 交互测试和依赖审计，并校验 Windows 发布包、构建来源，以及隔离环境中的安装、修复和卸载。本次发版未单独复验真实 GPU 出图或从 1.8.0 升级后回退的完整流程。[发布工作流](https://github.com/159159pzy-crypto/comfy-Image-Atelier/blob/1.8.2/.github/workflows/launcher.yml)

[使用指南](https://github.com/159159pzy-crypto/comfy-Image-Atelier/blob/1.8.2/docs/guide.md) · [Windows 启动器说明](https://github.com/159159pzy-crypto/comfy-Image-Atelier/blob/1.8.2/launcher/README.md) · [完整更新日志](https://github.com/159159pzy-crypto/comfy-Image-Atelier/blob/1.8.2/CHANGELOG.md)
