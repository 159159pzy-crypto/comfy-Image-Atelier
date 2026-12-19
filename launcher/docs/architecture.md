# Comfy Image Atelier 2.0 启动器架构

Windows x64 单环境启动器。桌面负责选择、检查与维护本机环境。Python 工作台继续拥有生成队列、历史记录、收藏、预设和资源解析。现有工作台的数据结构保持独立。

## 项目边界

| 项目 | 主要职责 |
| --- | --- |
| Anima.Launcher.Desktop | Avalonia 12 窗口、主题、托盘、通知、确认框、文件选择和 CommunityToolkit.Mvvm 页面模型 |
| Anima.Launcher.Application | 单环境会话、配置恢复、系统检查、服务探测、向导流程、下载与维护命令、Channels 调度 |
| Anima.Launcher.Infrastructure | Generic Host、依赖注入、SQLite、事件日志和 Serilog 文件输出 |
| Anima.Launcher.Contracts / Domain | 启动授权存储接口、启动请求、授权身份与允许使用的参数 |
| Anima.Launcher.ComfyUI | 现有环境的启动预览、Manager 隔离、节点选择和 LoRA Manager 私有运行副本 |
| Anima.Launcher.Core | 兼容 1.9 的安装计划、下载、进程身份、服务、资源、备份与更新协议 |
| Anima.Launcher.UnitTests / DesktopTests / Tests | xUnit v3、Avalonia Headless 与需要独立进程的兼容性夹具 |

保留 Core 中已有的 Windows 及安装算法。桌面通过 DesktopSession 将平台交互和窗口生命周期接入 Application。Application 的 LauncherSession 仍负责跨页面的可变会话与命令协调，部分功能以分部类组织。配置恢复、硬件检测与服务探测分别由 ConfigurationReader、SystemInspection、ServiceReadinessProbe 承担。安装和更新会复用同一套计划、进程校验与回退代码。

程序入口先处理诊断、安装状态查询、更新事务与重复启动。普通启动把资源校验与宿主初始化并行处理，创建主窗口前等待完成。窗口关闭优先驻留托盘。明确退出时停止调度与日志写入，是否停止工坊启动的服务取决于所选操作。浏览器仍通过现有 HTTP 接口访问工作台。

## 数据所有权

默认目录为 %LOCALAPPDATA%\AnimaRandomStudio。测试用 ANIMA_LAUNCHER_HOME 和 DOTNET_BUNDLE_EXTRACT_BASE_DIR 分离状态与解包缓存。

| 存储 | 内容与恢复约定 |
| --- | --- |
| launcher.json | 配置版本 1，活动环境、目录、端口、主题、来源、启动参数。新增授权不会作为可复制的 JSON 标志保存 |
| onboarding.json | 独立向导草稿、计划、阶段、可选模型、运行检查与完成状态 |
| 原下载任务 JSON、安装计划与缓存 | 锁定来源版本和内容身份，重启后等用户继续。进度通知合并，状态变更、暂停与退出时保存 |
| launcher-v2.sqlite | launch_permissions 保存授权指纹，check_cache 缓存展示信息，task_events 记录状态、时间和错误类型。进程锁独占，重启把未完成的执行记为中断 |
| logs | 人类可读的服务输出与轮转的任务事件。结构化任务日志不保存原始命令和凭据 |
| workbench-runtime | 导入时的工作台解释器、包缓存及隔离启动目录。目录必须与外部 ComfyUI 分离 |
| launcher-updates | single-exe-v1 版本指针、事务、收据与失败恢复。源码工作台保留指定的 appRoot |

SQLite 不接管工作台数据库和下载任务内容。缓存检测结果只用来提示，不能作为进程身份、文件完整性、生成就绪或授权依据。构建时由 scripts/validate_manifests.py 使用 JSON Schema 2020-12 校验九份清单及跨文件版本。可加 --config 指定旧配置做只读检查。运行时由强类型配置与 Safety 校验继续约束路径、参数及来源。

## 整包更新与资料配对验证

[更新中断后如何恢复程序和资料](../README.md#更新中断后如何恢复程序和资料)列出事务格式、兼容旧程序的版本边界和连接核对条件。

`--update-processes-only` 可单独验证更新计划、候选交接、配置冲突和启动命令。测试中的 1.0.0 为合成的未确认版本。1.0.1 起的窗口命令和 1.8.0 起的只读模式已与本地发行标签源码核对。进程夹具只记录传入参数，验收发行安装包还需在授权的隔离环境复测。

在 Windows 测试副本中使用已安装工作台依赖的测试 Python。将 `ANIMA_LAUNCHER_TEST_ROOT` 指向空的测试目录，然后运行启动器测试的 `--updates-only` 和 `--data-pair-only`。前一组覆盖旧父进程确认、候选身份登记和恢复读回。后一组使用工作台命令行验证写入锁、交接失败重试和两个版本的资料隔离。

## 导入与维护边界

1. 识别标准目录、虚拟环境、便携版或双层绘世目录，允许手选解释器。没有权限字段的旧外部环境按只读处理，配置备份按内容去重。已确认的托管安装和新建续装保留自身规则。
2. 仅连接时复核本机端口、进程、解释器、目录、HTTP 应答和工作台绑定。外部进程的生命周期仍由原启动器管理。
3. 仅启动模式在只读连接的基础上绑定启动请求。实际启动前重新计算身份。隔离用户目录、输出和运行缓存，仅放行经筛选的节点，跳过 Manager 和可能自动安装或改写源码的启动脚本。LoRA Manager 会在导入时生成设置，使用带内容指纹的专用副本和独立模型路径配置，原节点不会加入启动白名单。
4. 启动授权不等于对任意第三方 Python 代码的沙箱保证。无法安全识别时保留原启动器连接路径。已有包的专用设置不自动复制进工坊的 LoRA Manager 私有目录。
5. 维护时先审阅变更，校验磁盘、来源、解释器与包归属。更新前建立恢复点。Git 冲突或用户修改会阻止不安全覆盖，能够保留的同名文件留在恢复目录。更新后再次验证解释器、节点及服务。中断后复核本地状态，不能重新绑定权限的旧任务需重新确认。

## 下载与性能

前台状态变更通过有界 Channel 串行调度。下载引擎自行限制并发与磁盘占用。适合分段的资源可用 aria2，兼容传输走 HttpClient。保留控制文件和来源身份，完成时复核大小与哈希。模型目录只在当次扫描中复用文件名索引，显式校验仍读取内容。界面最多每 250 毫秒合并一次普通状态刷新，隐藏后暂停展示更新，恢复时重新读取。单次计时器提前唤醒时重新安排未送达事件。

Windows 启动器优先使用 ANGLE 硬件加速，在支持的窗口合成模式下使用 DXGI 交换链。无法初始化硬件渲染时回退到软件渲染。如果遇到显卡驱动兼容问题，退出托盘中的启动器后，可在启动进程的环境中设置 `ANIMA_LAUNCHER_SOFTWARE_RENDERING=1` 强制使用软件渲染。该选项只控制启动器界面，不改变 ComfyUI 的计算设备。

主界面只装入当前向导页，提示词助手表单按需创建。页面切换和主页面滚轮动效遵循 Windows 客户区动画设置。普通鼠标滚轮按动画帧更新页面位置，连续滚动时合并目标。精细滚动、内层列表、文本框和键盘定位保留原生行为。

发布使用 C# 14、.NET 10、自包含 Windows x64、ReadyToRun 和单文件压缩。构建脚本从仓库本地或系统 SDK 还原锁定依赖，内嵌工作台静态资源、下载工具许可及对应源码。更新采用原有独立协调器。Velopack 1.2.161 兼容性试包未能确认入口钩子，未更换安装标识或发布协议。

## 设计参考与许可

项目保持 MIT。设计参考本机 OmniLaunch 的计划、调度与恢复思路，以及 [Stability Matrix](https://github.com/LykosAI/StabilityMatrix)、[Comfy Desktop](https://github.com/Comfy-Org/Comfy-Desktop) 和 [ComfyUI-Manager](https://github.com/Comfy-Org/ComfyUI-Manager) 的环境、资源与节点管理方式。参考项目未作为源码或运行依赖引入。外部节点、工具和 NuGet 依赖沿用各自许可。
