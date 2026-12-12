using Anima.Launcher.Core;

namespace Anima.Launcher;

internal partial class LauncherSession
{
    public List<string> SetupOptionalFailures { get; } = [];
    private readonly HashSet<string> setupFailedOptionalModelIds = new(StringComparer.Ordinal);
    private readonly List<SetupRuntimeIssue> setupEnvironmentFailures = [];
    public bool SetupRequiredModelsReady { get; private set; }
    public bool SetupCanSkipOptional => !Busy && Setup.InstallFinished && Setup.ModelsPending
        && SetupRequiredModelsReady && Setup.RuntimeVerified && SetupOptionalFailures.Count > 0;
    public Task SelectSetupModelsAsync(SetupModelChoice choice, bool selected)
    {
        if (Busy || Setup.Step != SetupStep.Review) return Task.CompletedTask;
        var choices = SetupModelSelection.Choices(hostRuntime.Models, hostRuntime.ModelProfiles, Setup.Draft.SelectedProfile, includeBase: !Setup.Fresh,
            selectedModelIds: Setup.OptionalModelIds);
        Setup.OptionalModelIds = SetupModelSelection.SetChoiceSelected(choices, Setup.OptionalModelIds ?? [], choice.Id, selected);
        InvalidateSetupReview();
        Setup.SelectionNeedsReview = true;
        PersistSetup();
        NotifySetup();
        return Task.CompletedTask;
    }

    private async Task RunSetupSelectedModelsAsync(string[] modelIds, CancellationToken ct)
    {
        SetupOptionalFailures.Clear();
        setupFailedOptionalModelIds.Clear();
        foreach (var issue in setupEnvironmentFailures)
        {
            SetupOptionalFailures.Add(issue.Message);
            setupFailedOptionalModelIds.Add(issue.ModelId);
        }
        SetupRequiredModelsReady = false;
        Setup.RuntimeVerified = false;
        SetupError = "";
        SetupNotice = "";
        ClearBatchProgress();
        UpdateSetupProgress(new("models", "确认所选模型并补齐缺失文件", SetupStageStatus.Running));
        SetStatus("正在校验所选模型，已有文件会复用；大模型校验需要一些时间…");
        var required = SetupModelSelection.RequiredForPlan(activeInstallationPlan, OperationModels, OperationProfiles, Config.SelectedProfile)
            .Select(m => m.Id).ToHashSet();
        var optional = modelIds.Where(id => !SetupFeatures.IsCapability(id) && !required.Contains(id) && !Setup.SkippedOptionalModelIds.Contains(id)).ToHashSet();
        var scan = await ResolveModelIdsAsync(required.ToArray(), true, ct);
        // Resolve optional resources separately: an unavailable optional runtime must
        // not prevent required generation models from downloading.
        foreach (var id in optional)
        {
            try { scan.AddRange(await ResolveModelIdsAsync([id], true, ct)); }
            catch (Exception ex) when (ex is not OperationCanceledException)
            {
                var name = hostRuntime.Models.Models.FirstOrDefault(model => model.Id == id)?.Name ?? id;
                SetupOptionalFailures.Add(name + "：" + ex.Message);
                setupFailedOptionalModelIds.Add(id);
            }
        }
        var missing = scan.Where(item => item.Missing).ToList();
        await DownloadModelsAsync(missing, ct, optional);
        foreach (var item in scan.Where(item => !item.Missing && item.Model.Category == "diffusion_models"))
            await ModelMetadata.EnsureDefaultAsync(Config, OperationRuntime, OperationModels, OperationProfiles,
                item.FoundPath!, ct, AppendLog);
        var verified = await ResolveModelIdsAsync(required.ToArray(), true, ct);
        if (verified.Count != required.Count || verified.Any(item => item.Missing))
            throw new InvalidOperationException("基础模型尚未齐备，请处理模型检查结果后重试。");
        await ScanSetupModelsAsync(ct);
        await VerifySetupRuntimeAsync(required.Concat(optional).ToArray(), ct);
        SetupRequiredModelsReady = true;
        if (SetupOptionalFailures.Count > 0)
        {
            UpdateSetupProgress(new("models", "基础模型已就绪，部分可选功能或模型未完成", SetupStageStatus.Failed));
            throw new InvalidOperationException("环境已安装，以下可选功能或模型未完成。可以重试失败项，或跳过剩余可选项。\n" + string.Join("\n", SetupOptionalFailures));
        }
        UpdateSetupProgress(new("models", "所选模型已校验", SetupStageStatus.Complete));
        SetStatus("安装完成。必需模型、节点、模型分类和词库检查已通过。");
        AdvanceAfterSetupModels();
    }

    private void AdvanceAfterSetupModels()
    {
        Setup.ModelsPending = false;
        Setup.OptionalReviewAtCompletion = false;
        Setup.Draft = Config.Clone();
        Setup.Step = SetupRouting.AfterModels(Setup);
        setupRetryAvailable = false;
        SetupError = "";
        SetupNotice = "";
        PersistSetup();
        NotifySetup();
    }

    public void SkipSetupOptionalModels()
    {
        if (!SetupCanSkipOptional) return;
        Setup.SkippedOptionalModelIds = SetupModelSelection.ExpandSkippedOptionalIds(OperationModels, OperationProfiles,
            Config.SelectedProfile, Setup.SkippedOptionalModelIds.Concat(setupFailedOptionalModelIds),
            allowBase: (activeInstallationPlan ?? Setup.ReviewedPlan) is { ResourcePolicyVersion: > 0, Fresh: false },
            selectedModelIds: Setup.OptionalModelIds);
        Setup.OptionalModelIds = Setup.OptionalModelIds.Except(Setup.SkippedOptionalModelIds).ToArray();
        Setup.FailedFeatureIds = [];
        setupEnvironmentFailures.Clear();
        var completing = Setup.Step == SetupStep.Complete;
        AdvanceAfterSetupModels();
        if (completing) { Setup.Step = SetupStep.Complete; PersistSetup(); }
        SetupNotice = "已跳过未完成的可选功能，可稍后在模型资源页一键准备完整功能。";
        NotifySetup();
    }

    public async Task FinishSetupAssistantAsync(bool configured)
    {
        if (Busy || Setup.Step != SetupStep.Assistant) return;
        // The local editor reports success after saving the model selection.
        Setup.AssistantStatus = configured ? AssistantSetupStatus.Configured : AssistantSetupStatus.Skipped;
        Setup.AssistantDetail = "";
        Setup.Step = SetupStep.Complete;
        SetupError = "";
        PersistSetup();
        NotifySetup();
        await RefreshSetupCompletionAsync();
    }

    private async Task CheckSavedAssistantAsync(CancellationToken ct)
    {
        if (Setup.AssistantStatus is not (AssistantSetupStatus.Saved or AssistantSetupStatus.Configured)) return;
        Setup.AssistantStatus = AssistantSetupStatus.Saved;
        try
        {
            using var client = new PromptAssistantClient(Config);
            if ((await client.Services(ct)).Any(service => service.Models.Count > 0))
            {
                Setup.AssistantStatus = AssistantSetupStatus.Configured;
                Setup.AssistantDetail = "";
            }
            else
            {
                Setup.AssistantStatus = AssistantSetupStatus.Pending;
                Setup.AssistantDetail = "";
            }
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { throw; }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or InvalidDataException
            or System.Text.Json.JsonException or System.Security.Cryptography.CryptographicException)
        { Setup.AssistantDetail = "无法读取提示词服务配置，请在启动器设置中检查。"; }
    }
}
