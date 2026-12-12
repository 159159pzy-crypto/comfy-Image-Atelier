using Anima.Launcher.Pages;
using Avalonia;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Input;
using Avalonia.Media;
using Avalonia.Media.Imaging;
using Avalonia.VisualTree;
using static Anima.Launcher.DesktopTests.DesktopFixture;

namespace Anima.Launcher.DesktopTests;

public sealed partial class DesktopTests
{
    [Theory]
    [InlineData(1160, 820, 1.0, "light", PhysicalKey.Enter)]
    [InlineData(640, 480, 2.0, "dark", PhysicalKey.Escape)]
    public Task DialogStopWorkbenchRequiresExplicitConfirmation(int width, int height, double scale, string theme, PhysicalKey cancelKey) =>
        desktop.RunAsync(async shell =>
        {
            const string message = "停止本程序拥有的工作台？正在执行的任务会中断。";
            Task<bool> Ask() => Dialogs.ConfirmCancel(shell, "停止工作台", message, "停止", DialogKind.Destructive);
            var scrim = Find<Border>(shell, "DialogScrim");
            Assert.False(scrim.IsVisible);

            var result = Ask();
            var dialog = Assert.IsType<DialogWindow>(Assert.Single(shell.OwnedWindows));
            dialog.SetRenderScaling(scale);
            await CheckDialogFrame(dialog, "stop-workbench");
            Assert.InRange(dialog.DialogSurface.Bounds.Width, 419, 421);
            Assert.Equal("停止工作台", dialog.Heading.Text);
            Assert.Equal(message, Assert.Single(dialog.GetVisualDescendants().OfType<SelectableTextBlock>()).Text);
            Assert.True(dialog.Dismiss.IsDefault && dialog.Dismiss.IsCancel);
            Assert.False(dialog.Accept.IsDefault);
            Assert.Equal("取消", dialog.Dismiss.Content);
            Assert.Equal("停止", dialog.Accept.Content);
            dialog.KeyPressQwerty(cancelKey, RawInputModifiers.None);
            await WaitForUiAsync(shell, () => result.IsCompleted);
            Assert.False(await result);
            Assert.Empty(shell.OwnedWindows);
            Assert.False(scrim.IsVisible);

            result = Ask();
            dialog = Assert.IsType<DialogWindow>(Assert.Single(shell.OwnedWindows));
            Assert.True(scrim.IsVisible);
            await PointerClickAsync(dialog, dialog.Accept);
            await WaitForUiAsync(shell, () => result.IsCompleted);
            Assert.True(await result);
            Assert.Empty(shell.OwnedWindows);
            Assert.False(scrim.IsVisible);
        }, width, height, scale, theme);

    [Theory]
    [InlineData(1160, 820, 1.0, "light", true)]
    [InlineData(640, 480, 2.0, "dark", false)]
    public Task DialogChromeKeepsLongAuthorizationReadableAndCancellable(int width, int height, double scale, string theme, bool motion) =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = motion;
            var text = "启动命令\n" + string.Join("\n", Enumerable.Repeat(@"F:\Atelier\ComfyUI\python.exe main.py --cpu --disable-all-custom-nodes", 14));
            var result = Dialogs.ConfirmCancel(shell, "允许工坊启动这套 ComfyUI？", text, "仅授权启动", DialogKind.Authorization);
            var dialog = Assert.IsType<DialogWindow>(Assert.Single(shell.OwnedWindows));
            dialog.SetRenderScaling(scale);
            await LayoutAsync(dialog);
            Assert.Equal(motion, dialog.DialogSurface.Transitions is not null);
            Assert.Same(shell.Icon, dialog.Icon);
            Assert.True(dialog.Dismiss.IsDefault && dialog.Dismiss.IsCancel);
            Assert.False(dialog.Accept.IsDefault);
            var message = Assert.Single(dialog.GetVisualDescendants().OfType<SelectableTextBlock>());
            Assert.Equal(text, message.Text);
            await CheckDialogFrame(dialog, "authorization");
            var body = Assert.IsType<ScrollViewer>(dialog.BodyHost.Child);
            Assert.True(body.Extent.Height > body.Viewport.Height && body.Viewport.Height > 0);
            Assert.True(body.Extent.Width <= body.Viewport.Width + 1);
            dialog.KeyPressQwerty(PhysicalKey.Enter, RawInputModifiers.None);
            await WaitForUiAsync(shell, () => result.IsCompleted);
            Assert.False(await result);
        }, width, height, scale, theme);

    [Fact]
    public Task DialogDestructiveActionsDefaultToKeepAndErrorsRemainSelectable() =>
        desktop.RunAsync(async shell =>
        {
            var operation = Dialogs.Confirm(shell, "删除未完成文件", "将删除此任务独占的 364.8 MiB 临时数据：\nF:\\Atelier\\models\\model.safetensors.part", "删除文件", "保留", DialogKind.Destructive);
            var dialog = Assert.IsType<DialogWindow>(Assert.Single(shell.OwnedWindows));
            Assert.True(dialog.Dismiss.IsDefault);
            Assert.Equal("保留", dialog.Dismiss.Content);
            Assert.False(dialog.Accept.IsDefault);
            Assert.Contains("Destructive", dialog.Accept.Classes);
            Assert.DoesNotContain("StudioPrimaryButtonStyle", dialog.Accept.Classes);
            await CheckDialogFrame(dialog, "delete");
            dialog.KeyPressQwerty(PhysicalKey.Enter, RawInputModifiers.None);
            await WaitForUiAsync(shell, () => operation.IsCompleted);
            Assert.False(await operation);

            var error = Dialogs.Error(shell, "当前环境无法访问。请检查所选路径。");
            dialog = Assert.IsType<DialogWindow>(Assert.Single(shell.OwnedWindows));
            Assert.False(dialog.Accept.IsVisible);
            Assert.True(dialog.Dismiss.IsDefault);
            Assert.Single(dialog.GetVisualDescendants().OfType<SelectableTextBlock>());
            await CheckDialogFrame(dialog, "error");
            Click(dialog.Dismiss);
            await error;
        }, theme: "dark");

    [Fact]
    public Task DialogExplicitActionAndOverlappingWindowsPreserveModality() =>
        desktop.RunAsync(async shell =>
        {
            var outer = Dialogs.Confirm(shell, "查看改动", "查看需要补齐的改动？");
            var first = Assert.IsType<DialogWindow>(Assert.Single(shell.OwnedWindows));
            Assert.True(first.Accept.IsDefault);
            var inner = Dialogs.Create(shell, "删除文件", new TextBlock { Text = "示例" }, "删除", "保留",
                ContentDialogButton.Primary, DialogKind.Destructive).ShowAsync();
            var second = Assert.IsType<DialogWindow>(shell.OwnedWindows.Single(window => window != first));
            Assert.True(second.Accept.IsDefault);
            Assert.Contains("Destructive", second.Accept.Classes);
            Assert.DoesNotContain("StudioPrimaryButtonStyle", second.Accept.Classes);
            second.Close();
            Assert.Equal(ContentDialogResult.None, await inner);
            Assert.True(Find<Border>(shell, "DialogScrim").IsVisible);
            Assert.True(first.IsVisible);
            first.Close();
            Assert.False(await outer);
            Assert.False(Find<Border>(shell, "DialogScrim").IsVisible);
        });

    [Fact]
    public Task DialogSaveDefersCloseAndKeepsValidationVisibleUntilRetry() =>
        desktop.RunAsync(async shell =>
        {
            var field = new TextBox { PasswordChar = '●', Text = "example" };
            var editor = new StackPanel { Spacing = 10 };
            editor.Children.Add(EditorFields.Label("API Key", field));
            editor.Children.Add(new TextBox { AcceptsReturn = true, MinHeight = 440 });
            var request = Dialogs.Create(shell, "编辑共用服务", editor, "保存", kind: DialogKind.Editor);
            var submissions = 0;
            ConfirmationEventArgs? pending = null;
            request.PrimaryButtonClick += (_, args) => { submissions++; pending = args.GetDeferral(); };
            var result = request.ShowAsync();
            var dialog = Assert.IsType<DialogWindow>(Assert.Single(shell.OwnedWindows));
            var scrim = Find<Border>(shell, "DialogScrim");
            await LayoutAsync(dialog);
            Click(dialog.Accept);
            Assert.False(dialog.Actions.IsEnabled);
            Click(dialog.Accept);
            dialog.Close();
            Assert.True(dialog.IsVisible);
            Assert.True(scrim.IsVisible);
            Assert.Equal(1, submissions);
            pending!.Reject("请填写有效的服务名称。");
            pending.Complete();
            await WaitForUiAsync(dialog, () => dialog.Actions.IsEnabled && dialog.ValidationPanel.IsVisible);
            await CheckDialogFrame(dialog, "validation");
            InViewport(dialog.ValidationPanel, dialog);
            Assert.Equal("example", field.Text);
            Assert.Equal('●', field.PasswordChar);
            Click(dialog.Accept);
            Assert.False(dialog.ValidationPanel.IsVisible);
            Assert.Equal(2, submissions);
            pending.Complete();
            await WaitForUiAsync(shell, () => result.IsCompleted);
            Assert.Equal(ContentDialogResult.Primary, await result);
            Assert.False(scrim.IsVisible);
        }, width: 640, height: 480);

    [Fact]
    public Task DialogNetworkSettingsKeepInvalidDraftOpen() =>
        desktop.RunAsync(async shell =>
        {
            shell.OpenDownloads();
            await RenderPage<DownloadsPage>(shell, capture: false);
            Click(Page<DownloadsPage>(shell).GetVisualDescendants().OfType<Button>().Single(b => b.Content as string == "网络设置"));
            var dialog = Assert.IsType<DialogWindow>(Assert.Single(shell.OwnedWindows));
            await CheckDialogFrame(dialog, "network");
            var mode = dialog.GetVisualDescendants().OfType<ComboBox>().Single(c => AutomationProperties.GetName(c) == "网络连接");
            var proxy = dialog.GetVisualDescendants().OfType<TextBox>().Single(c => AutomationProperties.GetName(c) == "HTTP 代理地址");
            mode.SelectedIndex = 2;
            proxy.Text = "invalid-address";
            Click(dialog.Accept);
            await LayoutAsync(dialog);
            Assert.True(dialog.ValidationPanel.IsVisible);
            Assert.Equal("invalid-address", proxy.Text);
            Assert.NotEqual(proxy.Text, shell.State.Config.ProxyAddress);
            await CheckDialogFrame(dialog, "network-invalid");
            Click(dialog.Dismiss);
        }, width: 640, height: 480);

    private static async Task CheckDialogFrame(DialogWindow dialog, string name)
    {
        var shell = Assert.IsType<MainWindow>(dialog.Owner);
        Assert.True(dialog.IsDialog);
        Assert.Equal(WindowStartupLocation.CenterOwner, dialog.WindowStartupLocation);
        Assert.Equal(WindowDecorations.None, dialog.WindowDecorations);
        Assert.False(dialog.ExtendClientAreaToDecorationsHint);
        Assert.False(dialog.CanResize);
        Assert.False(dialog.CanMinimize);
        Assert.False(dialog.CanMaximize);
        Assert.Contains(WindowTransparencyLevel.Transparent, dialog.TransparencyLevelHint);
        Assert.Equal(byte.MinValue, Assert.IsAssignableFrom<ISolidColorBrush>(dialog.Background).Color.A);
        Assert.Equal(new CornerRadius(24), dialog.DialogSurface.CornerRadius);
        Assert.Equal(default(Thickness), dialog.DialogSurface.BorderThickness);
        await LayoutAsync(shell);
        var scrim = Find<Border>(shell, "DialogScrim");
        Assert.True(scrim.IsVisible);
        Assert.Equal(shell.Bounds.Size, scrim.Bounds.Size);
        await WaitForUiAsync(dialog, () =>
        {
            AvaloniaHeadlessPlatform.ForceRenderTimerTick();
            return dialog.DialogSurface.Opacity == 1 && dialog.DialogSurface.RenderTransform?.Value.IsIdentity != false;
        });
        await LayoutAsync(dialog);
        InViewport(dialog.Dismiss, dialog);
        if (dialog.Accept.IsVisible) InViewport(dialog.Accept, dialog);
        InViewport(dialog.BodyHost, dialog);
        if (LayoutSnapshot.OutputDirectory is not { } output) return;
        using var frame = dialog.CaptureRenderedFrame();
        Assert.NotNull(frame);
        var directory = Directory.CreateDirectory(Path.Combine(output, "dialogs"));
        frame.Save(Path.Combine(directory.FullName, $"{name}-{dialog.ActualThemeVariant}.png"), PngBitmapEncoderOptions.Default);
    }
}
