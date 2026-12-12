using Microsoft.Win32;

namespace Anima.Launcher;

// The same resource keys are available in the opaque accessibility palette.
// Changing materials never replaces the control tree or its measurements.
internal static class GlassPalette
{
    internal static bool TransparencyAllowed()
    {
        if (!OperatingSystem.IsWindows()) return true;
        try
        {
            return Registry.GetValue(@"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
                "EnableTransparency", 1) is not 0;
        }
        catch (Exception e) when (e is UnauthorizedAccessException or System.Security.SecurityException or IOException)
        {
            return false;
        }
    }

    internal static ResourceDictionary Create(bool glass) => new()
    {
        ["GlassEnabled"] = glass,
        ["ChromeBlur"] = glass ? new BlurEffect { Radius = 12 } : null,
        ThemeDictionaries =
        {
            [ThemeVariant.Light] = Palette(false, glass),
            [ThemeVariant.Dark] = Palette(true, glass)
        }
    };

    private static ResourceDictionary Palette(bool dark, bool glass)
    {
        Color Tone(string light, string deep) => Color.Parse(dark ? deep : light);
        IBrush Solid(string light, string deep) => new SolidColorBrush(Tone(light, deep)).ToImmutable();
        IBrush Tint(IBrush fallback, string light, string deep) => glass ? Solid(light, deep) : fallback;
        static IBrush Wash(string color, bool reverse = false)
        {
            var c = Color.Parse(color);
            return new LinearGradientBrush
            {
                StartPoint = reverse ? RelativePoint.BottomRight : RelativePoint.TopLeft,
                EndPoint = reverse ? RelativePoint.TopLeft : RelativePoint.BottomRight,
                GradientStops = { new(c, 0), new(Color.FromArgb(0, c.R, c.G, c.B), 1) }
            }.ToImmutable();
        }
        BoxShadows Shadow(string light, string deep) =>
            glass ? BoxShadows.Parse(dark ? deep : light) : default;

        var surface = Solid("#F7F7FA", "#232327");
        var outline = Solid("#66666A", "#A6A6AA");
        var button = Solid("#E6E6E9", "#48484B");
        // Scrolling cards approximate WinUI acrylic with a single tinted fill.
        var panel = Tint(surface, "#B8FFFFFF", "#C13A3A40");
        var panelHover = Tint(Solid("#FFFFFF", "#39393F"), "#E8FFFFFF", "#CF404045");
        var edge = Tint(outline, "#E6FFFFFF", "#1CFFFFFF");
        var panelEdge = Tint(outline, "#113C3C43", "#0DFFFFFF");
        var muted = Tint(button, "#19787880", "#17EBEBF5");
        var hover = Tint(Solid("#D9D9DE", "#57575D"), "#28787880", "#25EBEBF5");
        var pressed = Tint(Solid("#CACAD1", "#5E5E65"), "#35787880", "#30EBEBF5");
        var field = glass ? muted : surface;
        var menu = Tint(surface, "#FAFCFCFE", "#FA26262C");
        // White labels need a deeper blue when Windows requests opaque, higher-contrast controls.
        var blue = glass ? Solid("#0071E3", "#0A84FF") : Solid("#0057B0", "#005FBD");
        var selected = Tint(Solid("#DCE9FC", "#233F5C"), "#190071E3", "#380A84FF");
        var selectedHover = Tint(Solid("#C8DEFC", "#244E76"), "#240071E3", "#4A0A84FF");
        return new()
        {
            ["FrostSky"] = Wash("#150071E3"),
            ["FrostMist"] = Wash("#0D785AFF", reverse: true),
            ["StudioChromeBrush"] = Tint(surface, "#C7FCFCFE", "#D126262C"),
            ["StudioSurfaceBrush"] = panel,
            ["StudioEdgeBrush"] = edge,
            ["StudioSecondaryBrush"] = glass ? Solid("#54545B", "#C2C2CA") : Solid("#35353A", "#EEEEF2"),
            ["StudioTertiaryBrush"] = glass ? Solid("#66666F", "#AAAAB3") : Solid("#494951", "#D8D8DE"),
            ["GlassPanelEdgeBrush"] = panelEdge,
            ["GlassPanelHoverBrush"] = panelHover,
            ["GlassRailBrush"] = muted,
            ["GlassLensBrush"] = Tint(Solid("#FFFFFF", "#66666F"), "#F5FFFFFF", "#1CFFFFFF"),
            ["GlassButtonBrush"] = muted,
            ["GlassHoverBrush"] = hover,
            ["GlassPressedBrush"] = pressed,
            ["GlassPrimaryBrush"] = blue,
            ["GlassPrimaryHoverBrush"] = glass ? Solid("#0877E9", "#188BFF") : Solid("#0066C9", "#0068CC"),
            ["GlassPrimaryPressedBrush"] = Solid("#0056B0", "#075CB8"),
            ["GlassSelectedBrush"] = selected,
            ["GlassSelectedHoverBrush"] = selectedHover,
            ["GlassFieldBrush"] = field,
            ["StudioDialogBrush"] = Tint(surface, "#FCFCFE", "#26262C"),
            ["GlassMenuBrush"] = menu,
            ["GlassMenuShadow"] = Shadow("0 5 16 -5 #3323364D", "0 6 18 -5 #66000000"),
            ["GlassProgressBrush"] = blue,
            ["GlassPanelShadow"] = Shadow("0 1 4 -2 #0F23364D", "0 1 4 -2 #1A000000"),
            ["GlassChromeShadow"] = Shadow("0 3 10 -5 #1626354A", "0 3 10 -5 #30000000"),
            ["GlassLensShadow"] = Shadow("0 1 3 #19344054", "0 1 3 #24000000"),
            ["GlassPrimaryShadow"] = Shadow("0 2 4 -1 #260047AB", "0 2 4 -1 #24000000"),
            ["GlassInsetShadow"] = Shadow("inset 0 1 2 #10363642", "inset 0 1 2 #20000000"),

            // Keep native Fluent keyboard and expansion behavior, including nested expanders.
            ["ExpanderHeaderBackground"] = panel,
            ["ExpanderHeaderBackgroundPointerOver"] = panelHover,
            ["ExpanderHeaderBackgroundPressed"] = pressed,
            ["ExpanderHeaderBorderBrush"] = panelEdge,
            ["ExpanderContentBackground"] = field,
            ["ExpanderContentBorderBrush"] = panelEdge,
            ["ComboBoxDropDownBackground"] = menu,
            ["MenuFlyoutPresenterBackground"] = menu,
            ["ToggleSwitchFillOn"] = blue,
            ["ToggleSwitchKnobFillOn"] = Brushes.White
        };
    }
}
