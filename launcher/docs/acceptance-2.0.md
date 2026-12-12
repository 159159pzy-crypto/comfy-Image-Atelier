# 2.0.0 本地验收记录

2026-12-11，Windows x64。以项目原有 1.9.0 EXE 为基准。以下记录区分隔离副本、模拟故障、离屏测试和实际浏览器行为。没有向远端发布，测试数据不是用户工作台的历史库。

## 原始基线与隔离范围

- 原入口 SHA-256 为 5a00c395c43dadf6e4ee547cddf20f550d95de9480cc00203d108521c57913eb。
- 标准布局使用 ComfyUI 0.45.0 和 Python 3.11.9。绘世双层目录使用 ComfyUI 0.30.2 和 Python 3.13.11。
- 按真实结构复制核心与 Python，在新目录创建测试工作台、运行缓存、数据库和本地 Git 历史。未复制用户凭据和完整创作数据。显卡试生成另复制 Anima 底模、Qwen 文本编码器、VAE 及所需节点。实际试验端口为 20188 和 20190。
- 源目录通过跳过重解析点的最新写入时间审计复核。逐文件哈希验收针对副本，不能把这一结果外推为所有第三方插件均不会写入文件。

## 分项结果

| 项目 | 验证与范围 |
| --- | --- |
| 导入与权限 | 两种目录结构均识别实际根目录、解释器和服务，验证未授权拒绝、离线预览、授权启动、复用、撤销、重启及停止自有进程。无模型的绘世副本可连接独立工作台并报告资源问题 |
| 安装、维护与恢复 | 两套副本均完成备份中断、计划复用、Python 全备份、工坊资源节点补齐与重复执行。核心测试用本地提交检出后中断、恢复、正常切换与手动回退。节点更新注入导入错误，恢复提交、Python 和用户配置。没有执行上游跨版本更新或更换 GPU 运行时 |
| 旧配置 | 在隔离状态构造无权限字段、managedComfy 为 false 的旧版配置。保留源码 appRoot 和旧活动版本指针。配置按原字节备份，显式保存后 readOnly 生效。未用生产凭据调用供应商或修改用户历史库 |
| 模型扫描 | 临时盘 16 个子目录、1600 个无关文件、12 个 2 MiB 文件与 24 个缺项，21 次重复扫描中位数由 49.12 ms 降至 2.25 ms，强校验由 145.51 ms 降至 91.96 ms。相同长度和时间戳的损坏仍能检出。该数据不代表实际网络或完整模型库 |
| 下载 | 本机限速回环源，四个 16 MiB 的依赖传输由 38.08 s 降到 9.45 s，保留校验。覆盖 aria2 异常退出和断点恢复 |
| 桌面 | Avalonia Headless + Skia，明暗主题、640×480 窄窗口、100%、125%、150%、200% 缩放，导航、焦点、筛选、授权撤销与向导草稿。单次定时器提前触发丢失刷新事件的问题修复后，12 项连续五轮通过。DPI 是离屏模拟 |
| 兼容套件 | 原 CLI 的 2129 项检查与 10 组 xUnit 的检查总数核对一致。另有 Windows 专项组。核心与节点恢复分别复跑 120 项、114 项，授权和迁移 30 项。以上分批运行，部分重叠，不应相加 |
| 工作台 | Python 2712 通过、128 跳过，另有 816 个子测试通过。JavaScript 966 通过。独立配置校验测试 3 项，九份清单交叉校验通过 |
| 浏览器补测 | 本机缺少 Playwright 所需的 Chromium 1248 构建，改用已安装的 Edge。单独启用浏览器测试，所选 15 项全部通过，覆盖历史详情、缩略图恢复、离线提示词编辑和无 Manager 的本地 LoRA。未跑所有可选浏览器用例 |
| 安装包 | 独立测试 AppId，安装程序校验原样 EXE，处理运行中拒绝、更新事务冲突、拒绝降级、同版本修复、快捷方式归属及卸载保留用户数据。另测单文件 ZIP、额外文件拒绝与离线提示词编辑器 |
| 版本切换 | 真实 1.9.0 副本与 2.0.0 通过独立协调器切换。用数据库锁模拟初始化故障，恢复 1.9.0，验证旧入口和失败候选入口重开时的路由。此验证期间工作台已停机 |
| 更新框架 | 使用 vpk 1.2.161 在独立目录试包，因缺少入口钩子而中止。未执行 Velopack 安装，未声明其与现有安装和便携协议兼容。继续使用 single-exe-v1 |

## 隔离副本与试生成

两套副本均通过正式依赖安装流程验证缺包修复。使用带 SHA-256 的本地测试 wheel 和离线 uv，分别由原虚拟环境和绘世 Python 导入测试包。重复执行时待安装数为零。绘世原有 225 个包、独立环境原有 231 个包的版本均未改变，Torch、torchvision、torchaudio 保持不变。绘世已有 9 项 pip check 诊断，独立环境为 0 项，试验后没有新增。测试只覆盖受控缺包和本地 Git 版本变化，未对真实上游执行升级。

原始 F 盘、E 盘环境分别清点 116,604 和 89,234 项。跳过重解析点后，测试前后数量一致，没有发现 15:03 以后新增或改写的文件。隔离副本在仅启动模式下完成导入后、试生成前，复核了 134,026 个路径和文件哈希。早期测试发现 LoRA Manager 会写回自身目录，改用工坊私有副本后通过。

1. 通过 Windows 实际窗口选择已有环境和仅启动授权，完成六步向导，跳过可选助手。使用 RTX 4060 Laptop 在工坊内试生成一张 512 × 512 的苹果静物图。工作台记录批次 5ebabf9aa86e 和图片 1，Edge 打开工作台并请求静态图标和缩略图。
2. 选择保留服务退出，ComfyUI 与工作台两个进程继续运行。最终 EXE 再次打开后验证同一条历史和原图，关闭到托盘后通过第二次启动唤醒原进程。选择停止服务并退出，两个测试端口均释放。
3. 最终 EXE 再次一键启动两个服务，验证历史、原图和工作台解释器，再次停止自有服务。两次重读原始 PNG 的 SHA-256 均为 4551962de2d1d89caeded93025e1866c85f38d9a4f85122182fc69d5a045c9b6。

试生成使用修复监听器判断前的候选版，重启和回读使用最终版。两个版本内嵌工作台的 SHA-256 均为 612a4891d14f1f9f8ff97763fc43d2dc851490bc2fcb92e9b0e305ecd8916be3。证据见本机验收目录下 ui6evidence、environments 和 entry-verification.log。

## 同机性能

使用相同测量脚本，冷启动三次、热启动五次取中位数。空闲期窗口可见且位于前台，采集 25 个样本。冷启动包括新目录首次解包。测量结果受本机文件系统缓存与后台负载影响。

| 指标 | 1.9.0 | 2.0.0 | 变化 |
| --- | ---: | ---: | ---: |
| 冷启动 | 18,738.32 ms | 5,813.56 ms | −69.0% |
| 热启动 | 1,649.52 ms | 1,275.18 ms | −22.7% |
| 空闲工作集 | 214.94 MiB | 233.82 MiB | +8.8% |
| 空闲专用字节 | 112.09 MiB | 84.48 MiB | −24.6% |
| 空闲 CPU 占单核 | 0% | 0.99% | +0.99 个百分点 |

热启动和重复扫描达到了缩短 20% 的目标。空闲专用字节下降，驻留工作集和 CPU 有上升，后续应继续跟踪。原始样本见 baseline/performance.json 和 perf7/performance.json。

## 构建与可靠性

- 独立 SDK 10.0.405、锁定依赖还原、Release 构建。最终快测 44/44，桌面 12/12。17 组 Windows 专项分批运行，每组最后一次均通过。安装程序本地验收 10 项通过。未触发远程 CI。
- 高负载下修复了父进程识别问题，重复 100 次未复现。并发测试曾出现一次工作台空闲关闭失败，多轮复测未能复现，根因未确定。另行复现了连接队列拥塞时误判服务已经关闭的风险，修正为复核系统监听状态，无法确认时阻止切换。见 acceptance/idle-shutdown-analysis.json。
- 成品在 dist/candidates/2.0.0。校验三个成品的 SHA-256、版本、单文件 ZIP、程序集、SQLite、Skia、离线编辑器与工作台载荷。补齐 atelier.svg，工作台实际静态请求为 HTTP 200。

## 交付与回退

2026-12-11 本机替换前，旧版已退出，无挂起的更新事务。再次校验候选包后，将旧入口复制到项目根目录下的 `.launcher/entry-backup-fe36d3cdedba45c682c5dfdd87b8c9c4.exe`。核对旧文件与备份后，在同一卷原子替换入口。独立复核结果为根目录 EXE 与 2.0.0 成品一致，备份与 1.9.0 初始哈希一致。没有启动生产环境或写入生产配置。未发布至 GitHub。

| 文件 | 字节数 | SHA-256 |
| --- | ---: | --- |
| AnimaRandomStudio.exe | 164383452 | `82a629d4364445e6698882b23da5559ae96578de762d8a62be66a57ec8c169d6` |
| AnimaRandomStudio-portable-win-x64.zip | 157101984 | `f9e45bc94097a4aa943a989d4e8e81fbb76732b3f93a2619256d4fc89ec9ba8f` |
| AnimaRandomStudio-Setup-win-x64.exe | 156855131 | `34792cb15b0b4016f7b0ff93b81b70a5ca10542f6ad99e223a73a2b35449cdb1` |

如需恢复本项目的源码版入口，先选择「退出（保留服务）」，确认更新事务结束，核对 1.9.0 备份的哈希，再把备份复制回根目录的 AnimaRandomStudio.exe。保留原始备份。此操作只恢复启动器入口，不会撤销已授权的环境维护。安装版和使用版本指针的便携版应通过相应升级恢复流程处理。

## 如何复核

在项目根目录运行。使用干净的独立状态，真实环境副本脚本需另选一个不存在且空间充足的目录。执行更新测试前需要另存旧版可执行文件。

```powershell
$env:PATH = "$(Resolve-Path ./tools/dotnet);$env:PATH"
dotnet restore launcher/Anima.Launcher.slnx --locked-mode
dotnet test launcher/Anima.Launcher.DesktopTests -c Release --no-restore
dotnet test launcher/Anima.Launcher.UnitTests -c Release --no-restore
python launcher/scripts/validate_manifests.py
python launcher/scripts/test_launcher_schemas.py
python scripts/check_release.py
pwsh ./launcher/scripts/Test-LauncherPackage.ps1
pwsh ./launcher/scripts/Test-LauncherBranding.ps1
$env:ANIMA_BROWSER_TESTS = '1'
$env:ANIMA_BROWSER_CHANNEL = 'msedge'
python -m pytest tests/browser/test_history_thumbnails.py tests/browser/test_history_detail_open.py tests/browser/test_prompt_editor.py tests/browser/test_workbench_races.py -k 'HistoryThumbnailBrowserTests or test_history_detail_open or test_real_workbench_with_comfy_offline or test_local_lora_selection_and_usage_without_manager or resource_usage' -q
```

配套脚本见 [环境副本](../scripts/Test-ExternalEnvironments.ps1)、[真实向导](../scripts/Test-OnboardingExistingEnvironment.ps1)、[升级与回退](../scripts/Test-LauncherUpgrade.ps1)、[安装包](../scripts/Test-LauncherInstaller.ps1) 和 [启动耗时](../scripts/Measure-LauncherPerformance.ps1)。本机验收目录含大型测试副本及原始日志，不随软件分发。

## 启动器界面更新复验

以上成品哈希及测试数量对应首次迁移验收。后续界面更新通过了 26 项桌面测试，并在独立配置下用 Windows 实际窗口验证了快速切页、悬停和按压反馈，以及 640×480、860×660、1160×820 三种窗口尺寸。复验共保留 37 张截图。替换后的启动器与受测候选版 SHA-256 一致，内嵌工作台载荷和原有配置保持不变。
