using Anima.Launcher.Core;
using Anima.Launcher.Pages;
using Anima.Launcher.ViewModels;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Media;
using Avalonia.VisualTree;
using static Anima.Launcher.DesktopTests.DesktopFixture;

namespace Anima.Launcher.DesktopTests;

public sealed partial class DesktopTests
{
    private static void AssertPageInk(MainWindow shell, IBrush? brush, string resource) =>
        Assert.Equal(Assert.IsAssignableFrom<ISolidColorBrush>(shell.ThemeBrush(resource)).Color,
            Assert.IsAssignableFrom<ISolidColorBrush>(brush).Color);

    [Fact]
    public Task PagePolishEmptyLogsKeepTheBufferClean() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            shell.GoToPage(3);
            await LayoutAsync(shell);
            var page = Page<LogsPage>(shell);
            var box = Find<TextBox>(page, "LogBox");
            var vm = Assert.IsType<LogsViewModel>(page.DataContext);
            Click(page.GetVisualDescendants().OfType<Button>().Single(b => b.Content as string == "清空视图"));
            Assert.Contains("暂无日志", box.PlaceholderText);
            vm.ErrorsOnly = true;
            Assert.Contains("清除筛选", box.PlaceholderText);
            Assert.Empty(box.Text!);
            vm.ResetCommand.Execute(null);
            Assert.Contains("暂无日志", box.PlaceholderText);
            shell.State.AppendLog("new log");
            await WaitForUiAsync(shell, () => box.Text?.Contains("new log") == true);
            Assert.DoesNotContain("暂无日志", box.Text);
        });

    [Fact]
    public Task PagePolishCardIconAndStatusFeedbackStayInSync() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            shell.GoToPage(4);
            await LayoutAsync(shell);
            var page = Page<SettingsPage>(shell);
            var card = page.GetVisualDescendants().OfType<Card>().Single(c => c.Header == "保存设置");
            var icon = Find<Viewbox>(card, "IconHost");
            var header = Find<TextBlock>(card, "HeaderText");
            double CenterY(Control c) => c.TranslatePoint(new Point(0, c.Bounds.Height / 2), card)!.Value.Y;
            Assert.InRange(Math.Abs(CenterY(header) - CenterY(icon)), 0, 1);
            var message = new SelectableTextBlock { Classes = { "StudioBodyStyle" } };
            card.ActionContent = message;
            await LayoutAsync(shell);
            message.SetStatusMessage("error", MessageTone.Error);
            AssertPageInk(shell, message.Foreground, "StudioDangerBrush");
            message.SetStatusMessage("loading");
            AssertPageInk(shell, message.Foreground, "StudioSecondaryBrush");
            message.SetStatusMessage("saved", MessageTone.Success);
            AssertPageInk(shell, message.Foreground, "StudioSuccessBrush");
            shell.ApplyTheme("dark");
            await LayoutAsync(shell);
            AssertPageInk(shell, message.Foreground, "StudioSuccessBrush");
        });

    [Fact]
    public Task PagePolishModelBadgeTracksTransfersAndTheme() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            var model = new ModelItem("test", "test", "基础", "diffusion_models", "test.safetensors", [],
                100, new string('a', 64), ["https://example.invalid/model"], "", "");
            var row = new ModelRow(new ModelStatus(model, "缺失", null, model.RelativePath));
            shell.State.Rows.Add(row);
            shell.GoToPage(2);
            await RenderPage<ModelsPage>(shell, capture: false);
            var badge = Assert.Single(Page<ModelsPage>(shell).GetVisualDescendants().OfType<ModelStatusBadge>());
            var label = Assert.IsType<TextBlock>(badge.Child);
            AssertPageInk(shell, label.Foreground, "StudioWarningBrush");
            void Transfer(DownloadTaskStatus status) =>
                row.UpdateDownload(new("test", model.Id, status, "", 0, 100, 0, "", false, false, false, []), false);
            Transfer(DownloadTaskStatus.Running);
            AssertPageInk(shell, label.Foreground, "StudioAccentInkBrush");
            Transfer(DownloadTaskStatus.Failed);
            AssertPageInk(shell, label.Foreground, "StudioDangerBrush");
            Transfer(DownloadTaskStatus.Completed);
            AssertPageInk(shell, label.Foreground, "StudioWarningBrush");
            row.UpdateStatus(row.Status with { State = "已校验", FoundPath = model.RelativePath });
            AssertPageInk(shell, label.Foreground, "StudioSuccessBrush");
            shell.ApplyTheme("dark");
            await LayoutAsync(shell);
            AssertPageInk(shell, label.Foreground, "StudioSuccessBrush");
            AssertPageInk(shell, badge.Background, "StudioSuccessSoftBrush");
            Transfer(DownloadTaskStatus.Canceled);
            AssertPageInk(shell, label.Foreground, "StudioSecondaryBrush");
            row.UpdateDownload(null, false);
            AssertPageInk(shell, label.Foreground, "StudioSuccessBrush");
        });

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public Task PagePolishWizardWaitsForVerifiedReadiness(bool animate) =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = animate;
            var wizard = Page<SetupPage>(shell);
            var completed = Find<TextBlock>(wizard, "StepComplete");
            var icon = Find<TextBlock>(wizard, "CompletionIcon");
            Assert.Null(completed.Transitions);
            var state = shell.State;
            state.Setup.Fresh = false; // Existing environment with no required model downloads.
            state.Setup.InstallFinished = true;
            state.MoveSetupTo(SetupStep.Complete);
            await state.RefreshSetupCompletionAsync();
            await WaitForUiAsync(shell, () => icon.IsLoaded);
            Assert.Equal(SetupModelReadiness.Ready, state.SetupModelsReadiness);
            Assert.Equal(animate, completed.Transitions is not null);
            Assert.Null(icon.Transitions);
            Assert.NotEqual("\uE73E", icon.Text);
            state.Setup.RuntimeVerified = true;
            state.MoveSetupTo(SetupStep.Complete);
            await WaitForUiAsync(shell, () => icon.Text == "\uE73E");
            Assert.Equal(animate, icon.Transitions is not null);
            await WaitForUiAsync(shell, () =>
            {
                AvaloniaHeadlessPlatform.ForceRenderTimerTick();
                return icon.Opacity == 1 && icon.RenderTransform?.Value.IsIdentity != false && completed.Opacity == 1;
            });
            var previous = icon.Transitions;
            state.MoveSetupTo(SetupStep.Complete);
            await LayoutAsync(shell);
            Assert.Same(previous, icon.Transitions);
            state.SetPresentationVisible(false);
            Assert.Null(icon.RenderTransform);
            Assert.Null(completed.Transitions);
            state.SetPresentationVisible(true);
            await LayoutAsync(shell);
            Assert.Null(icon.Transitions);
            shell.ShowSetupLogs();
            Assert.Null(icon.RenderTransform);
            Assert.Null(completed.Transitions);
        });
}
