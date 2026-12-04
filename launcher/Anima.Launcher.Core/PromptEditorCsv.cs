using System.Globalization;
using System.Text;
using Microsoft.VisualBasic.FileIO;

namespace Anima.Launcher.Core;

internal sealed record CustomPromptTag(string Tag, string? Zh, string[]? Aliases, int? Category, long? Count);

internal static class PromptEditorCsv
{
    internal static List<CustomPromptTag> Read(string path, string kind)
    {
        if (kind is not ("tags" or "translations")) throw new ArgumentException("请选择标签或翻译字典。", nameof(kind));
        using var file = File.OpenRead(path);
        using var text = new StreamReader(file, new UTF8Encoding(false, true), detectEncodingFromByteOrderMarks: true);
        using var csv = new TextFieldParser(text) { TextFieldType = FieldType.Delimited, HasFieldsEnclosedInQuotes = true };
        csv.SetDelimiters(",");
        var records = new Dictionary<string, CustomPromptTag>(StringComparer.OrdinalIgnoreCase);
        string[]? columns = null;
        var compactTags = false;
        long line = 1;
        try
        {
            while (!csv.EndOfData)
            {
                line = csv.LineNumber;
                var fields = csv.ReadFields() ?? [];
                if (columns is null)
                {
                    var names = fields.Select(Header).ToArray();
                    if (names.Contains("tag") && (names.Length == 1 || names.Count(n => n is not null) > 1))
                    {
                        if (names.Any(n => n is null) || names.Distinct().Count() != names.Length)
                            throw Error(line, "列名重复或无法识别。");
                        columns = names.Select(n => n!).ToArray();
                        if (kind == "translations" && !columns.Contains("zh")) throw Error(line, "翻译字典需包含 zh 列。");
                        continue;
                    }
                    compactTags = kind == "tags";
                    columns = compactTags ? ["tag", "category", "count", "aliases"] : ["tag", "zh"];
                }
                if (compactTags && fields.Length is < 1 or > 4)
                    throw Error(line, "无表头的标签字典使用 tag[,category[,count[,aliases]]]。");
                if (!compactTags && fields.Length != columns.Length) throw Error(line, $"需要 {columns.Length} 列，实际有 {fields.Length} 列。");
                string? Value(string key)
                {
                    var index = Array.IndexOf(columns, key);
                    var value = index < 0 || index >= fields.Length ? "" : fields[index].Trim();
                    return value.Length == 0 ? null : value;
                }
                var tag = Value("tag");
                if (tag is null || tag.Any(c => char.IsControl(c) || c == ',')) throw Error(line, "标签为空或包含分隔符。");
                var zh = Value("zh");
                if (kind == "translations" && zh is null) throw Error(line, "中文释义为空。");
                var aliasText = Value("aliases");
                var aliases = aliasText?.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
                    .Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
                var count = Number(Value("count"), line, "热度");
                var category = Number(Value("category"), line, "分类");
                if (category > int.MaxValue) throw Error(line, "分类超出可用范围。");
                records[tag] = kind == "translations"
                    ? new(tag, zh, null, null, null)
                    : new(tag, zh, aliases, (int?)category, count);
            }
        }
        catch (MalformedLineException ex) { throw Error(ex.LineNumber, "引号或 CSV 格式无效。"); }
        catch (DecoderFallbackException) { throw Error(line, "文字编码无效，请保存为 UTF-8。"); }
        if (records.Count == 0) throw new InvalidDataException("CSV 未包含有效词条。");
        return records.Values.ToList();
    }

    private static long? Number(string? value, long line, string label)
    {
        if (value is null) return null;
        if (!long.TryParse(value, NumberStyles.None, CultureInfo.InvariantCulture, out var result))
            throw Error(line, label + "需为非负整数。");
        return result;
    }

    private static string? Header(string value) => value.Trim().ToLowerInvariant() switch
    {
        "tag" or "name" or "标签" => "tag",
        "zh" or "cn_name" or "translation" or "中文" or "翻译" => "zh",
        "aliases" or "alias" or "别名" => "aliases",
        "category" or "type" or "分类" => "category",
        "count" or "post_count" or "热度" => "count",
        _ => null
    };

    private static InvalidDataException Error(long line, string detail) => new($"CSV 第 {line} 行：{detail}");
}
