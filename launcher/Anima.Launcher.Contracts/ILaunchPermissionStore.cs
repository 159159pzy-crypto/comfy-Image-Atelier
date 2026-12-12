namespace Anima.Launcher.Contracts;

/// <summary>Explicit permission for one exact ComfyUI startup. It never grants environment maintenance.</summary>
public interface ILaunchPermissionStore
{
    Task<bool> IsGrantedAsync(string identity, CancellationToken ct);
    Task GrantAsync(string identity, CancellationToken ct);
    Task RevokeAsync(string identity, CancellationToken ct);
}
