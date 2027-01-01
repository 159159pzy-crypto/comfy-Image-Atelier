# 依赖说明

MOSS-Image 的 Base 和 SFT 使用同一份 Qwen3.5 编码器与 FLUX.2 小 VAE。启动器为两个主权重分别校验 SHA-256，记录共享依赖。MOSS 需要原生支持 `CLIPLoader(type=moss_image)`、FLUX.2 latent 和跳层引导的 ComfyUI。普通采样和 bicubic 双采可以直接使用，首轮 Spectrum 加速按需安装，选择 Sesqui 潜空间放大时额外准备 Flux2 格式的权重。[模型清单](../launcher/manifests/model-manifest.json) · [运行时清单](../launcher/manifests/launcher-manifest.json)

安装器支持 [SesquiLSR](https://github.com/LoganBooker/SesquiLSR)、[Forbidden Vision](https://github.com/luxdelux7/ComfyUI-Forbidden-Vision)、[RES4LYF](https://github.com/ClownsharkBatwing/RES4LYF)、[NVIDIA RTX VSR Pro](https://github.com/whmc76/ComfyUI-NVIDIA-RTX-VSR-Pro) 和 [DLSS5-Comfyui](https://github.com/storyAura/DLSS5-Comfyui)。依赖以工作台实际提交的图为准；原始工作流专用的自动补全、订阅管理和图像选择器不作为本项目必装项。新建 Anima 环境默认准备基础三件套与 Sesqui；SeedVR2、脸部细化等增强功能按需选装。当前集成脸部节点使用检测与分割模型，独立神经校正器不列入默认组。

SeedVR2 使用 ComfyUI 原生节点，提供 3B INT8 与 7B Sharp INT8 两个选装变体，VAE 按内容去重并兼容上游另名。像素高清的 Remacri 和 AnimeSharp 也由模型清单管理。模型大小、SHA-256、固定来源提交、署名及许可见 `launcher/manifests/model-manifest.json`；官方下载校验与实际功能就绪分开判断。完整功能准备会补齐插件与运行库，单独下载模型不会隐式安装插件。

工作台运行需求直接读取实际 `AppRoot/pyproject.toml`，参与联合解析、缓存身份和安装后校验。导入预检通过 `importlib.metadata` 检查版本、环境条件、递归需求及约束；不加载 GPU 或插件模块。启动器内嵌私有 packaging 26.0，仅用于解析，不安装到用户环境；上游来源与许可证保存在 `launcher/vendor/packaging-UPSTREAM.txt` 和随包第三方说明中。

`launcher/manifests/nvidia-runtime.json` 保存官方 NVIDIA VFX wheel、VC++ 运行库、7-Zip 和 DLSS 原生文件的来源、大小及 SHA-256；Python 3.10/3.11 使用对应 ABI，3.12 及以上使用已验证的 abi3 wheel。声明 `nvidia-vfx` 的节点依赖经临时需求文件改写为固定官方 wheel，不修改节点的原始依赖文件，不启用全局附加索引。支持硬件在安装阶段完成原生运行文件准备和实际 GPU 调用验证。兼容补丁及验证脚本嵌入单 EXE，模型与 GPU 运行资产不随 EXE 再分发。

AI 重写、视觉反推和 MOSS 布局任务复用工作台的 aiohttp 异步客户端，支持 OpenAI 兼容 Chat Completions 与 Ollama 原生聊天接口。MOSS 文字生成布局使用文本模型，识别参考图布局使用视觉模型。密钥保护使用 Windows DPAPI。无需安装 Prompt Assistant 节点或额外常驻服务。

图像反推的本地读取适配自 MIT 许可的 [Stable Diffusion Prompt Reader v1.3.5](https://github.com/receyuki/stable-diffusion-prompt-reader/commit/1a499becb0a88fd28ac3e4e09bd8917ce95c9629)，仅包含元数据读取部分，使用现有 Pillow，不安装上游 GUI、Tk 或旧版 Pillow。随源码和应用负载保留来源、许可及本地适配说明。

本地标签识别使用可选的 [ComfyUI-WD-Timm-Tagger](https://github.com/bedovyy/ComfyUI-WD-Timm-Tagger)，在 ComfyUI 环境中运行。新安装检查节点官方默认分支的最新提交并固定到安装计划；八个预设模型包的来源版本、文件校验和及各自许可保存在 `anima_webui/tagger-models.json`，由网页检测和启动器下载共用。模型按需单独下载，不包含在启动器安装包中。该节点所需 `timm`、`huggingface_hub` 使用现有 ComfyUI 依赖管理，不加入轻量网页服务依赖。模型包中的额外架构文件同样锁定版本并校验，完整性检测本身不导入或执行它们。

新建环境锁定 Python 3.11.9、[PyTorch 2.13.0](https://download.pytorch.org/whl/cu130/torch/)、TorchVision 0.28.0 和 [TorchAudio 2.11.0](https://github.com/pytorch/audio)，三者均使用 CUDA 13.0 的 Windows x64 wheel。按 [NVIDIA 的 CUDA 13 驱动要求](https://docs.nvidia.com/cuda/archive/13.0.0/cuda-toolkit-release-notes/index.html)，新计划需要 580 系列或更高驱动，并按轮包支持的架构检查显卡计算能力至少为 7.5。续装保留原计划与下载摘要，旧 CUDA 12.8 计划仍检查 570.65 下限。导入、更新和补装不替换已有 GPU 版本。若安装计划、版本记录与原环境不符，先恢复相应记录或用原安装方式修复。

ComfyUI 从官方最新稳定 Release 解析并在安装计划中锁定完整提交，新安装及补齐缺失节点在检查阶段解析官方默认分支的最新提交，并随计划冻结；运行清单中的提交作为审计基线保留，不用于覆盖已存在节点。目标版本的 `requirements.txt`、`manager_requirements.txt` 与已启用节点的依赖一起解析和安装，保留 GPU 约束，保存实际依赖快照供恢复使用。快照包含节点依赖及嵌套 `-r` / `-c` 文件指纹，解析和安装共用 pip 缓存；已有旧缓存布局仍可读取。清单中的历史全量 Python 锁用于基线审计，不能代替目标 ComfyUI 版本的依赖解析。

自动下载的模型与工具校验大小及 SHA-256。ModelScope 来源按文件保存独立提交，只有与原文件校验信息一致的副本才加入候选；没有映射时回退其他源。`launcher/manifests/runtime-dependencies.json` 单独锁定可选 `triton-windows` wheel，按 Python ABI、Torch 与 GPU 能力选择；安装后验证真实 GPU kernel。该可选项不会修改导入环境的 Torch。节点依赖完成记录绑定源码、依赖文本及解释器身份，不能依靠旧标记跳过新增依赖。自定义下载源需要用户自行信任。

`python scripts/audit_dependencies.py --output output/dependency-audit.json` 审计托管运行时的锁定依赖。CUDA 轮包使用去掉本地构建后缀的上游版本查询。未审核的公告、跳过扫描或覆盖不全都会阻止通过。检查仅覆盖本次解析的依赖。

源码运行的依赖范围来自 `pyproject.toml`，与托管运行时的锁定版本分开检查。先在独立虚拟环境安装 `pip-audit`，再运行 `python scripts/audit_dependencies.py --source --output output/source-dependency-audit.json`。该模式解析当前可安装的运行依赖及传递依赖。两种审计均已接入 CI，报告作为构建附件保存；跳过扫描、扫描不完整或网络失败不算通过。源码审计表示新安装的解析结果，不能替代对用户已安装环境的盘点。

1.1.0 把 aiohttp 下限及托管锁定版本提升至 **3.14.5**，包含 3.14.4 的资源耗尽、初始请求超时及 Secure Cookie 修复，以及后续 WebSocket 兼容修复；参见 [上游更新日志](https://docs.aiohttp.org/en/stable/changes.html) 和 [资源耗尽公告](https://github.com/aio-libs/aiohttp/security/advisories/GHSA-2g87-pp6c-29x5)。Pillow 下限与托管图片处理基线统一为 **12.3**，multidict 保持 **6.9.1**。源码升级需要重新安装依赖；若既有 ComfyUI 环境有冲突，请使用独立工作台虚拟环境，不要忽略依赖冲突。旧版 ZIP 不会因源码清单变更自动更新。

2026-11-15 将托管审计基线的 Soup Sieve 从 **2.9.2** 升级至 **4.1.1**，覆盖 CVE-2026-126190、CVE-2026-126191、CVE-2026-126192、CVE-2026-126193 的选择器匹配、正则回溯和递归问题，参见 [上游安全公告](https://github.com/facelessuser/soupsieve/security/advisories/GHSA-mmhr-3c5m-f64f) 和 [4.1.1 发布说明](https://github.com/facelessuser/soupsieve/releases/tag/4.1.1)。该版本要求 Python 3.11.5 及以上，兼容托管 Python 3.11.9。未增加审计例外；此基线变更不会自动更新已有 ComfyUI 环境中的依赖。

Soup Sieve 从 3.0 起默认使用更严格的选择器规则，旧的复杂 `:has()` 表达式可能需要调用方适配；参见 [上游 API 说明](https://facelessuser.github.io/soupsieve/api/#soupseivenostrict)。本项目不全局放宽该规则，第三方节点升级仍需按其实际选择器验证。

包内 `THIRD-PARTY-NOTICES.txt` 与 `third-party-packages.json` 列出启动器、运行时和构建依赖的版本及许可，并说明并非所有列出的包都被再分发。模型、ComfyUI 和额外节点不在启动器 ZIP 中，使用时遵循各自许可。

1.3.1 将托管 filelock 升级至 **4.2.1**、setuptools 升级至 **84.1.0**，处理发布审计中发现的锁文件与 Windows wheel 安装路径问题。参见 [filelock 4.2.1 发布说明](https://github.com/tox-dev/filelock/releases/tag/4.2.1) 和 [setuptools 安全公告](https://github.com/advisories/GHSA-xmj3-9gf7-h52w)。未增加审计例外；旧环境的已安装依赖不会因替换启动器 EXE 自动升级。

1.2.0 将源码图片处理下限和托管 Pillow 升级至 **13.0.0**，包含 [Pillow 13.0.0 安全修复](https://pillow.readthedocs.io/en/stable/releasenotes/13.0.0.html)。同时将托管 Brotli、certifi、GitPython 分别升级至 **1.2.1**、**2026.10.19**、**3.2.1**，修复本次发布审计发现的问题。没有扩大审计例外；既有环境仍需按其依赖约束更新，不能仅凭更新启动器认定原环境依赖已升级。

1.5.0 将托管审计基线的 hydra-core 从 **1.3.7** 升级至 **1.3.8**，修复通过 `instantiate()` 调用不安全 PyYAML 加载入口的问题，参见 [安全公告 GHSA-wf6j-7hvr-gr93](https://github.com/advisories/GHSA-wf6j-7hvr-gr93) 和 [Hydra 1.3.8 发布说明](https://github.com/hydra-ecosystem/hydra/releases/tag/v1.3.8)。该补丁版的依赖范围与 1.3.7 相同，继续兼容清单中的 OmegaConf 2.3.1。没有增加审计例外；此清单变更不会自动升级已有 ComfyUI 环境，任意第三方配置仍不应视为可信代码。

## 2.0.2 依赖审计

托管审计基线将 docutils 更新至 0.23.2、transformers 更新至 5.27.1，并同步调整 Hugging Face Hub、diffusers、tokenizers 及其关联依赖。此清单用于审计，已有环境的依赖不会随启动器自动升级。

源码与托管清单均保留 **Pillow 13.0.0** 的一条已审核公告 [CVE-2026-137940](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)。截至 2026-12-26，PyPI 未列出修复版本。该问题涉及 ImageMath 对有符号整数像素做除法或取余，可能使调用进程退出。工作台没有使用这项运算。外部 ComfyUI 和第三方节点有各自的代码路径，处理不可信图片前应单独核对。

例外仅适用于 2.0.2 的上述版本和公告。两份原始报告保留该记录，日志单独列出。若公告已提供修复版、版本或公告标识变化，或在工作台 Python 源码中检出 ImageMath 或 _imagingmath 引用，检查将重新拦截。其他公告仍会阻止发布。

## 2.1.0 依赖审计

2027-01-01 重新核对了 153 项托管依赖和 11 项源码运行依赖。两份报告均仅列出 **Pillow 13.0.0** 的 [CVE-2026-137940](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)。上游尚未提供修复版，工作台 Python 源码未使用受影响的 ImageMath 运算。已有环境的依赖不会随启动器自动升级，外部 ComfyUI 和第三方节点须单独核对。

本次例外仅适用于 2.1.0 的上述版本和公告，原始报告和日志保留该发现。版本变化、公告标识变化、上游提供修复版本或工作台代码引用 ImageMath 或 _imagingmath 时均重新拦截。其余公告以及不完整的审计仍会阻止发布。
