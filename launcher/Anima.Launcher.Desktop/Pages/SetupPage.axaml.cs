using Anima.Launcher.Core;
using Avalonia.Animation;
using Avalonia.Input.Platform;
using Avalonia.Media.Transformation;

namespace Anima.Launcher.Pages;

public sealed partial class SetupPage : LauncherPage
{
    private bool loading = true;
    private bool active;
    private bool refreshQueued;
    private bool pythonExplicit;
    private int accessRevision;
    private bool checkingAccess;
    private bool pauseRequested;
    private bool preparingAssistant;
    private CancellationTokenSource? smokePolling;
    private long startedAt;
    private string localError = "";
    private string displayedError = "";
    private SetupStep? displayedStep;
    private readonly TextBlock[] stepLabels;
    private static readonly string[] StepTitles = ["选择方式", "安装位置", "检查确认", "安装环境", "提示词助手", "开始创作"];
    private bool completionReady;
    private string stageSignature = "";
    private object? renderedModelReview;
    private object? renderedPreflight;
    private object? renderedChoicesPlan;
    private string renderedChoiceSelection = "";
    private string renderedChoiceMode = "";
    private bool updatingChoiceSelection;
    private readonly Dictionary<string, (SetupModelChoice Choice, CheckBox Box)> choiceBoxes = new();
    private SetupAssistantPanel? assistant;
    private bool AssistantWorking => assistant?.IsWorking == true;
    private SetupAssistantPanel Assistant
    {
        get
        {
            if (assistant is not null) return assistant;
            assistant = new();
            AssistantHost.Content = assistant;
            assistant.WorkingChanged += _ => { if (active) Refresh(); };
            assistant.Saved += async () =>
            {
                try { await State.FinishSetupAssistantAsync(configured: true); }
                catch (Exception ex) { ShowLocalError(ex); }
            };
            return assistant;
        }
    }

    public SetupPage()
    {
        InitializeComponent();
        stepLabels = [StepWelcome, StepLocation, StepReview, StepInstalling, StepAssistant, StepComplete];
        // Keep only the active step in the visual tree. This also keeps keyboard focus
        // and accessibility automation away from the hidden controls.
        foreach (var panel in new[] { WelcomePanel, LocationPanel, ReviewPanel, InstallingPanel, AssistantPanel, CompletePanel })
            StepBody.Children.Remove(panel);
        SourceBox.ItemsSource = Program.Sources.Profiles;
        SourceBox.DisplayMemberBinding = new Avalonia.Data.Binding(nameof(SourceProfile.Name));
        ActualThemeVariantChanged += (_, _) =>
        {
            stageSignature = "";
            renderedModelReview = null;
            renderedChoicesPlan = null;
            renderedChoiceSelection = "";
            renderedChoiceMode = "";
            if (active) Refresh();
        };
    }

    protected override void OnNavigatedTo(NavigationEventArgs e)
    {
        base.OnNavigatedTo(e);
        active = true;
        State.SetupChanged += OnChanged;
        State.PresentationVisibilityChanged += OnVisibilityChanged;
        State.BusyChanged += OnBusy;
        State.TaskProgressChanged += OnProgress;
        State.ProgressChanged += OnPercent;
        State.BatchProgressChanged += OnChanged;
        State.DependencyProgressChanged += OnChanged;
        Refresh();
    }

    protected override void OnNavigatedFrom(NavigationEventArgs e)
    {
        FinishWizardMotion();
        active = false;
        if (smokePolling is not null)
        {
            smokePolling.Cancel();
            SmokeResult.Text = "已停止等待试生成。已提交的任务可在工作台查看。";
        }
        try { State.FlushSetupDraft(); } catch (Exception ex) { State.AppendLog(ex.Message); }
        State.SetupChanged -= OnChanged;
        State.PresentationVisibilityChanged -= OnVisibilityChanged;
        State.BusyChanged -= OnBusy;
        State.TaskProgressChanged -= OnProgress;
        State.ProgressChanged -= OnPercent;
        State.BatchProgressChanged -= OnChanged;
        State.DependencyProgressChanged -= OnChanged;
        if (e.SourcePageType != typeof(DownloadsPage) && e.SourcePageType != typeof(LogsPage)) assistant?.ClearSession();
        base.OnNavigatedFrom(e);
    }

    private void OnVisibilityChanged(bool visible)
    {
        if (!visible) FinishWizardMotion();
    }

    private void FinishWizardMotion()
    {
        MotionPreferences.Finish(StepBody);
        MotionPreferences.Finish(CompletionIcon);
        foreach (var label in stepLabels) label.Transitions = null;
    }

    private void OnChanged()
    {
        if (refreshQueued) return;
        refreshQueued = true;
        if (!DispatcherQueue.TryEnqueue(() => { refreshQueued = false; if (active && State.PresentationVisible) Refresh(); })) refreshQueued = false;
    }
    private void OnBusy(bool _) => OnChanged();
    private void OnProgress(string _) => OnChanged();
    private void OnPercent(int _) => OnChanged();
    private static bool Visible(bool value) => value;

    private IBrush PageBrush(string key) => Shell.ThemeBrush(key);

    private void LoadFields()
    {
        loading = true;
        try
        {
            var draft = State.Setup.Draft;
            RootBox.Text = State.Setup.Fresh && !State.SetupLegacyDirectRoot ? draft.InstallRoot : draft.ComfyRoot;
            PythonBox.Text = draft.Python;
            ExternalComfyPort.Text = draft.ComfyPort.ToString();
            if (draft.ExternalEnvironmentMode == "repair") AllowExternalRepair.IsChecked = true;
            else ConnectOnly.IsChecked = true;
            pythonExplicit = draft.PythonExplicit;
            SourceBox.SelectedItem = Program.Sources.Profiles.FirstOrDefault(p => p.Id == draft.SourceId)
                ?? Program.Sources.Profiles.FirstOrDefault(p => p.Id == "official")
                ?? Program.Sources.Profiles[0];
            GitMirrorBox.Text = draft.GitMirror;
            ModelMirrorBox.Text = draft.ModelMirror;
            PipBox.Text = draft.PipIndex;
            RepositoryBox.Text = draft.CustomRepository;
            SetupNetworkMode.SelectedIndex = draft.NetworkMode switch { "direct" => 1, "custom" => 2, _ => 0 };
            SetupProxy.Text = draft.ProxyAddress;
            SetupProxy.IsEnabled = draft.NetworkMode == "custom";
        }
        finally { loading = false; }
        UpdateLocation();
        _ = RestoreLaunchSelectionAsync();
    }

    private async Task RestoreReviewedModeAsync()
    {
        var revision = ++accessRevision;
        try
        {
            if (State.SetupPlan is not { } plan) return;
            var granted = await State.Services.IsLaunchGrantedAsync(plan.CreateConfig());
            if (!active || revision != accessRevision || State.Setup.Step != SetupStep.Review) return;
            AllowLaunch.IsChecked = granted;
            if (!granted) ConnectOnly.IsChecked = true;
            Refresh();
        }
        catch (Exception ex) { State.AppendLog("无法复核启动授权：" + ex.Message); }
    }

    // An answer from an older directory or a delayed check must never override a manual choice.
    private async Task RestoreLaunchSelectionAsync()
    {
        var revision = ++accessRevision;
        if (!active || State.Setup.Fresh || AllowExternalRepair.IsChecked == true || State.Setup.Step != SetupStep.Location
            || string.IsNullOrWhiteSpace(RootBox.Text)) return;
        try
        {
            var selected = State.SetupConfiguration();
            using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            if (await State.Services.IsLaunchGrantedAsync(selected, timeout.Token)
                && active && revision == accessRevision && !checkingAccess && !State.Busy && State.Setup.Step == SetupStep.Location)
                AllowLaunch.IsChecked = true;
        }
        catch (Exception ex) when (ex is ArgumentException or InvalidDataException or IOException or InvalidOperationException
            or UnauthorizedAccessException or OperationCanceledException) { /* incomplete draft, leave the default selection */ }
        catch (Exception ex) { State.AppendLog("无法读取启动授权：" + ex.Message); }
    }

    // Only an actual editor change writes the separate draft. Progress events
    // never refill the text fields, so typing and selection remain uninterrupted.
    private void SaveDraft()
    {
        if (loading || State.Busy) return;
        accessRevision++;
        localError = "";
        var draft = State.Setup.Draft.Clone();
        if (State.Setup.Fresh && !State.SetupLegacyDirectRoot) draft.InstallRoot = (RootBox.Text ?? "");
        else draft.ComfyRoot = (RootBox.Text ?? "");
        draft.Python = (PythonBox.Text ?? "");
        draft.ExternalEnvironmentMode = State.Setup.Fresh ? null : AllowExternalRepair.IsChecked == true ? "repair" : "readOnly";
        if (!State.Setup.Fresh)
            draft.ComfyPort = int.TryParse((ExternalComfyPort.Text ?? ""), out var externalPort) ? externalPort : 0;
        draft.PythonExplicit = pythonExplicit;
        draft.SourceId = (SourceBox.SelectedItem as SourceProfile)?.Id ?? "official";
        draft.GitMirror = (GitMirrorBox.Text ?? "");
        draft.ModelMirror = (ModelMirrorBox.Text ?? "");
        draft.PipIndex = (PipBox.Text ?? "");
        draft.CustomRepository = (RepositoryBox.Text ?? "");
        draft.NetworkMode = (SetupNetworkMode.SelectedItem as ComboBoxItem)?.Tag?.ToString() ?? "system";
        draft.ProxyAddress = (SetupProxy.Text ?? "").Trim();
        try { State.SaveSetupDraft(draft); }
        catch (Exception ex) { ShowLocalError(ex); }
        UpdateLocation();
        Refresh();
    }

    private void Refresh()
    {
        var step = State.Setup.Step;
        var previous = displayedStep;
        if (!State.Busy) pauseRequested = false;
        if (previous != step)
        {
            MotionPreferences.Finish(StepBody);
            if (previous == SetupStep.Complete) MotionPreferences.Finish(CompletionIcon);
            if (displayedStep is not null) StepBody.Children.RemoveAt(StepBody.Children.Count - 1);
            var panel = step switch
            {
                SetupStep.Welcome => WelcomePanel, SetupStep.Location => LocationPanel,
                SetupStep.Review => ReviewPanel, SetupStep.Installing => InstallingPanel,
                SetupStep.Assistant => AssistantPanel, _ => CompletePanel,
            };
            StepBody.Children.Add(panel);
            displayedStep = step;
            if (step == SetupStep.Location) LoadFields();
            else if (step == SetupStep.Review && !State.Setup.Fresh && State.Setup.Draft.ReadOnlyConnection)
                _ = RestoreReviewedModeAsync();
            if (step is SetupStep.Welcome or SetupStep.Location)
            {
                SmokePreview.Source = null;
                SmokeResult.Text = "";
            }
            BodyScroll.Offset = default;
            var animate = previous is not null && IsLoaded && Shell.AnimateNavigation;
            UpdateStepLabels(step, animate);
            if (animate && previous is { } old)
                MotionPreferences.Enter(StepBody, Math.Sign(StepIndex(step) - StepIndex(old)));
        }
        WelcomePanel.IsVisible = Visible(step == SetupStep.Welcome);
        LocationPanel.IsVisible = Visible(step == SetupStep.Location);
        ReviewPanel.IsVisible = Visible(step == SetupStep.Review);
        InstallingPanel.IsVisible = Visible(step == SetupStep.Installing);
        CompletePanel.IsVisible = Visible(step == SetupStep.Complete);
        AssistantPanel.IsVisible = Visible(step == SetupStep.Assistant);
        ErrorBar.Message = string.IsNullOrEmpty(localError) ? State.SetupError : localError;
        if (localError.Length == 0 && step == SetupStep.Review && State.SetupPreflight is { CanInstall: false })
            ErrorBar.Message = "检查未通过，请查看下方检查结果并处理后重试。";
        if (localError.Length == 0 && step == SetupStep.Complete && State.SetupModelsReadiness == SetupModelReadiness.ScanFailed
            && State.SetupCompletionOperation != SetupCompletionOperation.StartWorkbench && ErrorBar.Message.Length > 0)
            ErrorBar.Message = "基础模型检查未完成。请确认已连接的 ComfyUI 目录和 Python 可用，再重新检查；详细原因见日志。";
        ErrorBar.IsOpen = !string.IsNullOrWhiteSpace(ErrorBar.Message);
        ErrorHelp.IsVisible = Visible(ErrorBar.IsOpen);
        ErrorHelp.Text = step == SetupStep.Installing
            ? State.SetupCanSkipOptional ? "基础功能已通过检查。可以重试失败项，或跳过剩余可选项，稍后在模型资源页补齐。"
                : "已完成的文件与步骤会保留。查看日志确认失败原因后点击「重试」；下载连接失败可更改来源后重新检查。"
            : step == SetupStep.Complete ? "环境配置已保留。请按下方检查结果处理，再重新检查或重试启动；详细原因可在「查看日志」中找到。"
            : "请先处理下方检查结果。修改目录、Python 或下载来源后需要重新检查；详细原因可在「查看日志」中找到。";
        if (ErrorBar.IsOpen && displayedError != ErrorBar.Message) BodyScroll.Offset = default;
        displayedError = ErrorBar.Message;
        NoticeBar.Message = State.SetupNotice;
        NoticeBar.IsOpen = !string.IsNullOrWhiteSpace(State.SetupNotice);
        LocationFields.IsEnabled = !State.Busy;
        BackButton.IsEnabled = !State.Busy || step == SetupStep.Review;
        SecondaryButton.IsEnabled = !State.Busy;
        DetectAgainButton.IsEnabled = !State.Busy;
        DetectAgainButton.Content = State.Busy ? "正在检测…" : "重新检测";
        RecheckModelsButton.IsEnabled = !State.Busy;
        ModelReviewHost.IsEnabled = !State.Busy;
        IssueActionsHost.IsEnabled = !State.Busy;
        PrimaryButton.IsEnabled = !State.Busy;
        SecondaryButton.IsVisible = step switch
        {
            SetupStep.Welcome or SetupStep.Assistant => true,
            SetupStep.Installing => !State.Busy,
            SetupStep.Complete => State.SetupCanSkipOptional,
            _ => false
        };
        BackButton.IsVisible = step != SetupStep.Assistant;
        BackButton.Content = step == SetupStep.Welcome ? "稍后设置" : step == SetupStep.Complete ? "返回概览，稍后处理"
            : State.Busy && step == SetupStep.Review ? "取消检查" : "上一步";
        CheckProgress.IsVisible = Visible(State.Busy && step == SetupStep.Review);
        CheckProgress.IsIndeterminate = CheckProgress.IsVisible;
        if (step != SetupStep.Installing) FileProgress.IsIndeterminate = false;
        if (step != SetupStep.Complete) CompletionProgress.IsIndeterminate = false;

        switch (step)
        {
            case SetupStep.Welcome:
                SystemSummary.Text = State.SetupSystemSummary;
                HardwareGuide.IsVisible = Visible(State.SetupSystemSupported == false);
                SystemAdvice.Text = State.SetupSystemSupported switch
                {
                    true => "",
                    false => "可在 ComfyUI 官方安装指南选择与显卡匹配的运行方式，确认该环境能启动后，点「我已有 ComfyUI」导入。",
                    _ => "检测完成后即可继续；已有环境也可以直接导入。"
                };
                SystemAdvice.IsVisible = SystemAdvice.Text?.Length > 0;
                InstallChoice.IsEnabled = !State.Busy && State.SetupSystemSupported == true;
                ImportChoice.IsEnabled = !State.Busy;
                PrimaryButton.Content = "安装完整环境";
                PrimaryButton.IsEnabled = !State.Busy && State.SetupSystemSupported == true;
                SecondaryButton.Content = "我已有 ComfyUI";
                FooterHint.Text = "推荐保留默认设置。提示词助手可以跳过。";
                break;
            case SetupStep.Location:
                PrimaryButton.Content = State.Busy ? "正在检查…" : "检查并继续";
                PrimaryButton.IsEnabled = !State.Busy && !string.IsNullOrWhiteSpace(RootBox.Text);
                FooterHint.Text = State.Setup.Fresh ? "先检查安装内容和可用空间。" : "先核对环境与权限，下一步确认具体改动。";
                break;
            case SetupStep.Review:
                UpdateReview();
                PrimaryButton.Content = State.Busy ? "正在检查…" : State.SetupCanInstall
                    ? (State.Setup.Draft.ReadOnlyConnection ? "连接并准备工作台" : !State.Setup.Fresh && !State.SetupImportNeedsRepair ? "连接并准备模型"
                        : State.Setup.InstallStarted ? "继续安装" : "开始安装") : State.SetupSelectionNeedsReview ? "检查所选内容" : "重新检查";
                FooterHint.Text = State.SetupCanInstall
                    ? State.Setup.Fresh ? "确认后再开始下载与安装。" : State.Setup.Draft.ReadOnlyConnection
                        ? AllowLaunch.IsChecked == true ? "如服务尚未运行，工坊会按授权启动 ComfyUI。" : "请保持已有 ComfyUI 运行，工坊只准备独立工作台。" : "确认后连接现有环境，按清单补齐节点和模型。"
                    : State.SetupSelectionNeedsReview ? "可连续勾选功能，选好后统一检查，再确认安装。" : "处理上方问题后重新检查。";
                break;
            case SetupStep.Installing:
                UpdateInstallation();
                PrimaryButton.Content = State.Busy ? (pauseRequested ? "正在暂停…" : "暂停")
                    : State.SetupCanResume ? (string.IsNullOrEmpty(State.SetupError) ? "继续" : "重试") : "检查并继续";
                PrimaryButton.IsEnabled = !pauseRequested;
                SecondaryButton.Content = State.SetupCanSkipOptional ? "跳过剩余可选项" : "更改目录或来源";
                FooterHint.Text = State.Busy ? "可暂停安装；已完成的文件和步骤会保留。"
                    : State.SetupCanResume ? "继续使用本次任务的安装选项。" : "重新检查后继续，已完成内容会复用。";
                break;
            case SetupStep.Assistant:
                var readOnly = State.Config.ReadOnlyConnection;
                AssistantStepInstructions.Text = readOnly
                    ? "当前为只读连接。可以检查已有助手，或稍后配置。"
                        + (State.Setup.AssistantAvailable == true ? "已检测到提示词重写节点。" : State.Setup.AssistantDetail)
                    : "配置供应商和默认文本模型，用于提示词重写。可以稍后配置，不影响基础生图。";
                RepairAssistantButton.Content = readOnly ? "查看允许补齐的改动" : "检查与修复提示词助手插件";
                RepairAssistantButton.IsEnabled = !State.Busy && !AssistantWorking;
                PrimaryButton.Content = State.Busy ? "正在检查…" : readOnly ? "检查助手状态" : assistant?.IsConnected == true ? "保存并继续" : "启动并配置";
                PrimaryButton.IsEnabled = !State.Busy && !AssistantWorking;
                SecondaryButton.Content = "稍后配置";
                AssistantHost.IsVisible = Visible(!readOnly && State.SetupAssistantReady);
                FooterHint.Text = "配置可跳过。仅主动获取模型列表时访问供应商。";
                break;
            case SetupStep.Complete:
                UpdateCompletion();
                break;
        }
        if (AssistantWorking || preparingAssistant)
        {
            PrimaryButton.IsEnabled = false;
            SecondaryButton.IsEnabled = false;
            BackButton.IsEnabled = false;
            PrepareAssistantButton.IsEnabled = false;
            RepairAssistantButton.IsEnabled = false;
            SmokeButton.IsEnabled = false;
            RepairSetupButton.IsEnabled = false;
            StopSetupServicesButton.IsEnabled = false;
        }
    }

    // Assistant was added after Complete in the persisted enum.
    private static int StepIndex(SetupStep step) => step switch
    {
        SetupStep.Welcome => 0, SetupStep.Location => 1, SetupStep.Review => 2,
        SetupStep.Installing => 3, SetupStep.Assistant => 4, _ => 5
    };

    private void UpdateStepLabels(SetupStep step, bool animate)
    {
        var current = StepIndex(step);
        for (var i = 0; i < stepLabels.Length; i++)
        {
            var label = stepLabels[i];
            if (animate)
            {
                label.Transitions ??= [new DoubleTransition
                {
                    Property = OpacityProperty, Duration = TimeSpan.FromMilliseconds(160), Easing = MotionPreferences.EaseOut
                }];
            }
            else label.Transitions = null;
            label.FontWeight = i == current ? FontWeight.SemiBold : FontWeight.Normal;
            label.Opacity = i == current ? 1 : .65;
            if (label == StepAssistant && i < current) continue; // The final step reports the live assistant state.
            label.Text = (i < current ? "✓  " : $"{i + 1}  ") + StepTitles[i];
            AutomationProperties.SetName(label, StepTitles[i] + (i < current ? "，已完成" : i == current ? "，当前步骤" : "，待进行"));
        }
    }

    private void UpdateLocation()
    {
        var fresh = State.Setup.Fresh;
        var directRoot = State.SetupLegacyDirectRoot;
        LocationTitle.Text = directRoot ? "继续准备原来的环境。" : fresh ? "选择安装位置" : "连接已有 ComfyUI";
        LocationDescription.Text = directRoot ? "这是上次尚未完成的安装。沿用原来的 ComfyUI 目录和工具目录，继续准备剩余内容。"
            : fresh ? "选择空间充足的磁盘。工具、环境和模型会放在同一个安装文件夹下。"
            : "可选择秋叶整合包的解压目录、含绘世启动器的目录、便携版目录或 ComfyUI 源码目录。";
        RootLabel.Text = fresh && !directRoot ? "安装文件夹" : "ComfyUI 文件夹";
        RootBox.PlaceholderText = fresh && !directRoot ? @"例如 D:\AnimaStudio" : @"例如 D:\ComfyUI";
        ImportPythonPanel.IsVisible = Visible(!fresh);
        ModelSummary.Text = fresh ? "将准备 Anima 基础三件套与默认双采样使用的 Sesqui；其他功能按需选择。"
            : "复用现有模型和节点；导入完成后，会列出仍需补齐的模型。";
        DetectedPython.Text = "Python：识别出 ComfyUI 目录后自动检查。";
        ImportDetectedRoot.IsVisible = false;
        try
        {
            var raw = (RootBox.Text ?? "").Trim().Trim('"');
            if (!Path.IsPathFullyQualified(raw)) throw new ArgumentException();
            var path = Inventory.InstallLocation(raw);
            if (fresh && !directRoot && Inventory.ConflictingInstallRoot(path) is { } existingRoot)
            {
                ResolvedRoot.Text = $"已找到 ComfyUI：{existingRoot}\n可以导入此环境，或另选位置进行全新安装。";
                DiskSummary.Text = "";
                ImportDetectedRoot.IsVisible = true;
                return;
            }
            var comfy = fresh && !directRoot ? Path.Combine(path, "ComfyUI") : path;
            if (!fresh)
            {
                comfy = Inventory.NormalizeRoot(path);
                try { DetectedPython.Text = "Python：" + State.FindSetupPython(comfy, (PythonBox.Text ?? ""), pythonExplicit); }
                catch (FileNotFoundException ex) { DetectedPython.Text = ex.Message; }
            }
            ResolvedRoot.Text = fresh
                ? $"环境：{comfy}\n工具与缓存：{(directRoot ? InstallationPlanner.ResolveRuntimeRoot(State.Setup.Draft, Program.StateDir) : Path.Combine(path, "runtime"))}"
                : $"环境：{comfy}";
            var drive = new DriveInfo(Path.GetPathRoot(comfy)!);
            DiskSummary.Text = $"{drive.Name} 可用 {Bytes(drive.AvailableFreeSpace)}";
        }
        catch (Exception ex)
        {
            ResolvedRoot.Text = string.IsNullOrWhiteSpace(RootBox.Text) ? "选择文件夹后，这里会显示实际环境位置。"
                : ex is IOException or InvalidDataException or UnauthorizedAccessException ? ex.Message : "请输入完整的本地文件夹路径。";
            DiskSummary.Text = "磁盘空间将在检查时确认。";
        }
    }

    private void UpdateReview()
    {
        UpdateModelChoices();
        var plan = State.SetupPlan;
        var preflight = State.SetupPreflight;
        var connection = !State.Setup.Fresh && State.Setup.Draft.ReadOnlyConnection;
        ReviewSummary.Text = State.Busy ? "正在检查环境、可复用文件和各磁盘空间…"
            : State.SetupSelectionNeedsReview ? "选择已变化。可以继续勾选，选好后点击「检查所选内容」统一更新下载量、依赖与磁盘空间。"
            : State.SetupCanInstall ? "检查通过。以下是这次安装会准备的内容。" : "还不能开始安装，请处理检查结果中的问题。";
        ReviewModelHelp.Text = (State.Setup.Fresh
            ? "默认包含 Anima 基础三件套和双采样 Sesqui；其他功能默认不选，可稍后安装。"
            : "默认连接已有环境，复用兼容模型；只有勾选「推荐基础模型」才下载基础三件套。")
            + (State.SetupSelectionNeedsReview ? " 选择已变化，下方文件详情为上次结果，统一检查后更新。" : " 可以连续选择多个功能，再统一检查。")
            + " 条目大小仅为模型或固定运行文件大小，插件与 Python 依赖另行检查。";
        if (connection)
        {
            ReviewSummary.Text = State.Busy ? "正在核对目录、解释器和授权…" :
                State.SetupCanInstall ? "可以连接，工坊将在独立目录准备工作台。" : "请先处理下方的连接问题。";
            ReviewModelHelp.Text = "复用现有模型和节点，连接后检查可用功能。不会修改原环境的依赖。";
        }
        ReviewMode.Text = State.Setup.Fresh ? "安装完整环境" : !connection ? "补齐与维护" :
            AllowLaunch.IsChecked == true ? "仅允许启动" : "仅连接";
        ReviewLocation.Text = "位置：" + (plan?.ComfyRoot ?? State.Setup.Draft.ComfyRoot);
        PlanContents.Text = plan is null ? "完成检查后显示安装内容。"
            : string.Join("\n", plan.Stages.Select(stage => "• " + stage)) + $"\n\n环境：{plan.ComfyRoot}\nPython：{plan.CreateConfig().Python}\n工具与缓存：{plan.RuntimeRoot}";
        DownloadEstimate.Text = plan is null ? "等待计算下载量" : $"已知剩余下载 {Bytes(plan.EstimatedDownloadBytes)}";
        DependencyReviewPanel.IsVisible = Visible(plan is { DependencyReviewIssues.Length: > 0 });
        var dependencyReview = SetupDependencyReviewPresentation.Create(plan?.DependencyReviewIssues ?? []);
        DependencyReviewSummary.Text = dependencyReview.Summary
            + (dependencyReview.Summary.Length > 0 ? "\n确认后按清单准备并重新验证；无法确认的依赖会保留具体原因。" : "");
        DependencyReviewDetails.Text = dependencyReview.Details;
        if (connection)
        {
            DownloadEstimate.Text = "首次连接可能需要下载工作台 Python 和依赖，已有缓存优先复用。";
            ReuseSummary.Text = "";
            DependencyReviewSummary.Text = dependencyReview.Summary.Split('\n')[0];
            DependencyReviewDetails.Text = string.Join("\n", plan?.DependencyReviewIssues ?? []);
        }
        else if (plan is not null)
        {
            ReuseSummary.Text = preflight?.VerifiedPlan is { } verified
                ? $"通过校验可复用 {verified.Downloads.Count(d => d.VerifiedExisting || d.VerifiedLegacyDestinations.Length > 0)} 项，需重新下载的损坏暂存文件 {verified.Downloads.Count(d => d.RequiresReplacement)} 项。"
                : "已验证的可复用文件数待确认，请查看检查结果。";
        }
        else ReuseSummary.Text = "";
        VolumeSummary.Text = preflight is null ? "等待检查各目标磁盘。"
            : string.Join("\n", preflight.Volumes.Select(volume => $"{volume.Volume}  需预留 {Bytes(volume.RequiredBytes)} · 可用 {(volume.AvailableBytes is { } available ? Bytes(available) : "无法读取")}"));
        IssuesPanel.IsVisible = Visible(preflight is not null && preflight.Issues.Length > 0);
        var issuePresentation = SetupDependencyReviewPresentation.ForPreflight(preflight?.Issues ?? []);
        IssuesSummary.Text = issuePresentation.Summary;
        IssuesDetails.Text = issuePresentation.Details;
        UpdateIssueActions();
    }

    private void UpdateModelChoices()
    {
        SetupModelChoicesHost.IsVisible = Visible(!State.Setup.Draft.ReadOnlyConnection);
        if (State.Setup.Draft.ReadOnlyConnection) return;
        SetupModelChoicesHost.IsEnabled = !State.Busy;
        var selectedIds = (State.Setup.OptionalModelIds ?? []).ToHashSet(StringComparer.Ordinal);
        var selection = string.Join("|", State.Setup.OptionalModelIds ?? []);
        var mode = State.Setup.Fresh + "|" + State.Setup.Draft.SelectedProfile + "|"
            + selectedIds.Overlaps(["moss-sft", "moss-base"]) + "|" + selectedIds.Contains("krea2-turbo");
        if (SetupModelChoices.Children.Count > 0 && renderedChoiceMode == mode
            && (ReferenceEquals(renderedChoicesPlan, State.SetupPlan) || State.SetupSelectionNeedsReview))
        {
            if (renderedChoiceSelection != selection)
            {
                updatingChoiceSelection = true;
                try
                {
                    foreach (var (choice, box) in choiceBoxes.Values)
                        box.IsChecked = choice.ModelIds.All(id => (State.Setup.OptionalModelIds ?? []).Contains(id));
                    renderedChoiceSelection = selection;
                }
                finally { updatingChoiceSelection = false; }
            }
            return;
        }
        renderedChoicesPlan = State.SetupPlan;
        renderedChoiceSelection = selection;
        renderedChoiceMode = mode;
        SetupModelChoices.Children.Clear();
        choiceBoxes.Clear();
        var profile = State.Setup.Fresh ? "anima" : State.Setup.Draft.SelectedProfile;
        var required = State.Setup.Fresh ? SetupModelSelection.MandatoryModels(Program.Models, Program.ModelProfiles, profile) : [];
        SetupModelChoices.Children.Add(new TextBlock
        {
            Text = State.Setup.Fresh ? "默认基础生成 · 三件套与双采样 Sesqui" : "使用已有兼容模型，可稍后在工作台配置", FontWeight = FontWeight.SemiBold,
            Foreground = PageBrush("StudioTextBrush")
        });
        foreach (var model in required) SetupModelChoices.Children.Add(ModelChoiceDetails(model));
        var taggers = new StackPanel { Spacing = 14 };
        foreach (var choice in SetupModelSelection.Choices(Program.Models, Program.ModelProfiles, profile, includeBase: !State.Setup.Fresh,
            selectedModelIds: selectedIds))
        {
            var selected = choice.ModelIds.All(id => (State.Setup.OptionalModelIds ?? []).Contains(id));
            var box = new CheckBox
            {
                Content = new TextBlock
                {
                    Text = choice.Label + (choice.Recommended ? " · 推荐" : "")
                        + (choice.Size > 0 ? " · 固定文件 " + Bytes(choice.Size) : " · 插件与依赖将在检查时确认"),
                    TextWrapping = TextWrapping.Wrap
                },
                IsChecked = selected,
                HorizontalAlignment = HorizontalAlignment.Stretch
            };
            AutomationProperties.SetAutomationId(box, "SetupChoice-" + choice.Id);
            AutomationProperties.SetName(box, choice.Label);
            async void Changed(object? sender, RoutedEventArgs e)
            {
                if (State.Busy || updatingChoiceSelection) return;
                try { await State.SelectSetupModelsAsync(choice, box.IsChecked == true); }
                catch (Exception ex) { ShowLocalError(ex); }
            }
            box.IsCheckedChanged += Changed;
            choiceBoxes[choice.Id] = (choice, box);
            var row = new StackPanel { Spacing = 6 };
            row.Children.Add(box);
            row.Children.Add(BodyText(choice.Description));
            foreach (var id in choice.ModelIds.Where(id => !SetupFeatures.IsCapability(id)))
                row.Children.Add(ModelChoiceDetails(Program.Models.Models.Single(model => model.Id == id)));
            if (choice.ModelIds.Any(id => Program.Models.Models.SingleOrDefault(model => model.Id == id)?.Category == "wd_taggers"))
                taggers.Children.Add(row);
            else SetupModelChoices.Children.Add(row);
        }
        if (taggers.Children.Count > 0)
            SetupModelChoices.Children.Add(new Expander
            {
                Header = "本地反推模型（可选，可分别选择）", Content = taggers,
                HorizontalAlignment = HorizontalAlignment.Stretch, HorizontalContentAlignment = HorizontalAlignment.Stretch
            });
    }

    private Control ModelChoiceDetails(ModelItem model)
    {
        var status = State.SetupPlan?.ModelInventory.FirstOrDefault(item => item.Model.Id == model.Id);
        var details = new StackPanel { Spacing = 6 };
        var location = status?.FoundPath ?? status?.Destination;
        details.Children.Add(BodyText("位置：" + (string.IsNullOrWhiteSpace(location) ? "选择后检查实际模型目录" : location)));
        var source = model.SourceUrl.Length > 0 ? model.SourceUrl
            : (model.IsPackage ? model.Files.SelectMany(file => file.Urls) : model.Urls).FirstOrDefault() ?? "";
        details.Children.Add(BodyText("来源：" + source));
        if (Uri.TryCreate(source, UriKind.Absolute, out var sourceUri) && sourceUri.Scheme == "https")
            details.Children.Add(new HyperlinkButton { Content = "查看来源", NavigateUri = sourceUri, HorizontalAlignment = HorizontalAlignment.Left });
        details.Children.Add(BodyText("许可：" + model.License));
        if (Uri.TryCreate(model.LicenseUrl, UriKind.Absolute, out var licenseUri) && licenseUri.Scheme == "https")
            details.Children.Add(new HyperlinkButton { Content = "查看许可", NavigateUri = licenseUri, HorizontalAlignment = HorizontalAlignment.Left });
        return new Expander
        {
            Header = model.Name + " · " + Bytes(model.Size) + " · " + (status?.State ?? "待检查"), Content = details,
            HorizontalAlignment = HorizontalAlignment.Stretch, HorizontalContentAlignment = HorizontalAlignment.Stretch
        };
    }

    private void UpdateBatch(StackPanel panel, ProgressBar bar, TextBlock details)
    {
        panel.IsVisible = Visible(State.BatchProgress is not null);
        ProgressMotion.SetRunning(bar, State.Busy && !pauseRequested && State.BatchProgress is not null);
        if (State.BatchProgress is not { } batch) return;
        bar.Value = batch.Percent;
        details.Text = $"整批模型 {batch.CompletedItems}/{batch.TotalItems} 项 · {batch.Percent:N1}%\n{Bytes(batch.Received)} / {Bytes(batch.Total)}"
            + (batch.BytesPerSecond > 0 ? $" · {batch.BytesPerSecond / 1048576d:N1} MiB/s" : "");
    }

    private void UpdateInstallation()
    {
        StopInstallingServicesButton.IsVisible = Visible(!State.Busy && State.SetupCanStopStarted);
        InstallingTitle.Text = State.Busy ? "正在准备创作环境。" : string.IsNullOrEmpty(State.SetupError) ? "准备好后，继续安装。" : "安装遇到了问题。";
        InstallationHelp.Text = State.Busy ? "首次准备需要一些时间，可以在下方查看每个阶段的状态。"
            : State.SetupServicesReached && State.SetupError.Length > 0 ? "服务已启动，运行检查尚未通过。请查看日志后重试。"
            : "已完成的内容会保留。可以继续，也可以更改下载来源后重新检查。";
        CurrentOperation.Text = string.IsNullOrWhiteSpace(State.SetupStatusText) ? "等待继续安装" : State.SetupStatusText;
        TransferDetails.Text = State.ProgressText;
        var running = State.Busy && !pauseRequested;
        ProgressMotion.SetRunning(FileProgress, running);
        if (State.DependencyProgressView is { } dependency)
        {
            CurrentOperation.Text = dependency.Heading;
            TransferDetails.Text = dependency.Detail + (dependency.QuietNotice.Length > 0 ? "\n" + dependency.QuietNotice : "");
            FileProgress.IsIndeterminate = running && dependency.Indeterminate;
            FileProgress.Value = dependency.Percent;
        }
        else
        {
            FileProgress.IsIndeterminate = running && State.SetupDownloadPercent < 0;
            FileProgress.Value = Math.Max(0, State.SetupDownloadPercent);
        }
        UpdateBatch(BatchPanel, BatchBar, BatchDetails);
        var signature = string.Join("\n", State.SetupStages.Select(stage => $"{stage.StageId}|{stage.Status}|{stage.Detail}"));
        if (signature == stageSignature) return;
        stageSignature = signature;
        StageList.ItemsSource = State.SetupStages.Select(stage => new SetupStageRow(
            StageTitle(stage.StageId), stage.Detail, StageState(stage.Status), StageMarker(stage.Status),
            PageBrush(stage.Status switch
            {
                SetupStageStatus.Complete => "StudioSuccessBrush",
                SetupStageStatus.Failed => "StudioDangerBrush",
                SetupStageStatus.Paused => "StudioWarningBrush",
                SetupStageStatus.Running => "StudioAccentBrush",
                _ => "StudioSecondaryBrush"
            }))).ToArray();
    }

    private SetupCompletionPresentation CompletionPresentation() => SetupCompletionPresentation.Resolve(
        State.SetupModelsReadiness, State.SetupModelReviewVisible, State.SetupCanDownloadModels,
        State.SetupCanResumeModels,
        State.SetupCompletionOperation == SetupCompletionOperation.StartWorkbench && State.SetupError.Length > 0,
        State.SetupError.Length > 0, State.Setup.RuntimeVerified, State.Setup.ConfigurationIssues.Length > 0);

    private void UpdateCompletion()
    {
        var presentation = CompletionPresentation();
        CompletionTitle.Text = presentation.Title;
        CompletionHelp.Text = presentation.Description;
        if (State.SetupServicesReached && State.SetupError.Length > 0)
        {
            CompletionTitle.Text = "服务已启动，检查需要处理。";
            CompletionHelp.Text = State.SetupError;
        }
        ServiceAddresses.Text = $"工作台  {State.Config.WebUrl}\nComfyUI  {State.Config.ComfyUrl}";
        ManualOpenDone.IsVisible = Visible(State.BrowserOpenPending && State.Setup.RuntimeVerified);
        ManualOpenDone.IsEnabled = !State.Busy;
        StopSetupServicesButton.IsVisible = Visible(State.SetupCanStopStarted);
        StopSetupServicesButton.IsEnabled = !State.Busy;
        RepairSetupButton.IsVisible = Visible(State.SetupError.Length > 0);
        RepairSetupButton.IsEnabled = !State.Busy;
        SetupLogDirectoryButton.IsVisible = Visible(State.SetupError.Length > 0 || State.Setup.ConfigurationIssues.Length > 0);
        SmokeButton.IsEnabled = !State.Busy && State.Setup.InstallFinished;
        PrepareAssistantButton.Content = State.Config.ReadOnlyConnection ? "查看提示词助手与补齐选项" : "准备或配置提示词助手";
        PrepareAssistantButton.IsEnabled = !State.Busy;
        CompletionSummary.Text = (State.Setup.Fresh ? "独立创作环境已安装。" : "现有 ComfyUI 已连接。")
            + "\n" + State.Config.ComfyRoot;
        var hasConfigurationIssues = State.Setup.ConfigurationIssues.Length > 0;
        ConfigurationIssuesPanel.IsVisible = Visible(hasConfigurationIssues);
        ConfigurationIssuesTitle.Text = State.Setup.RuntimeVerified ? "生成资源待配置" : "上次发现的资源问题（待重新检查）";
        ConfigurationIssuesSummary.Text = string.Join("\n", State.Setup.ConfigurationIssues.Select(issue => "• " + issue.Message));
        var assistantState = SetupAssistantPresentation.Resolve(State.Setup);
        StepAssistant.Text = (assistantState.Configured ? "✓  " : "—  ") + "提示词助手 · " + assistantState.Status;
        AutomationProperties.SetName(StepAssistant, "提示词助手，" + assistantState.Status);
        CompletionAssistantSummary.Text = "提示词助手 · " + assistantState.Status + "\n" + assistantState.Description;
        var ready = State.SetupModelsReadiness == SetupModelReadiness.Ready && State.Setup.RuntimeVerified && !hasConfigurationIssues;
        var attention = State.SetupModelsReadiness is SetupModelReadiness.NeedsAttention or SetupModelReadiness.ScanFailed;
        CompletionIcon.Text = ready ? "\uE73E" : attention || hasConfigurationIssues ? "\uE7BA" : "\uE946";
        CompletionIcon.Foreground = PageBrush(ready ? "StudioSuccessBrush" : attention || hasConfigurationIssues ? "StudioWarningBrush" : "StudioAccentBrush");
        UpdateCompletionMotion(ready);
        MissingModelsPanel.IsVisible = Visible(State.SetupMissingModels.Count > 0 && !State.SetupModelReviewVisible);
        MissingModelsText.Text = string.Join("\n", State.SetupMissingModels.Select(name => "• " + name));
        ModelReviewPanel.IsVisible = Visible(State.SetupModelReviewVisible && State.SetupModelReview is not null);
        if (State.SetupModelReview is { } review && !ReferenceEquals(review, renderedModelReview))
        {
            renderedModelReview = review;
            ModelDownloadEstimate.Text = $"可下载 {review.DownloadableItems.Length} 项 · 已知剩余下载 {Bytes(review.RemainingBytes)}";
            ModelReviewItems.Children.Clear();
            foreach (var item in review.Items)
            {
                var row = new StackPanel { Spacing = 6 };
                row.Children.Add(new TextBlock
                {
                    Text = item.Name + " · " + item.Status.State,
                    TextWrapping = TextWrapping.Wrap,
                    FontWeight = FontWeight.SemiBold,
                    Foreground = PageBrush("StudioTextBrush")
                });
                row.Children.Add(BodyText("位置：" + item.Location));
                row.Children.Add(BodyText("来源：" + item.Source));
                if (!string.IsNullOrWhiteSpace(item.Issue)) row.Children.Add(BodyText(item.Issue));
                if (!string.IsNullOrWhiteSpace(item.OpenDirectory) && !string.IsNullOrWhiteSpace(item.Issue))
                {
                    var folder = item.OpenDirectory;
                    var open = new Button { Content = "打开文件夹处理", HorizontalAlignment = HorizontalAlignment.Left };
                    open.Click += (_, _) => RunUi(() =>
                    {
                        var existing = folder;
                        while (!Directory.Exists(existing)) existing = Path.GetDirectoryName(existing)
                            ?? throw new DirectoryNotFoundException("未找到可打开的目录，请检查模型位置。");
                        Program.Open(existing);
                    });
                    row.Children.Add(open);
                }
                ModelReviewItems.Children.Add(row);
            }
        }
        var downloading = State.Busy && State.SetupCompletionOperation == SetupCompletionOperation.DownloadModels;
        CompletionProgressPanel.IsVisible = Visible(State.Busy);
        var running = State.Busy && !pauseRequested;
        ProgressMotion.SetRunning(CompletionProgress, running);
        CompletionProgress.IsIndeterminate = running && (!downloading || State.SetupDownloadPercent < 0);
        CompletionProgress.Value = Math.Max(0, State.SetupDownloadPercent);
        UpdateBatch(CompletionBatchPanel, CompletionBatchBar, CompletionBatchDetails);
        CompletionOperationText.Text = State.SetupStatusText;
        CompletionTransfer.Text = downloading ? State.ProgressText : "";
        PrimaryButton.Content = State.Busy
            ? downloading ? pauseRequested ? "正在暂停…" : "暂停" : State.SetupCompletionOperation == SetupCompletionOperation.StartWorkbench ? "正在启动…" : "正在检查…"
            : presentation.PrimaryLabel;
        PrimaryButton.IsEnabled = downloading ? !pauseRequested : !State.Busy && presentation.PrimaryAction != SetupCompletionAction.None;
        SecondaryButton.Content = "跳过剩余可选项";
        FooterHint.Text = State.Busy ? State.SetupStatusText
            : State.SetupCompletionOperation == SetupCompletionOperation.StartWorkbench && State.SetupError.Length > 0
                ? "启动未完成。查看日志并处理问题后，可以重试。"
                : State.SetupCanResumeModels ? "已完成的下载会保留，可以继续下载或稍后再开始。"
                : State.SetupModelsReadiness == SetupModelReadiness.ScanFailed ? "检查未完成，请查看日志并重新检查。"
                : State.SetupModelsReadiness == SetupModelReadiness.Ready
                    ? hasConfigurationIssues ? "可以进入工作台选择兼容模型；打开前会重新检查当前运行状态。" : "打开前会重新检查当前运行状态。"
                    : "请先准备全部必需模型，再完成运行检查。";
    }

    private void UpdateCompletionMotion(bool ready)
    {
        if (completionReady == ready) return;
        completionReady = ready;
        MotionPreferences.Finish(CompletionIcon);
        if (!ready || !IsLoaded || !IsEffectivelyVisible || !Shell.AnimateNavigation) return;

        var start = TransformOperations.CreateBuilder(1);
        start.AppendScale(.92, .92);
        CompletionIcon.RenderTransform = start.Build();
        CompletionIcon.Opacity = .68;
        var duration = TimeSpan.FromMilliseconds(190);
        CompletionIcon.Transitions =
        [
            new DoubleTransition { Property = OpacityProperty, Duration = duration, Easing = MotionPreferences.EaseOut },
            new TransformOperationsTransition { Property = RenderTransformProperty, Duration = duration, Easing = MotionPreferences.EaseOut }
        ];
        CompletionIcon.RenderTransform = TransformOperations.Identity;
        CompletionIcon.Opacity = 1;
    }

    private static TextBlock BodyText(string text) => new()
    {
        Text = text,
        Classes = { "StudioBodyStyle" },

    };

    private void UpdateIssueActions()
    {
        var preflight = State.SetupPreflight;
        if (preflight is not null && ReferenceEquals(preflight, renderedPreflight)) return;
        renderedPreflight = preflight;
        IssueActions.Children.Clear();
        if (preflight is null)
        {
            // Path/Python validation can fail before a plan is available.
            if (State.Busy || string.IsNullOrWhiteSpace(State.SetupError)) return;
            IssuesPanel.IsVisible = true;
            if (State.Setup.Fresh && ImportDetectedRoot.IsVisible == true)
                AddIssueAction("导入这个已有环境", ImportSelectedRoot);
            AddIssueAction("检查目录与 Python", () => EditLocation(!State.Setup.Fresh));
            return;
        }
        var codes = preflight.Issues.Select(issue => issue.Code).ToHashSet();
        if (codes.Overlaps(["target_not_empty", "target_access", "directory_access", "volume_unavailable", "disk_space", "temporary_directory", "long_path", "install_root_has_environment"]))
            AddIssueAction("更换安装位置", () => EditLocation(false));
        if (codes.Overlaps(["python", "import_probe"]))
            AddIssueAction("检查目录与 Python", () => EditLocation(true));
        if (codes.Overlaps(["system", "nvidia_missing", "nvidia_driver", "nvidia_probe", "target_not_empty"]))
            AddIssueAction("连接已有 ComfyUI", () => State.SetSetupMode(false));
        if (codes.Overlaps(["nvidia_missing", "nvidia_driver", "nvidia_probe"]))
            AddIssueAction("返回重新检测显卡", () => State.MoveSetupTo(SetupStep.Welcome));
        if (codes.Contains("cache_invalid"))
            AddIssueAction("查看日志与文件位置", Shell.ShowSetupLogs);
    }

    private void AddIssueAction(string text, Action action)
    {
        var button = new Button { Content = text, HorizontalAlignment = HorizontalAlignment.Left };
        button.Click += (_, _) => { if (!State.Busy) RunUi(action); };
        IssueActions.Children.Add(button);
    }

    private void EditLocation(bool python)
    {
        State.MoveSetupTo(SetupStep.Location);
        Refresh();
        if (python)
        {
            PythonSettings.IsExpanded = true;
            PythonBox.Focus();
        }
        else RootBox.Focus();
    }

    private void ImportDetectedRoot_Click(object? sender, RoutedEventArgs e) => ImportSelectedRoot();

    private void ImportSelectedRoot()
    {
        var selected = State.Setup.Draft.InstallRoot;
        State.SetSetupMode(false);
        LoadFields();
        RootBox.Text = selected;
    }

    private void NetworkMode_Changed(object? sender, SelectionChangedEventArgs e)
    {
        if (loading || SetupProxy is null) return;
        SetupProxy.IsEnabled = (SetupNetworkMode.SelectedItem as ComboBoxItem)?.Tag?.ToString() == "custom";
        SaveDraft();
    }

    private void WelcomeChoices_SizeChanged(object? sender, SizeChangedEventArgs e)
    {
        var narrow = e.NewSize.Width < 620;
        Grid.SetColumn(ImportChoice, narrow ? 0 : 1);
        Grid.SetRow(ImportChoice, narrow ? 1 : 0);
        Grid.SetColumnSpan(ImportChoice, narrow ? 2 : 1);
        Grid.SetColumnSpan((Control)WelcomeChoices.Children[0], narrow ? 2 : 1);
    }

    private async void DetectAgain_Click(object? sender, RoutedEventArgs e)
    {
        if (State.Busy) return;
        localError = "";
        try { await State.RefreshSetupSystemAsync(); }
        catch (Exception ex) { ShowLocalError(ex); }
    }

    private async void RecheckModels_Click(object? sender, RoutedEventArgs e)
    {
        if (State.Busy) return;
        localError = "";
        try { await State.ReviewSetupModelsAsync(); }
        catch (Exception ex) { ShowLocalError(ex); }
    }

    private static string StageTitle(string id) => id switch
    {
        "tools" => "准备安装工具", "comfy" => "准备 ComfyUI", "python" => "准备独立运行环境",
        "torch" => "准备显卡运行环境", "dependencies" => "安装运行所需组件", "nodes" => "准备必要节点",
        "validation" => "检查运行组件", "models" => "准备所选模型", "verify" => "最终检查", _ => id
    };
    private static string StageState(SetupStageStatus status) => status switch
    {
        SetupStageStatus.Running => "进行中", SetupStageStatus.Complete => "已完成",
        SetupStageStatus.Paused => "已暂停", SetupStageStatus.Failed => "待重试", _ => "等待"
    };
    private static string StageMarker(SetupStageStatus status) => status switch
    {
        SetupStageStatus.Running => "●", SetupStageStatus.Complete => "✓",
        SetupStageStatus.Paused => "Ⅱ", SetupStageStatus.Failed => "!", _ => "○"
    };
    private static string Bytes(long bytes) => bytes >= 1024L * 1024 * 1024
        ? $"{bytes / 1073741824d:N1} GiB" : $"{bytes / 1048576d:N1} MiB";

    private void Root_Changed(object? sender, TextChangedEventArgs e)
    {
        if (loading) return;
        var changed = !Inventory.SameImportSelection(State.Setup.Draft.ComfyRoot, RootBox.Text ?? "");
        if (changed && !State.Setup.Fresh) { accessRevision++; ConnectOnly.IsChecked = true; }
        if ((PythonBox.Text ?? "").Length > 0 && changed)
        {
            loading = true;
            pythonExplicit = false;
            PythonBox.Text = "";
            loading = false;
        }
        SaveDraft();
    }

    private void Python_Changed(object? sender, TextChangedEventArgs e)
    {
        if (loading) return;
        pythonExplicit = !string.IsNullOrWhiteSpace(PythonBox.Text);
        SaveDraft();
    }

    private void Input_Changed(object? sender, TextChangedEventArgs e) => SaveDraft();
    private void ExternalRepair_Click(object? sender, RoutedEventArgs e)
    {
        accessRevision++;
        SaveDraft();
    }
    private void Source_Changed(object? sender, SelectionChangedEventArgs e)
    {
        if (loading) return;
        if (SourceBox.SelectedItem is SourceProfile profile && profile.Id != "custom")
        {
            loading = true;
            GitMirrorBox.Text = profile.GitTemplate;
            ModelMirrorBox.Text = profile.HuggingFaceBase;
            PipBox.Text = profile.PipIndex;
            loading = false;
        }
        AdvancedSettings.IsExpanded = (SourceBox.SelectedItem as SourceProfile)?.Id == "custom";
        SaveDraft();
    }

    private async Task<bool> ConfirmImportAccessAsync()
    {
        if (State.Setup.Fresh || AllowExternalRepair.IsChecked == true) return true;
        var revision = accessRevision;
        var target = State.SetupConfiguration();
        using var deadline = new CancellationTokenSource(TimeSpan.FromMinutes(5));
        if (AllowLaunch.IsChecked != true)
        {
            if (await State.Services.IsLaunchGrantedAsync(target, deadline.Token))
            {
                if (!await Dialogs.ConfirmCancel(Shell, "切换为仅连接？",
                    "这套环境已获启动授权。撤销后，请先用原启动器运行 ComfyUI。", "撤销并仅连接")) return false;
                if (!active || State.Busy || accessRevision != revision || ConnectOnly.IsChecked != true) return false;
                await State.Services.RevokeLaunchAsync(target, deadline.Token);
            }
            return true;
        }
        if (await State.Services.IsLaunchGrantedAsync(target, deadline.Token)) return true;
        var request = await Task.Run(() => ServiceManager.CreateLaunchRequest(target), deadline.Token);
        if (!await Dialogs.ConfirmCancel(Shell, "允许工坊启动这套 ComfyUI？", request.Preview, "仅授权启动", DialogKind.Authorization)) return false;
        if (!active || State.Busy || accessRevision != revision || AllowLaunch.IsChecked != true) return false;
        await State.Services.GrantLaunchAsync(State.SetupConfiguration(), request, deadline.Token);
        return true;
    }

    private async void PickRoot_Click(object? sender, RoutedEventArgs e)
    {
        if (State.Busy) return;
        try
        {
            var folder = (await Shell.StorageProvider.OpenFolderPickerAsync(new() { Title = "选择安装位置或已有 ComfyUI" })).FirstOrDefault();
            if (folder?.TryGetLocalPath() is { } path && !State.Busy && active) RootBox.Text = path;
        }
        catch (Exception ex) { ShowLocalError(ex); }
    }

    private async void PickPython_Click(object? sender, RoutedEventArgs e)
    {
        if (State.Busy) return;
        try
        {
            var file = (await Shell.StorageProvider.OpenFilePickerAsync(new()
                { Title = "选择 Python", FileTypeFilter = [new("Python") { Patterns = ["*.exe"] }] })).FirstOrDefault();
            if (file?.TryGetLocalPath() is { } path && !State.Busy && active) PythonBox.Text = path;
        }
        catch (Exception ex) { ShowLocalError(ex); }
    }

    private async void Primary_Click(object? sender, RoutedEventArgs e)
    {
        if (AssistantWorking) return;
        localError = "";
        if (State.Busy)
        {
            if (Environment.TickCount64 - startedAt < 650) return;
            if (State.Setup.Step == SetupStep.Installing ||
                State.Setup.Step == SetupStep.Complete && State.SetupCompletionOperation == SetupCompletionOperation.DownloadModels)
            {
                pauseRequested = true;
                State.PauseTask();
                Refresh();
            }
            return;
        }
        try
        {
            localError = "";
            startedAt = Environment.TickCount64;
            switch (State.Setup.Step)
            {
                case SetupStep.Welcome:
                    if (State.SetupSystemSupported != true) return;
                    State.SetSetupMode(true);
                    break;
                case SetupStep.Location:
                    if (checkingAccess) return;
                    checkingAccess = true;
                    try
                    {
                        SaveDraft();
                        var revision = accessRevision;
                        if (localError.Length == 0 && await ConfirmImportAccessAsync() && revision == accessRevision
                            && active && State.Setup.Step == SetupStep.Location) await State.CheckSetupAsync();
                    }
                    finally { checkingAccess = false; }
                    break;
                case SetupStep.Review:
                    if (State.SetupCanInstall) await State.InstallSetupAsync();
                    else await State.CheckSetupAsync();
                    break;
                case SetupStep.Installing:
                    if (State.SetupCanResume) await State.ResumeSetupAsync();
                    else await State.CheckSetupAsync();
                    break;
                case SetupStep.Complete:
                    switch (CompletionPresentation().PrimaryAction)
                    {
                        case SetupCompletionAction.ReviewModels: await State.ReviewSetupModelsAsync(); break;
                        case SetupCompletionAction.DownloadModels: await State.DownloadSetupModelsAsync(); break;
                        case SetupCompletionAction.ResumeModels: await State.ResumeSetupModelsAsync(); break;
                        case SetupCompletionAction.StartWorkbench: await State.StartSetupWorkbenchAsync(); break;
                    }
                    break;
                case SetupStep.Assistant:
                    if (State.Config.ReadOnlyConnection) await State.InspectReadOnlyAssistantAsync();
                    else if (assistant?.IsConnected == true) await Assistant.SaveAsync();
                    else
                    {
                        await State.StartSetupAssistantAsync();
                        if (State.SetupAssistantReady) await Assistant.ActivateAsync();
                    }
                    break;
            }
        }
        catch (Exception ex) { ShowLocalError(ex); }
        if (active) Refresh();
    }

    private void Back_Click(object? sender, RoutedEventArgs e)
    {
        if (State.Busy && State.Setup.Step == SetupStep.Review) { State.PauseTask(); return; }
        if (State.Busy || AssistantWorking) return;
        RunUi(() =>
        {
            switch (State.Setup.Step)
            {
                case SetupStep.Welcome: Shell.CancelSetup(); break;
                case SetupStep.Location: State.MoveSetupTo(SetupStep.Welcome); break;
                case SetupStep.Review:
                case SetupStep.Installing: State.MoveSetupTo(SetupStep.Location); break;
                case SetupStep.Complete: Shell.CancelSetup(); break;
            }
        });
    }

    private async void Secondary_Click(object? sender, RoutedEventArgs e)
    {
        if (State.Busy || AssistantWorking) return;
        if (State.Setup.Step == SetupStep.Assistant)
        {
            assistant?.ClearSession();
            try { await State.FinishSetupAssistantAsync(configured: false); }
            catch (Exception ex) { ShowLocalError(ex); }
            return;
        }
        if (State.Setup.Step == SetupStep.Installing && State.SetupCanSkipOptional)
        {
            RunUi(State.SkipSetupOptionalModels);
            return;
        }
        if (State.Setup.Step == SetupStep.Complete)
        {
            if (State.SetupCanSkipOptional) RunUi(State.SkipSetupOptionalModels);
            return;
        }
        RunUi(() =>
        {
            switch (State.Setup.Step)
            {
                case SetupStep.Welcome:
                    State.SetSetupMode(false);
                    break;
                case SetupStep.Installing: State.MoveSetupTo(SetupStep.Location); break;
            }
        });
    }

    private void Downloads_Click(object? sender, RoutedEventArgs e)
    {
        var owner = State.DownloadTasks.Owners.Where(o => o.Kind is "setup" or "install")
            .Where(o => string.Equals(o.EnvironmentRoot.TrimEnd(Path.DirectorySeparatorChar),
                State.Config.ComfyRoot.TrimEnd(Path.DirectorySeparatorChar), StringComparison.OrdinalIgnoreCase))
            .OrderByDescending(o => o.CreatedAt).FirstOrDefault();
        Shell.OpenDownloads(5, owner?.Id);
    }

    private void Logs_Click(object? sender, RoutedEventArgs e)
    {
        if (!AssistantWorking) RunUi(Shell.ShowSetupLogs);
    }

    private async void CopyWorkbench_Click(object? sender, RoutedEventArgs e)
    {
        try { if (Shell.Clipboard is { } clipboard) await clipboard.SetTextAsync(State.Config.WebUrl); }
        catch (Exception ex) { ShowLocalError(ex); }
    }

    private void StopSetupServices_Click(object? sender, RoutedEventArgs e) => RunUi(State.StopSetupStartedServices);
    private void ManualOpenDone_Click(object? sender, RoutedEventArgs e) => RunUi(State.FinishSetupAfterManualOpen);
    private void OpenLogDirectory_Click(object? sender, RoutedEventArgs e) => State.OpenLogDirectories();
    private void RepairSetup_Click(object? sender, RoutedEventArgs e) => RunUi(() => State.MoveSetupTo(SetupStep.Location));

    private async void PrepareAssistant_Click(object? sender, RoutedEventArgs e)
    {
        if (State.Busy || preparingAssistant) return;
        preparingAssistant = true;
        Refresh();
        try
        {
            if (State.Config.ReadOnlyConnection)
            {
                if (State.Setup.Step == SetupStep.Complete)
                {
                    State.MoveSetupTo(SetupStep.Assistant);
                    return;
                }
                if (await Dialogs.Confirm(XamlRoot, "查看允许补齐的改动", "将在导入草稿中选择提示词助手。检查页会列出节点、依赖和目录，确认安装后才会写入原环境。", "查看改动"))
                    State.ReviewAssistantRepair();
                return;
            }
            if (ReferenceEquals(sender, RepairAssistantButton) || State.Setup.AssistantAvailable != true || State.Setup.AssistantDetail.Contains("兼容"))
            {
                if (State.SetupCanStopStarted)
                {
                    if (!await Dialogs.Confirm(XamlRoot, "暂停本次启动的服务", "准备插件前需要暂时停止服务。确认后先检查队列，空闲时停止本次向导启动的服务。", "确认并检查", kind: DialogKind.Destructive)) return;
                    await State.StopIdleSetupServicesAsync();
                }
                State.ClearSetupFeedback();
                var plan = await State.PreviewFeaturePreparationAsync(["prompt-assistant"]);
                if (plan is null || !active || !State.SetupActive) return;
                if (State.FeaturePreparationPreflightIssue.Length > 0)
                {
                    await Dialogs.Error(XamlRoot, State.FeaturePreparationPreflightIssue, "准备提示词助手");
                    return;
                }
                if (!await Dialogs.Confirm(XamlRoot, "准备提示词助手", FeaturePreparation.Describe(plan), "确认准备")) return;
                await State.StartFeaturePreparationAsync(plan);
                if (State.SetupError.Length > 0) return;
            }
            State.MoveSetupTo(SetupStep.Assistant);
            await State.StartSetupAssistantAsync();
            if (State.SetupAssistantReady) await Assistant.ActivateAsync();
        }
        catch (Exception ex) { ShowLocalError(ex); }
        finally { preparingAssistant = false; if (active) Refresh(); }
    }

    private async void Smoke_Click(object? sender, RoutedEventArgs e)
    {
        if (State.Busy || smokePolling is not null) return;
        using var polling = new CancellationTokenSource();
        smokePolling = polling;
        SmokePreview.Source = null;
        SmokeResult.Text = "正在检查服务并试生成…";
        try
        {
            var image = await State.GenerateSetupTestAsync(polling.Token, (SmokeModel.SelectedItem as ComboBoxItem)?.Tag as string);
            if (!active || polling.IsCancellationRequested) return;
            if (image is null) { SmokeResult.Text = State.SetupError; return; }
            SmokeResult.Text = "图片已保存，正在读取预览…";
            using var http = new HttpClient(new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false });
            if (!image.IsLoopback || image.Port != State.Config.WebPort) throw new InvalidDataException("试生成预览地址无效。");
            var bytes = await http.GetByteArrayAsync(image, polling.Token);
            if (!active || polling.IsCancellationRequested) return;
            using var stream = new MemoryStream(bytes);
            SmokePreview.Source = new Avalonia.Media.Imaging.Bitmap(stream);
            SmokeResult.Text = "试生成成功，图片已保存到工作台历史记录。";
        }
        catch (Exception ex) { if (active && !polling.IsCancellationRequested) SmokeResult.Text = ex.Message; }
        finally { smokePolling = null; }
    }
    private void RunUi(Action action)
    {
        localError = "";
        try { action(); }
        catch (Exception ex) { ShowLocalError(ex); }
    }
    private void ShowLocalError(Exception ex)
    {
        localError = ex.Message;
        State.AppendLog(ex.Message);
        ErrorBar.Message = localError;
        ErrorBar.IsOpen = true;
    }
}

public sealed record SetupStageRow(string Title, string Detail, string State, string Marker, IBrush Brush);
