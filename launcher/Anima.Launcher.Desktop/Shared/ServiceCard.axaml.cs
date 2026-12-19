using Avalonia.Animation;
using Avalonia.Controls.Shapes;

namespace Anima.Launcher;

public sealed partial class ServiceCard : UserControl
{
    public ServiceCard()
    {
        InitializeComponent();
        ActualThemeVariantChanged += (_, _) => UpdateBadge();
        AttachedToVisualTree += (_, _) => UpdateBadge();
        SizeChanged += (_, e) =>
        {
            var narrow = e.NewSize.Width < 650;
            Grid.SetRow(Actions, narrow ? 1 : 0);
            Grid.SetColumn(Actions, narrow ? 0 : 2);
            Grid.SetColumnSpan(Actions, narrow ? 3 : 1);
            Actions.Margin = narrow ? new Thickness(0, 10, 0, 0) : default;
        };
    }

    public event EventHandler<RoutedEventArgs>? StartClicked;
    public event EventHandler<RoutedEventArgs>? StopClicked;
    public event EventHandler<RoutedEventArgs>? OpenClicked;

    private string automationPrefix = "";
    public string AutomationPrefix
    {
        get => automationPrefix;
        set { automationPrefix = value; UpdateAutomation(); }
    }

    public string Title
    {
        get => NameText.Text ?? "";
        set { NameText.Text = value; UpdateAutomation(); }
    }

    private void UpdateAutomation()
    {
        if (automationPrefix.Length == 0 || Title.Length == 0) return;
        foreach (var (button, action) in new[] { (OpenButton, "Open"), (StartButton, "Start"), (StopButton, "Stop") })
        {
            AutomationProperties.SetAutomationId(button, automationPrefix + action);
            AutomationProperties.SetName(button, $"{button.Content} {Title}");
        }
    }
    public string GlyphText { get => Glyph.Text ?? ""; set => Glyph.Text = value; }

    private string statusTone = "Tertiary";
    private static readonly TimeSpan BadgeDuration = TimeSpan.FromMilliseconds(180);
    private static BrushTransition Tint(AvaloniaProperty property) =>
        new() { Property = property, Duration = BadgeDuration, Easing = MotionPreferences.EaseOut };

    private void UpdateBadge(bool animate = false, bool becameReady = false)
    {
        if (animate && IsLoaded && IsEffectivelyVisible && MotionPreferences.AllowTransitions)
        {
            // A label change can retain the same tone (e.g. ready → external).
            // Keep in-flight brush transitions alive when the probe result changes again.
            if (!StatusBadge.IsAnimating(OpacityProperty))
            {
                StatusBadge.Transitions = null;
                StatusBadge.Opacity = .76;
                StatusBadge.Transitions = [
                    Tint(Border.BackgroundProperty),
                    new DoubleTransition { Property = OpacityProperty, Duration = BadgeDuration, Easing = MotionPreferences.EaseOut }
                ];
            }
            StatusText.Transitions ??= [Tint(TextBlock.ForegroundProperty)];
            StatusDot.Transitions ??= [Tint(Shape.FillProperty)];
            if (becameReady)
            {
                // A single, small acknowledgement when a real probe crosses into ready.
                // The label and hit targets stay still; repeat probes never restart it.
                var scale = new ScaleTransform(1.55, 1.55);
                StatusDot.RenderTransform = scale;
                scale.Transitions = [
                    new DoubleTransition { Property = ScaleTransform.ScaleXProperty, Duration = BadgeDuration, Easing = MotionPreferences.EaseOut },
                    new DoubleTransition { Property = ScaleTransform.ScaleYProperty, Duration = BadgeDuration, Easing = MotionPreferences.EaseOut }
                ];
                scale.ScaleX = scale.ScaleY = 1;
            }
            else StatusDot.RenderTransform = null;
        }
        else
        {
            StatusBadge.Transitions = StatusText.Transitions = StatusDot.Transitions = null;
            StatusDot.RenderTransform = null;
        }
        StatusBadge.Opacity = 1;
        if (this.TryFindResource($"Studio{statusTone}Brush", ActualThemeVariant, out var ink))
            StatusDot.Fill = StatusText.Foreground = ink as IBrush;
        var key = statusTone == "Tertiary" ? "StudioMutedBrush" : $"Studio{statusTone}SoftBrush";
        if (this.TryFindResource(key, ActualThemeVariant, out var fill)) StatusBadge.Background = fill as IBrush;
    }

    public void Update(ServiceInfo info, bool busy, bool canStart = true, bool animate = true)
    {
        UrlText.Text = info.Url;
        var (label, color) = info.Status switch
        {
            "ready" => ("已就绪", "Success"),
            "local" => ("本机可用", "Tertiary"),
            "limited" => ("生成受限", "Warning"),
            "external" => ("已就绪 · 外部服务", "Success"),
            "starting" => ("正在启动…", "Warning"),
            "conflict" => ("端口被占用", "Danger"),
            "needs_restart" => ("参数已更改 · 需重启", "Warning"),
            "error" => ("尚未就绪", "Danger"),
            "stopped" => ("已停止", "Tertiary"),
            _ => ("未配置", "Tertiary"),
        };

        if (StatusText.Text != label)
        {
            var hasPrevious = !string.IsNullOrEmpty(StatusText.Text);
            var becameReady = statusTone != "Success" && color == "Success";
            StatusText.Text = label;
            statusTone = color;
            UpdateBadge(animate && hasPrevious, becameReady);
        }
        StartButton.IsEnabled = canStart && !busy && info.Configured && !info.Running && info.Status != "starting";
        var waitingForIdle = info.Managed && info.Access is { CanShutdown: false };
        StopButton.IsEnabled = !busy && info.Running && info.Ours && info.Managed && !waitingForIdle;
        OpenButton.IsEnabled = info.Running && (info.Ours || info.Managed);
        HintText.Text = !info.Configured ? "先在「安装环境」页选择 ComfyUI 目录并完成首次配置。"
            : info.Status switch
            {
                "stopped" when !canStart => "仅连接模式。请先在原整合包中启动 ComfyUI。",
                "conflict" => "该端口被其他程序占用，请在「设置」中调整服务端口。",
                "external" => "正在复用外部服务，启动器不会停止它。",
                "starting" => "正在等待服务响应，首次加载模型可能需要一些时间。",
                "error" when string.IsNullOrWhiteSpace(info.Detail) => "服务还未通过健康检查，可查看日志后重试。",
                _ => info.Detail,
            };
        if (waitingForIdle) HintText.Text += "工作台空闲后可停止。";
        HintText.IsVisible = !string.IsNullOrWhiteSpace(HintText.Text);
    }

    private void Start_Click(object? sender, RoutedEventArgs e) => StartClicked?.Invoke(this, e);
    private void Stop_Click(object? sender, RoutedEventArgs e) => StopClicked?.Invoke(this, e);
    private void Open_Click(object? sender, RoutedEventArgs e) => OpenClicked?.Invoke(this, e);
}
