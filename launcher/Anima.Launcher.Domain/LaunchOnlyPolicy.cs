using System.Collections.Immutable;
using System.Security.Cryptography;
using System.Text.Json;

namespace Anima.Launcher.Domain;

/// <summary>Read-only maintenance and permission to run a specific program are independent decisions.</summary>
public sealed record LaunchRequest(string Identity, string Root, string Python, ImmutableArray<string> Arguments,
    string RuntimeDirectory, ImmutableArray<string> SkippedNodes, string Preview)
{
    public IsolatedNodeCopy? LoraCopy { get; init; }
}

public sealed record IsolatedNodeCopy(string Source, string Digest)
{
    public string Alias => "atelier_lm_" + Digest[..16];
}

public static class LaunchOnlyPolicy
{
    // Only arguments with known, local computation semantics may pass through. In particular argparse
    // accepts abbreviated options, so blacklisting just --enable-manager or --listen is insufficient.
    private static readonly HashSet<string> ComputeFlags = new(StringComparer.Ordinal)
    {
        "--lowvram", "--novram", "--highvram", "--normalvram", "--gpu-only", "--cpu",
        "--force-fp32", "--force-fp16", "--disable-smart-memory", "--disable-xformers",
        "--use-pytorch-cross-attention", "--use-split-cross-attention", "--use-quad-cross-attention",
        "--use-sage-attention", "--use-flash-attention", "--use-ck-attention",
        "--disable-cuda-malloc", "--disable-pinned-memory", "--disable-async-offload", "--disable-dynamic-vram",
        "--disable-mmap", "--disable-api-nodes", "--offline", "--disable-metadata"
    };

    public static void ValidateOptions(IReadOnlyList<string> options)
    {
        for (var i = 0; i < options.Count; i++)
        {
            var token = options[i];
            if (ComputeFlags.Contains(token)) continue;
            var parts = token.Split('=', 2);
            if (parts[0] == "--reserve-vram")
            {
                var number = parts.Length == 2 ? parts[1] : i + 1 < options.Count ? options[++i] : "";
                if (double.TryParse(number, System.Globalization.NumberStyles.Float, System.Globalization.CultureInfo.InvariantCulture,
                    out var gb) && double.IsFinite(gb) && gb >= 0) continue;
            }
            throw new InvalidDataException($"仅启动模式不允许参数 {parts[0]}。请移除该参数，或先用原启动器启动，再只读连接。");
        }
    }

    public static string Identity(string root, string python, IEnumerable<string> command, IEnumerable<string> fingerprints)
    {
        var data = JsonSerializer.SerializeToUtf8Bytes(new { scope = "comfy-launch-only-v1", root, python, command, fingerprints });
        return Convert.ToHexStringLower(SHA256.HashData(data));
    }
}
