using Anima.Launcher.Core;
using Anima.Launcher.Pages;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.VisualTree;
using static Anima.Launcher.DesktopTests.DesktopFixture;

namespace Anima.Launcher.DesktopTests;

public sealed partial class DesktopTests
{
    [Fact]
    public Task AssistantSettingsManageLocalAndVisionDefaultsWithComfyOffline() =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = false;
            shell.CancelSetup();
            var config = shell.State.Config;
            config.DataDir = Path.Combine(Program.StateDir, "assistant-settings-test");
            config.ComfyRoot = Path.Combine(Program.StateDir, "never-start-comfy");
            config.ExternalEnvironmentMode = "readOnly";
            var ct = TestContext.Current.CancellationToken;
            using var client = new PromptAssistantClient(config);
            var id = await client.SaveService(null, "openai_compatible", "Shared provider", "https://provider.invalid", null, false, true, ct);
            await client.SaveModel(id, "first", .1, .9, 100, false, ct);
            await client.SaveModel(id, "second", .2, .9, 200, false, ct);
            await client.SetDefaultModel(id, "second", ct);
            await client.SaveModel(id, "vision", .3, .9, 300, false, ct, AssistantMode.Reverse);
            await client.SaveTemplate(null, "文字", "Rewrite", "", ct);
            await client.SaveTemplate(null, "视觉", "Caption", "", ct, mode: AssistantMode.Reverse);

            shell.GoToPage(4);
            await LayoutAsync(shell);
            var page = Page<SettingsPage>(shell);
            ById<TextBox>(page, "SettingsSearch").Text = "视觉 AI";
            await LayoutAsync(shell);
            var panel = Assert.Single(page.GetVisualDescendants().OfType<PromptAssistantPanel>());
            Assert.True(panel.IsEffectivelyVisible);
            Assert.IsType<Expander>(panel.Content).IsExpanded = true;
            await LayoutAsync(shell);
            Button Action(string label) => panel.GetVisualDescendants().OfType<Button>().Single(b => AutomationProperties.GetName(b) == label);
            var services = ById<ComboBox>(panel, "AssistantServices");
            var models = ById<ComboBox>(panel, "AssistantModels");
            var templates = ById<ComboBox>(panel, "AssistantTemplates");
            await WaitForUiAsync(shell, () => panel.IsEnabled && models.SelectedItem is AssistantModel { Name: "second", IsDefault: true });
            Assert.Equal(id, Assert.IsType<AssistantService>(services.SelectedItem).Id);
            Assert.Equal("文字", Assert.IsType<AssistantTemplate>(templates.SelectedItem).Name);
            Assert.True(Action("设为默认").IsEffectivelyEnabled);
            models.SelectedIndex = 0;
            Click(Action("设为默认"));
            await WaitForUiAsync(shell, () => panel.IsEnabled && models.SelectedItem is AssistantModel { Name: "first", IsDefault: true });
            Assert.Equal("first", (await client.Services(ct)).Single().Models.Single(model => model.IsDefault).Name);

            ById<ComboBox>(panel, "AssistantMode").SelectedIndex = 1;
            await WaitForUiAsync(shell, () => panel.IsEnabled && models.SelectedItem is AssistantModel { Name: "vision", IsDefault: true });
            Assert.Equal("视觉", Assert.IsType<AssistantTemplate>(templates.SelectedItem).Name);
            Click(Action("复制模板"));
            await WaitForUiAsync(shell, () => panel.IsEnabled && templates.SelectedItem is AssistantTemplate { Name: "视觉 副本" });
            Assert.Equal(2, (await client.Templates(ct, AssistantMode.Reverse)).Count);
            Assert.Single(await client.Templates(ct));

            Click(Action("新增服务"));
            var dialog = Assert.IsType<DialogWindow>(Assert.Single(shell.OwnedWindows));
            await LayoutAsync(dialog);
            ById<TextBox>(dialog, "AssistantServiceName").Text = "本地模型";
            ById<ComboBox>(dialog, "AssistantServiceType").SelectedItem = "ollama";
            Assert.Equal("http://localhost:11434", ById<TextBox>(dialog, "AssistantServiceUrl").Text);
            Click(dialog.Accept);
            await WaitForUiAsync(shell, () => !shell.OwnedWindows.Any() && panel.IsEnabled);
            Assert.Equal("ollama", Assert.IsType<AssistantService>(services.SelectedItem).Type);
            Assert.Equal("http://localhost:11434", (await client.Services(ct)).Single(service => service.Type == "ollama").BaseUrl);
            Assert.False(Directory.Exists(config.ComfyRoot));
        });
}
