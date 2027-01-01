using Anima.Launcher.Pages;
using Avalonia.Controls;
using static Anima.Launcher.DesktopTests.DesktopFixture;

namespace Anima.Launcher.DesktopTests;

public sealed partial class DesktopTests
{
    [Theory]
    [InlineData(1160, 820, 1, "light")]
    [InlineData(760, 660, 1.5, "dark")]
    public Task CredentialEditBelongsToOneHostAndDeleteRequiresConfirmation(int width, int height, double scale, string theme) =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = false;
            shell.CancelSetup();
            shell.GoToPage(4);
            await LayoutAsync(shell);
            var page = Page<SettingsPage>(shell);
            var writes = new List<(string Host, string Value)>();
            page.WriteCredential = (host, value) => writes.Add((host, value));
            ById<TextBox>(page, "SettingsSearch").Text = "animadex.net";
            await LayoutAsync(shell);
            var host = Find<ComboBox>(page, "CredHostBox");
            var token = Find<TextBox>(page, "CredTokenBox");
            var card = Find<Card>(page, "CredTokenCard");
            var save = Find<Button>(page, "CredSave");
            var delete = Find<Button>(page, "CredDelete");
            var section = Find<Expander>(page, "CredentialsSection");
            section.IsExpanded = true;
            await LayoutAsync(shell);
            Assert.Empty(card.Description);
            Assert.False(save.IsEnabled);
            token.Text = "previous-site";
            host.SelectedIndex = 2;
            await RenderPage<SettingsPage>(shell);
            Assert.Contains("下次启动工作台", card.Description);
            InViewport(save, shell);
            InViewport(delete, shell);
            Assert.Empty(token.Text!);
            Assert.False(save.IsEnabled);
            Assert.Equal('●', token.PasswordChar);
            Click(save);
            Assert.Empty(writes);
            token.Text = "  test-value  ";
            await LayoutAsync(shell);
            Assert.True(save.IsEnabled);
            Click(save);
            Assert.Equal(("animadex.net", "test-value"), Assert.Single(writes));
            Assert.Empty(token.Text!);
            Assert.Contains("已保存", shell.State.SetupStatusText);
            Assert.Contains("下次启动工作台", shell.State.SetupStatusText);
            Click(delete);
            var confirmation = Assert.IsType<DialogWindow>(Assert.Single(shell.OwnedWindows));
            Assert.True(confirmation.Dismiss.IsDefault);
            Click(confirmation.Dismiss);
            await WaitForUiAsync(shell, () => !shell.OwnedWindows.Any());
            Assert.Single(writes);
            Click(delete);
            confirmation = Assert.IsType<DialogWindow>(Assert.Single(shell.OwnedWindows));
            Click(confirmation.Accept);
            await WaitForUiAsync(shell, () => writes.Count == 2);
            Assert.Equal(("animadex.net", ""), writes.Last());
            Assert.Contains("已删除", shell.State.SetupStatusText);
            host.SelectedIndex = 1;
            Assert.Empty(card.Description);
        }, width, height, scale, theme);
}
