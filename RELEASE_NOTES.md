# Comfy Image Atelier 2.0.0 · 本地候选版

- 使用 .NET 10 和 Avalonia 12 重建 Windows 桌面启动器，保留原导航、双服务卡、六步向导、托盘及两种退出方式。
- 单独保存已有环境的启动授权。默认仅连接，可独立授权启动，维护操作仍需选择并确认。
- 改进双层绘世目录识别、工作台隔离、更新恢复和中断提示。模型目录按需建立当次扫描索引，保留下载完整性检查。
- 修复打包遗漏 atelier.svg，更新运行文件校验、依赖锁和 Windows 自动回归。

已有用户请从托盘选择「退出（保留服务）」后再运行新版。同一用户只运行一个启动器。安装包、独立 EXE 与便携 ZIP 沿用原文件名。不要删除原有配置、下载缓存、独立 Python 或工作台数据目录。

[导入与维护](launcher/README.md) · [验收范围及限制](https://github.com/159159pzy-crypto/comfy-Image-Atelier/blob/main/launcher/docs/acceptance-2.0.md)

---

# Comfy Image Atelier 1.9.0 — 共享提示词池与三卡搭配

单图台现在可以直接使用随机台里整理好的人物、服装和母题。用 Krea 2 或 MOSS-Image 批量尝试不同搭配时，可以先固定人物，再让工作台按人数、画幅和服装部位筛选合适的场景。

## 在单图台取词和收藏

- 在画面描述、负面提示词、前缀或后缀中放好光标，打开「提示词池」，点卡片即可插入。再次点击会撤去该次插入。手动修改后的文字会保留，选中的卡片随该模型的单图草稿保存。
- 单图台与随机台共用词条、分组和收藏。Krea 2 可将正文或选中的片段保存为母题，MOSS-Image 可选母题或 Anima 分类。旧 Krea 独立自然语言池已移除，依赖旧池的历史作品仍可用保存的正文原样复现或换种子。

## Krea 2 与 MOSS 三卡搭配

- 114 篇内置母题各有两份正文。关闭人物时使用原文，可单独生成母题中的场景。开启人物时使用组合正文，把所选人物和穿搭写入场景。自建母题也可以分别编辑这两份正文。
- 母题可限制适用人数、横竖画幅和必需服装部位。三卡会显示本次可用数量，抽取时优先避开近期用过的整组搭配。人物和衣物可单独填写自然语言描述，历史详情可查看每人的穿搭与最终提示词。

## 从 1.8.2 升级还可使用

- **离线标签补全。** 内置 343,222 个词条，支持按中文、英文和别名搜索。兼容的 Anima 工作流可用 Ctrl+↑ / ↓ 调整标签权重。可在启动器「设置 → 提示词编辑增强」管理各模型开关和自定义 CSV。
- **作品导出。** 作品详情可下载含生成参数的原图，也可导出抹除元数据的静态图片。作品库支持批量 ZIP 下载。新生成的文件名包含时间和采样种子。
- **LoRA 与资源识别。** 工作台可读取 ComfyUI 加载器中的本地 LoRA 及 rgthree 资料。查看图片参数时可按输出分支核对 LoRA 名称与权重。资源库可手动指定模型用途或恢复自动识别。

## Windows x64 下载与升级

- 日常安装或覆盖升级，下载 `AnimaRandomStudio-Setup-win-x64.exe`。升级前等待生成队列空闲，停止工作台，从托盘退出启动器，再备份用户数据目录。安装版的用户数据默认保存在 `%LOCALAPPDATA%/AnimaRandomStudio`。
- 需要直接运行时，下载 `AnimaRandomStudio.exe`，或解压 `AnimaRandomStudio-portable-win-x64.zip` 后运行其中的 EXE。
- `SHA256SUMS.txt` 提供三个程序附件的 SHA-256 校验值，`build-info.json` 记录版本、构建提交和工作台载荷哈希。

## 验证范围

发布流程检查 Windows 和 Linux 上的 Python 与前端回归、模拟 ComfyUI 的 Chromium 交互、依赖审计、Windows 包完整性，以及隔离目录中的安装、修复和卸载。真实 GPU 出图和从 1.8.2 升级后回退的完整流程尚未单独复验。[本版发布工作流](https://github.com/159159pzy-crypto/comfy-Image-Atelier/blob/1.9.0/.github/workflows/launcher.yml)

[使用指南](https://github.com/159159pzy-crypto/comfy-Image-Atelier/blob/1.9.0/docs/guide.md) · [Windows 启动器说明](https://github.com/159159pzy-crypto/comfy-Image-Atelier/blob/1.9.0/launcher/README.md) · [完整更新日志](https://github.com/159159pzy-crypto/comfy-Image-Atelier/blob/1.9.0/CHANGELOG.md)
