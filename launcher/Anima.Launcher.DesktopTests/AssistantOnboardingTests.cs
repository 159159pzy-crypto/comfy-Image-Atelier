using Anima.Launcher.Core;
using Anima.Launcher.Pages;
using Avalonia.Controls;

namespace Anima.Launcher.DesktopTests;

public sealed partial class DesktopTests
{
    [Fact]
    public Task AssistantOnboardingSavesLocallyWithoutAComfyServiceOrWritePermission() =>
        desktop.RunAsync(async shell =>
        {
            var state = shell.State;
            var wizard = Page<SetupPage>(shell);
            state.Config.DataDir = Path.Combine(Program.StateDir, "assistant-data");
            state.Config.ComfyRoot = Path.Combine(Program.StateDir, "external-comfy");
            state.Config.ExternalEnvironmentMode = "readOnly";
            state.Setup.Fresh = false;
            state.Setup.InstallFinished = true;
            state.MoveSetupTo(SetupStep.Assistant);
            await WaitForUiAsync(shell, () =>
                Find<ContentControl>(wizard, "AssistantHost").Content is SetupAssistantPanel { IsConnected: true });
            var name = ById<TextBox>(wizard, "SetupAssistantName");
            Assert.True(name.IsEffectivelyEnabled);
            name.Text = "Test provider";
            ById<TextBox>(wizard, "SetupAssistantUrl").Text = "https://example.invalid/v1";
            ById<TextBox>(wizard, "SetupAssistantModel").Text = "offline-model";
            Click(ById<Button>(wizard, "SetupPrimary"));
            await WaitForUiAsync(shell, () => state.Setup.Step == SetupStep.Complete && !state.Busy);

            Assert.Equal(AssistantSetupStatus.Configured, state.Setup.AssistantStatus);
            using var client = new PromptAssistantClient(state.Config);
            var saved = Assert.Single(await client.Services(TestContext.Current.CancellationToken));
            Assert.Equal("offline-model", Assert.Single(saved.Models).Name);
            Assert.False(Directory.Exists(state.Config.ComfyRoot));
            Assert.Empty(state.Services.RunningOwned());
        });
}
