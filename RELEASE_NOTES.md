# Comfy Image Atelier 2.0.2 — 一键获取模型资料，恢复旧作品原图操作

## 扫描并获取模型资料

在「模型 / LoRA 管理」中点击「扫描并获取资料」，工作台先扫描本地文件，再通过 LoRA Manager 依次为 LoRA 和 Checkpoint 补齐封面、底模和触发词等资料。可查看进度、取消任务和核对失败项。完成后自动刷新清单，保留手动用途、触发词覆盖和默认权重。

此操作覆盖插件管理的两类完整模型库，可能按文件摘要联网查询并下载预览，不会下载模型权重。只想刷新本地清单时，请选「扫描本地主模型和 LoRA」。获取时请保持页面打开。刷新或关闭页面会停止后续步骤，插件已收到的请求可能继续执行。

## 打开旧作品原图

随机和单图工作台都能在历史批次目录中匹配旧 PNG，修复了部分早期随机作品因提示词差异而无法打开的问题。匹配成功后，可在详情中查看全尺寸原图、定位文件、导出或用作参考图。原图缺失、内容变化或有多个候选时，会保留记录和收藏。详见[旧作品匹配与限制](https://github.com/159159pzy-crypto/comfy-Image-Atelier/blob/2.0.2/docs/guide.md#浏览旧版作品)。

## 已出图但批次仍待核对

修复了部分随机和单图批次在 ComfyUI 已出图后仍停在「待核对」的问题。工作台现在能识别 ComfyUI 执行历史中 LoRA 列表的两种格式，无需更换 LoRA Manager 插件。

如需找回旧批次的结果，请保持原 ComfyUI 运行并保留执行历史。升级工作台后连接原环境，在「队列」中点「重新核对」。核对通过后，如有未发送的任务，可点「从序号 … 继续」。若执行历史已丢失，仅凭 PNG 无法确认批次结果。详见[旧批次恢复步骤](https://github.com/159159pzy-crypto/comfy-Image-Atelier/blob/2.0.2/docs/guide.md#已出图但批次仍待核对)。

## 下载与升级

Windows x64 安装版请选择 `AnimaRandomStudio-Setup-win-x64.exe`。直接运行请选择 `AnimaRandomStudio.exe`，便携 ZIP 内含同一个 EXE。Windows 文件未签名。校验和与构建来源见 `SHA256SUMS.txt` 和 `build-info.json`。

手动升级时，等队列空闲后停止工作台，从旧启动器的托盘菜单选择「退出（保留服务）」，再更换程序。升级前请备份资料目录、缩略图缓存和原来的 ComfyUI 输出文件。从 1.9.0 或更早版本升级，请先阅读[备份与升级指南](https://github.com/159159pzy-crypto/comfy-Image-Atelier/blob/2.0.2/docs/guide.md#备份与升级)。

## 验证与已知限制

本版验证涵盖 2.0.1 旧批次恢复与继续生成、旧作品匹配、模型资料获取与取消、页面刷新、Windows 打包和隔离安装。批次恢复使用隔离资料库和模拟执行回执，资料获取使用模拟资料源。未覆盖所有第三方节点、在线资料服务和真实 GPU 生图升级回退。

已更新 docutils、transformers 等依赖的审计基线。Pillow 13.0.0 的 CVE-2026-137940 暂无上游修复版。工作台未使用受影响的 ImageMath 运算，本版仅对该公告作有条件的例外，详见[依赖审计说明](https://github.com/159159pzy-crypto/comfy-Image-Atelier/blob/2.0.2/docs/dependencies.md#202-依赖审计)。替换启动器不会自动升级已有环境的依赖。
