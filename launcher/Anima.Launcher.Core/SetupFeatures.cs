namespace Anima.Launcher.Core;

/// <summary>One selection drives new-plan nodes, artifacts, review and runtime checks.</summary>
public static class SetupFeatures
{
    public const int PolicyVersion = 1;
    public const string Prefix = "capability:";
    public const string MossSesqui = "moss-sesqui";
    // Old setup receipts can still list this plugin. It now belongs to the user.
    internal static bool IsRetiredNode(string id) => id.Equals("prompt-assistant", StringComparison.OrdinalIgnoreCase)
        || id.Equals("ComfyUI-Prompt-Assistant", StringComparison.OrdinalIgnoreCase);
    public static readonly string[] MossClasses = ["EmptyFlux2LatentImage", "SkipLayerGuidanceDiTSimple"];
    public static bool IsCapability(string id) => id.StartsWith(Prefix, StringComparison.Ordinal);
    public static bool IsRuntimeOption(string feature) => feature is "sesqui" or "nvidia" or "dlss" or "spectrum";
    public static string[] Resolve(bool fresh, IEnumerable<string>? selected, string profile = "anima")
    {
        var result = new HashSet<string>(StringComparer.Ordinal);
        var explicitSesqui = false;
        if (fresh && profile == "anima") result.Add("sesqui"); // Anima defaults to dual sampling; Krea defaults to normal.
        if (profile == "krea2") result.Add("krea2");
        if (profile == "moss_image") result.Add("moss_image");
        foreach (var id in selected ?? [])
        {
            if (IsCapability(id))
            {
                var feature = id[Prefix.Length..];
                if (IsRetiredNode(feature)) continue;
                if (!IsRuntimeOption(feature))
                    throw new InvalidDataException("未知功能选项：" + id);
                result.Add(feature);
                if (feature == "sesqui") explicitSesqui = true;
            }
            else if (id.StartsWith("seedvr2-", StringComparison.Ordinal)) result.Add("seedvr2");
            else if (id is "pixel-remacri" or "pixel-animesharp") result.Add("pixel_hires");
            else if (RuntimeCapabilities.IsFaceModel(id)) result.Add("face-refine");
            else if (RuntimeCapabilities.IsTaggerModel(id)) result.Add("tagger");
            else if (id is "krea2-turbo" or "qwen3vl-krea2") result.Add("krea2");
            else if (id is "moss-base" or "moss-sft") result.Add("moss_image");
        }
        // A fresh Anima installation includes Wan 2.1 Sesqui by default.
        // Adding a plain MOSS model to it must not select a second adapter.
        if (explicitSesqui && result.Contains("moss_image")) result.Add(MossSesqui);
        return result.Order(StringComparer.Ordinal).ToArray();
    }

    public static string? NodeFeature(string id) => id switch
    {
        "SesquiLSR" => "sesqui",
        "forbidden-vision" or "RES4LYF" => "face-refine",
        "nvidia-rtx-vsr-pro" => "nvidia",
        "DLSS5-Comfyui" => "dlss",
        "ComfyUI-WD-Timm-Tagger" => "tagger",
        "krea-seed-variance-enhancer" => "krea2",
        "comfyui-spectrum-moss" => "spectrum",
        "comfyui-impact-pack" or "comfyui-impact-subpack" or "comfyui-easy-use" => "legacy-detailers",
        _ => null,
    };

    public static RuntimeManifest SelectRuntime(RuntimeManifest runtime, IEnumerable<string> features)
    {
        var selected = features.ToHashSet(StringComparer.Ordinal);
        var classes = runtime.Comfy.RequiredClasses.Except(MossClasses, StringComparer.Ordinal)
            .Where(name => !name.StartsWith("SeedVR2", StringComparison.Ordinal) || selected.Contains("seedvr2"));
        if (selected.Contains("moss_image")) classes = classes.Concat(MossClasses);
        return runtime with
        {
            MossSesqui = selected.Contains(MossSesqui),
            Nodes = runtime.Nodes.Where(node => !IsRetiredNode(node.Id)
                && (NodeFeature(node.Id) is not { } feature || selected.Contains(feature))).ToArray(),
            Comfy = runtime.Comfy with { RequiredClasses = classes.ToArray() }
        };
    }
}
