namespace Aredoko.Core;

// A display/query category; persistent book/archive values and reader routing
// remain compatible with old catalogs and API clients.
public static class MediaKindFilter
{
    public static readonly string[] SelectableKinds = ["book", "image", "video", "audio", "compressed", "material"];

    public static string FromIndex(int index)=>index switch
        {1=>"book",2=>"image",3=>"video",4=>"audio",5=>"compressed",6=>"material",_=>""};

    public static string[] ParseKinds(string? kind)
    {
        if (string.IsNullOrWhiteSpace(kind)) return [];
        var selected = new HashSet<string>(kind.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries), StringComparer.Ordinal);
        return SelectableKinds.Where(selected.Contains).ToArray();
    }

    public static string NormalizeKinds(IEnumerable<string>? kinds)
    {
        if (kinds is null) return "";
        var selected = new HashSet<string>(kinds.Where(k => !string.IsNullOrWhiteSpace(k)), StringComparer.Ordinal);
        var ordered = SelectableKinds.Where(selected.Contains).ToArray();
        return ordered.Length == 0 || ordered.Length == SelectableKinds.Length ? "" : string.Join(",", ordered);
    }

    public static string ShortLabel(string kind) => kind switch
    {
        "book" => AppText.L("本", "Books"),
        "image" => AppText.L("画像", "Images"),
        "video" => AppText.L("動画", "Videos"),
        "audio" => AppText.L("音声", "Audio"),
        "compressed" => AppText.L("圧縮", "Archives"),
        "material" => AppText.L("素材", "Assets"),
        _ => kind
    };

    public static string IconLabel(string kind) => kind switch
    {
        "book" => AppText.L("📖 本", "📖 Books"),
        "image" => AppText.L("🖼 画像", "🖼 Images"),
        "video" => AppText.L("🎬 動画", "🎬 Videos"),
        "audio" => AppText.L("🎵 音声", "🎵 Audio"),
        "compressed" => AppText.L("🗜 圧縮", "🗜 Archives"),
        "material" => AppText.L("🧩 素材", "🧩 Assets"),
        _ => AppText.L("すべての種類", "All Types")
    };

    public static string FormatButtonLabel(string? kind)
    {
        var kinds = ParseKinds(kind);
        if (kinds.Length == 0) return AppText.L("すべての種類", "All Types");
        if (kinds.Length == 1) return IconLabel(kinds[0]);
        if (kinds.Length == 2) return string.Join(AppText.L("・", " · "), kinds.Select(ShortLabel));
        return AppText.L($"種類 ({kinds.Length}件)", $"Types ({kinds.Length})");
    }

    public static string FormatTooltip(string? kind)
    {
        var kinds = ParseKinds(kind);
        if (kinds.Length == 0) return AppText.L("表示するファイルの種類（複数選択可）", "Filter by file type (multi-select)");
        return AppText.L("選択中の種類: ", "Selected types: ") + string.Join(AppText.L("・", ", "), kinds.Select(ShortLabel));
    }

    public static bool ShowImageTileBadge(string? kind)
    {
        var kinds = ParseKinds(kind);
        return kinds.Length > 0 && (kinds.Length > 1 || kinds[0] != "book");
    }

    public static bool IsCompressed(MediaRow row)=>row.Kind=="archive"||row.Kind=="book"&&row.Location.EndsWith(".cbz",StringComparison.OrdinalIgnoreCase);
    public static string DisplayName(MediaRow row)=>IsCompressed(row)?AppText.L("圧縮ファイル", "Archive"):row.Kind switch
        {"book"=>AppText.L("本", "Book"),"image"=>AppText.L("画像", "Image"),"video"=>AppText.L("動画", "Video"),"audio"=>AppText.L("音声・音楽", "Audio / Music"),_=>AppText.L("素材", "Material")};
}
