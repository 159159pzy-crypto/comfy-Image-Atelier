# 参与开发

Comfy Image Atelier 是每位用户在自己电脑上运行的 ComfyUI 工作台。欢迎提交可复现的错误报告、文档改进和范围明确的修复。支持范围和安全问题报告方式见 [安全说明](SECURITY.md)。

## 准备独立环境

从 Git 克隆仓库后，在仓库根目录创建虚拟环境，避免改动已有 ComfyUI 的 Python 依赖：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e '.[dev]'
npm ci --ignore-scripts
npm run check:js
.\.venv\Scripts\python.exe scripts/check_release.py
```

Linux / macOS 使用 `.venv/bin/python`。质量检查还需要 Node.js 22 或更新版本；普通后端开发不需要安装 .NET、GPU 模型或启动 ComfyUI。CI 在 Windows / Linux、Python 3.11 / 3.13 上运行后端与前端回归。Python 3.11 是启动器托管版本；其他版本的兼容性不等同于第三方节点兼容性。

`check_release.py` 检查版本、模板、公开文件、模型档案导出、Python 静态检查、所有前端脚本语法、Python / Node 回归及脸部细化补丁测试。公开文件检查覆盖 Git 已跟踪及尚未提交的非忽略文件，可在暂存前运行；发布时新文件仍需纳入提交，新公开 Markdown 还要明确加入 `scripts/check_release_content.py` 白名单。测试使用临时目录、ComfyUI 替身与本机模拟 AI 服务，不会运行真实推理。

浏览器直接加载 `static/modules/` 下的原生 `.mjs` 模块。新模块以 JSDoc 描述输入、输出和跨模块数据，用 `npm run check:js` 和 CI 共用的固定版 TypeScript 做严格类型检查，不生成文件。保持顶层脚本与 CommonJS 测试入口可用。普通用户启动工作台无需安装 Node 或执行构建。

### 单图草稿

每个模型档案通过 `/api/drafts/single/{profile}` 独立读取、保存。浏览器的 `single-drafts.mjs` 保存当前已显示的基础修订，提交编辑前后的值、创作库标识、窗口与操作顺序。渲染控件只设定对照值。收到较新的其他窗口修订时，先保留光标下的内容，核对后再接续。回执丢失时先查询对应窗口的已提交序号，未确认的编辑按原操作标识重试。

`anima_webui/single_drafts.py` 按用户一次要共同修改的内容决定合并范围。不同组可以合并，同组以最后一次实际编辑为准。自动重试沿用原操作标识与编辑顺序。新增关联字段时同步检查分组以及同事务内的图片引用。MOSS 的正文、区域、画幅标记与单步撤销记录 `layoutUndo` 属于同一组。历史载入将提示词、设置、种子和适用的参考图一次提交。浏览器旧键只用作迁移来源及本地暂存，重开时以当前资料目录的创作库为准。回归入口为 `tests/test_single_drafts.py`、`tests/single_drafts.test.cjs` 和 `tests/browser/test_single_drafts_browser.py`。

### 针对性检查

针对单个问题可先运行

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_server.py
node --test tests/frontend_state.test.cjs
```

真实联调的启动参数和 Windows 打包步骤见 [启动器开发说明](launcher/README.md)。联调使用独立的 `--data-dir`，不要拿唯一一份作品库测试迁移、删除或恢复。

### 完整页面的浏览器回归

CI 的独立 Chromium 作业加载真实页面脚本和临时后端，使用 FakeComfy 与可控响应顺序验证导入、预设和档案切换，并断言没有提交生成请求。普通质量检查跳过这些用例；本地运行需另外安装浏览器测试依赖：

```powershell
.\.venv\Scripts\python.exe -m pip install -e '.[dev,browser-test]'
.\.venv\Scripts\python.exe -m playwright install chromium
$env:ANIMA_BROWSER_TESTS = '1'
.\.venv\Scripts\python.exe -m pytest -q tests/browser
Remove-Item Env:ANIMA_BROWSER_TESTS
```

Linux CI 使用 `python -m playwright install --with-deps chromium` 安装系统依赖。截图与 trace 输出到 `output/playwright/`；可用 `python -m playwright show-trace <trace.zip>` 检查失败时的页面和请求。浏览器、数据目录与服务均由测试独立创建，不需要正在运行的工作台或 ComfyUI。

LoRA 缓存回归通过标准化重建次数检查性能，避免机器速度影响 CI；本地计时比较应使用相同的 1000 项资源清单，预热后连续执行 60 次单项查询，并同时验证刷新及失效行为。

## 模型档案与启动器

`anima_webui/model_profiles.py` 定义 v1 规范标识、旧别名、两台可用模式与默认模型资源 ID。工作台通过 `/api/config` 提供能力，`/api/resources` 补充当前可用性。只有缺字段的旧记录才按旧版规则选档。显式空值、未知值和相互矛盾的档案标记都应保留原数据并报告错误。

修改档案后运行 `python launcher/scripts/export_model_profiles.py` 生成安装与诊断所需的子集，再用 `python launcher/scripts/validate_manifests.py` 校验资源 ID、类别与文件名。下载地址、摘要与许可仍在 `launcher/manifests/model-manifest.json`。请在 `tests/fixtures/model-profile-v1.json` 同步跨语言用例，并验证旧下载计划仍使用确认时的快照。

## 工作流依赖检查

新增节点时，使用 `tests/test_workflow_requirements.py` 的双工作台用例，对照真实渲染出的 API 图、随图工作流及实际送往 FakeComfy 的数据。让所需节点逐个缺失，确认资源预检及入队均拒绝。只在派发前变化的依赖也必须阻止提交。模型角色沿采样器的模型输入查找，SeedVR2 使用独立的加载器。静态安装清单仍由 `tests/test_runtime_dependency_contract.py` 检查。

主模型加载使用独立的 `GET /anima/model-load` 能力和 `POST /anima/model-load/target` 当前对象核验。旧 `inspect` v1、模型用途、索引摘要和启动器安装凭据均不代表实际加载。使用 `ComfyClient.prepare_model_load` 取得对象，再为每次尝试传入 `target.for_attempt(attempt_id)`。预检、实际构图和派发校验应使用同一 `model_load`，禁止核验失败后改用原生节点重试。

扩展只读取已注册、目标唯一的 safetensors 主模型。Windows 本地固定磁盘保留拒绝写入的文件句柄，Linux 需要可封存的匿名内存文件，后者在加载时可能要额外容纳一份权重。通过同一对象创建写时复制视图并直接传递状态字典，避免再次按文件名打开。先用 `tests/test_model_load.py` 的临时文件和替身验证换件、改名、扩展依赖及工作流信息，再在隔离的真实环境单独验证加载与采样。

加载器的缓存键包含文件指纹、内容 SHA-256、加载精度和当前凭据的版本标识。ComfyUI 管理权重生命周期，核验节点每次重新执行。使用 `anima_webui.model_load.model_load_receipt(payload, history_entry, prompt_id)` 将已提交图与历史中的实际图、成功状态、核验节点输出和成图关联。只有匹配后才能把来源标识写入作品。加载节点可以命中缓存，核验节点命中旧缓存会拒绝凭据。额外校验真实使用的 ComfyUI 版本是否保留这些输出和缓存语义。

## 提交修复

1. 写清触发条件、预期行为和实际行为；异步问题优先用事件控制时序复现，不依赖不稳定的长时间休眠。
2. 给真实错误补回归测试。涉及历史记录、旧设置或收藏，验证旧数据仍可读，失败时不会覆盖原文件。
3. 保留模型档案隔离与历史复现语义：复现使用保存的最终提示词和原种子，同提示词变体只换图像种子；不得静默换模型。
4. 后端接口有变化时检查两个工作台的调用，更新用户说明与 `CHANGELOG.md` 的“未发布”部分。
5. 提交前运行完整质量检查。PR 写明通过的检查和未验证的真实 GPU / 浏览器场景，避免把替身测试当作实机证明。

## 长期维护与发布

- 常规 PR 通过与发布相同的质量门槛。依赖更新先提交 PR，再跑测试；Dependabot 不会替代对节点、模型或运行清单的人工审查。
- 源码运行依赖及其传递依赖、启动器锁定运行时分别审计。审计失败、网络失败或扫描不完整都不能视为通过。上游限制记录在 [依赖说明](docs/dependencies.md)。
- 版本来自 `launcher/version.txt`；更新版本时同步发布清单、Windows manifest 和发行说明，检查脚本会阻止不一致。
- Windows 发布从干净提交构建，验证最终 ZIP、版本、提交来源和校验和。每次发布在发行说明中列明实际完成的检查和未覆盖场景，不能把自动化回归等同于完整实机验收。完整实机验收包括安装、启动、生成、退出及升级回退；1.5.0 仓库迁移版按维护者确定的范围执行自动化检查与简单启动、安装包验证。测试版须明确标注 beta。
- 升级前停机并备份整个用户数据目录；SQLite 文件可能带有 WAL/SHM 文件，运行中不要仅复制主数据库作为备份。ComfyUI 的输出目录和插件配置需要分别备份。
- 创作资料和生成历史分别通过 `CreativeStore` 与 `HistoryStore` 写入。将短事务交给各自的串行执行器，文件读写、模型核验和网络请求放在事务外。草稿及恢复候选必须在保存正文的同一事务调用 `replace_asset_references`，保留暂时缺图的关联。数据库标记、库身份或版本异常时保护原件，不用默认值回写。
- 只有反推临时副本参与容量淘汰。清理时按批次准入、图片服务、创作库写入的顺序取得保护，复核历史侧持久任务和文件身份。长期参考图始终保留。迁移副本保留升级前的缓存登记及活跃租约，新程序使用独立归属，禁止沿用旧程序的删除权限。测试入口为 `tests/test_creative_assets.py`、`tests/test_prompt_image_cache*.py` 和 `tests/test_data_pair.py`。
- 一个数据目录同时只运行一个工作台进程。启动时先取得资料目录的独占写锁。后续窗口连接原实例。

## 词池、配图与本机收藏

自定义批量导入先调 `/api/custom-prompts/import/preview`，再把完整的 `rows` 连同各行决定提交到 `/api/custom-prompts/import`。校验绑定原字段、目标 ID 与修订、组结构及完整行集。用户可以在预览中确认角色标签和修改目标大项名。字段省略保留旧值，空文本和空列表表示主动清空对应可选字段。文件有错误行时整批拒绝。

正式入口在 `LocalPools` 发布修改。规划器持有私有副本，检查后由 `PoolDocuments` 在创作库一次提交词条、分组、收藏、删除标记与个人保留正文。提交后再替换内存视图。旧 JSON 只用于首次迁入，缺失已登记的数据表或文档时保留现场。恢复时应配套恢复整份资料和标记。

词条写入使用稳定 ID。修改或删除时传入列表中的 `entry_revision`，也可发送 `If-Match`。409 表示需要重新核对。插件提供的 ID 限定在对应来源内，旧插件中同名的词条不会自动关联。本机收藏不读写远端插件。检测到旧版未完成的事务时，保留原记录并隔离，不重放旧变更。

单张配图随自定义词条或自建母题的编辑请求提交。无图片时沿用 JSON，有图片时用 multipart 表单提交 `entry`（含 `fields` 和 `previous_cover`）与 `image`。批量配图的预览和确认必须使用同一套来源检查，先排除所有内置、插件及保留的插件条目，再匹配文件名。已有封面不改变条目来源。
