// Reflection-free JSON protocol shared by the production client and tests.
// Uses the System.Text.Json DOM and Utf8JsonWriter: no runtime reflection or
// JsonSerializerContext needed, including for packaged trimmed Release builds.
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.Json;

namespace Aredoko.Core;

public sealed class MediaRow
{
    public int Id { get; set; }
    public string Title { get; set; } = "";
    public string Kind { get; set; } = "";
    public string[] Tags { get; set; } = [];
    public string Shelf { get; set; } = "";
    public long[] ShelfIds { get; set; } = [];
    public bool Favorite { get; set; }
    public bool Reviewed { get; set; }
    public int RootId { get; set; }
    public long Modified { get; set; }
    public long Size { get; set; }
    public string PreviewKey => $"{RootId}:{Id}:{Modified}:{Size}";
    public string Location { get; set; } = "";
    // An image folder registered as one book: the server marks it with a
    // trailing "/" ("./" for the registered folder itself); file paths never end so.
    public bool IsFolderBook => Location.EndsWith('/');
    public string LocationLabel => Location == "./"
        ? AppText.L("登録フォルダ直下の画像（一冊）", "Images directly in folder (as book)")
        : IsFolderBook
            ? Location + AppText.L("（画像フォルダを一冊として表示）", " (image folder shown as book)")
            : Location;
    // Keep relative folders and logical-book context; do not repeat a bare
    // filename immediately below the identical detail title.
    public string DetailLocationLabel => string.Equals(LocationLabel,Title,StringComparison.Ordinal) ? "" : LocationLabel;
    public string Availability { get; set; } = "";
    // "related" when the row matched only through the user's related-term dictionary;
    // "partial" when nothing had every word and this row lacks one of them.
    public string Match { get; set; } = "";
    public string SimilarityGroup { get; set; } = "";
    public double? SemanticScore { get; set; }
    public string ScoreKind { get; set; } = "";
    public int? SimilarityOriginId { get; set; }
    public int? VideoMatchMs { get; set; }
    public int? VideoMatchEndMs { get; set; }
    public string? VideoMatchSource { get; set; }
    public string? VideoMatchContract { get; set; }
    public int? OriginMatchMs { get; set; }
    public int? OriginMatchEndMs { get; set; }
    public int? AudioMatchMs { get; set; }
    public int? AudioMatchEndMs { get; set; }
    public string? AudioMatchContract { get; set; }
    public string? AudioMatchSnippet { get; set; }
    public string? AudioMatchSource { get; set; }
    public int LiteralHits { get; set; }
    public int LiteralWords { get; set; }
    public string[] MatchedModalities { get; set; } = [];
    public string ModalitySummary => MatchedModalities.Length == 0 ? "" : string.Join(AppText.L("・", " / "), MatchedModalities.Select(m => m switch
    {
        "name_tag" => AppText.L("名前・タグ", "Name/Tag"),
        "related_term" => AppText.L("関連語", "Related term"),
        "text_meaning" => AppText.L("言葉の意味", "Text meaning"),
        "visual" => AppText.L("見た目", "Visual"),
        "page" => AppText.L("内部ページ", "Inner page"),
        "video" => AppText.L("動画", "Video"),
        "audio" => AppText.L("音声", "Audio"),
        _ => ""
    }).Where(s => s.Length > 0));
    private static string FormatVideoTimestamp(int ms)
    {
        var sec = Math.Max(0, ms / 1000);
        var hours = sec / 3600;
        var minutes = (sec % 3600) / 60;
        var seconds = sec % 60;
        return hours > 0
            ? $"{hours}:{minutes:D2}:{seconds:D2}"
            : $"{minutes}:{seconds:D2}";
    }
    private static string FormatIntervalTimestamp(int ms) => FormatVideoTimestamp(ms) +
        (ms%1000 == 0 ? "" : ("."+(ms%1000).ToString("D3")).TrimEnd('0'));
    private static string FormatInterval(int start, int end) => $"{FormatIntervalTimestamp(start)}–{FormatIntervalTimestamp(end)}";
    public string AIEvidence => AIPage is not null || Proposal?.SemanticScore is not null ? "" : SemanticScore is double score
        ? (VideoMatchSource=="direct-video" && VideoMatchMs is int directStart && VideoMatchEndMs is int directEnd
             ? (SimilarityOriginId is int && OriginMatchMs is int directOrigin && OriginMatchEndMs is int directOriginEnd
                ? AppText.L($"動画の内容一致（起点 {FormatInterval(directOrigin,directOriginEnd)} → 候補 {FormatInterval(directStart,directEnd)}）", $"Video content match (source {FormatInterval(directOrigin,directOriginEnd)} → match {FormatInterval(directStart,directEnd)})")
                : AppText.L($"動画の内容一致（{FormatInterval(directStart,directEnd)}）", $"Video content match ({FormatInterval(directStart,directEnd)})"))
           : AudioMatchSource=="video-audio" && AudioMatchMs is int audioStart && AudioMatchEndMs is int audioEnd
             ? (SimilarityOriginId is int && OriginMatchMs is int audioOrigin && OriginMatchEndMs is int audioOriginEnd
                ? AppText.L($"動画内の音声一致（起点 {FormatInterval(audioOrigin,audioOriginEnd)} → 候補 {FormatInterval(audioStart,audioEnd)}）", $"Video audio match (source {FormatInterval(audioOrigin,audioOriginEnd)} → match {FormatInterval(audioStart,audioEnd)})")
                : AppText.L($"動画内の音声一致（{FormatInterval(audioStart,audioEnd)}）", $"Video audio match ({FormatInterval(audioStart,audioEnd)})"))
           : SimilarityOriginId is int ? (VideoMatchMs is int matchMs ? (OriginMatchMs is int v2vOms ? AppText.L($"動画一致（起点 {FormatVideoTimestamp(v2vOms)} → 候補 {FormatVideoTimestamp(matchMs)}）", $"Video match (source {FormatVideoTimestamp(v2vOms)} → match {FormatVideoTimestamp(matchMs)})") : AppText.L($"動画フレーム一致（{FormatVideoTimestamp(matchMs)}）", $"Video frame match ({FormatVideoTimestamp(matchMs)})"))
                                       : AudioMatchMs is int aMatchMs ? (OriginMatchMs is int a2aOms ? AppText.L($"音声・音楽一致（起点 {FormatVideoTimestamp(a2aOms)} → 候補 {FormatVideoTimestamp(aMatchMs)}）", $"Audio/music match (source {FormatVideoTimestamp(a2aOms)} → match {FormatVideoTimestamp(aMatchMs)})") : AppText.L($"音声一致（{FormatVideoTimestamp(aMatchMs)}）", $"Audio match ({FormatVideoTimestamp(aMatchMs)})"))
                                       : OriginMatchMs is int oms ? (Kind == "audio" ? AppText.L($"起点の音声（{FormatVideoTimestamp(oms)}）に似た候補", $"Similar to source audio ({FormatVideoTimestamp(oms)})") : AppText.L($"起点の動画（{FormatVideoTimestamp(oms)}）に似た候補", $"Similar to source video ({FormatVideoTimestamp(oms)})"))
                                       : Kind == "audio" ? AppText.L("起点の音声・曲に似た候補", "Similar to source audio")
                                       : AppText.L("起点の画像・表紙に似た候補", "Similar to source image / cover"))
           : VideoMatchMs is int vms ? AppText.L($"動画フレーム一致（{FormatVideoTimestamp(vms)}）", $"Video frame match ({FormatVideoTimestamp(vms)})") + (LiteralWords>0 ? AppText.L($" · 文字一致{LiteralHits}/{LiteralWords}語", $" · Text match {LiteralHits}/{LiteralWords}") : "")
           : AudioMatchMs is int ams ? (AudioMatchSource=="direct-audio"?AppText.L($"音声の内容一致（{FormatVideoTimestamp(ams)}）", $"Audio content match ({FormatVideoTimestamp(ams)})"):AudioMatchSnippet?.StartsWith("音響特徴") == true ? AppText.L($"音響特徴一致（{FormatVideoTimestamp(ams)} · 「{AudioMatchSnippet}」）", $"Acoustic match ({FormatVideoTimestamp(ams)} · \"{AppText.TranslateBackend(AudioMatchSnippet)}\")") : AppText.L($"音声発話一致（{FormatVideoTimestamp(ams)}{(string.IsNullOrEmpty(AudioMatchSnippet) ? "" : $" · 「{AudioMatchSnippet}」")}）", $"Spoken audio match ({FormatVideoTimestamp(ams)}{(string.IsNullOrEmpty(AudioMatchSnippet) ? "" : $" · \"{AudioMatchSnippet}\"")})")) + (LiteralWords>0 ? AppText.L($" · 文字一致{LiteralHits}/{LiteralWords}語", $" · Text match {LiteralHits}/{LiteralWords}") : "")
           : LiteralWords>0 ? (LiteralHits==LiteralWords ? (MatchedModalities.Contains("related_term") ? AppText.L("名前・タグ・関連語で全語一致", "All words matched (name/tags/related)") : AppText.L("名前・タグで全語一致", "All words matched in name/tags")) : (MatchedModalities.Contains("related_term") ? AppText.L($"文字・関連語一致{LiteralHits}/{LiteralWords}語 · AI候補", $"Text/related match {LiteralHits}/{LiteralWords} · AI candidate") : AppText.L($"文字一致{LiteralHits}/{LiteralWords}語 · AI候補", $"Text match {LiteralHits}/{LiteralWords} · AI candidate"))) : AppText.L("AI類似候補", "AI similarity match"))
          + (ScoreKind=="cosine" ? AppText.L($"\n類似度 {score:F3}", $"\nSimilarity {score:F3}") : ScoreKind=="reciprocal-rank" ? AppText.L($"\n一致率 {score:F4}", $"\nMatch score {score:F4}") : "")
        : "";
    public string MatchLabel => Match switch { "related" => AppText.L("関連語の候補 · ", "Related term · "), "partial" => AppText.L("一部の語のみ一致 · ", "Partial match · "), _ => "" };
    public string KindAndTags => MatchLabel + $"{Kind} · {string.Join(AppText.L("、", ", "), Tags)}";
    // Per-word reason for a literal search row; null for list/AI/old servers.
    public SearchEvidence? Evidence { get; set; }
    // Latest-batch pending tag proposal match when searching in ModeTagCandidates.
    public ProposalMatch? Proposal { get; set; }
    // Explicit page-text search match when searching page texts.
    public PageTextMatch? PageText { get; set; }
    public AIPageMatch? AIPage { get; set; }
}

public sealed record ProposalMatch(
    long BatchId,
    string SourceRevision,
    string SourceState,
    string[] Tags,
    string Model,
    string ModelRevision,
    string Adapter,
    string AdapterVersion,
    string Preprocessing,
    string EvidenceKind,
    int EvidencePage,
    double? SemanticScore = null,
    string? EmbeddingModel = null)
{
    public string SourceStateLabel => SourceState switch
    {
        "current" => AppText.L("元ファイル一致", "Source matches"),
        "stale" => AppText.L("元ファイル変更あり（要再生成）", "Source changed (rebuild required)"),
        "unverified" => AppText.L("元ファイル確認待ち", "Verification pending"),
        _ => AppText.L("元ファイル利用不可", "Source unavailable")
    };
    public string EvidenceLabel => EvidenceKind == "cover" ? AppText.L("本の先頭ページのみ", "Cover / first page only") : AppText.L("画像", "Image");
    public string Summary
    {
        get
        {
            var shown = string.Join(AppText.L("、", ", "), Tags.Take(5));
            var extra = Tags.Length > 5 ? AppText.L($" ほか{Tags.Length - 5}件", $" +{Tags.Length - 5} more") : "";
            var meaning=SemanticScore is double score?AppText.L($"タグ候補の意味一致 · 類似度 {score:F3}\n", $"Tag candidate semantic match · Similarity {score:F3}\n"):"";
            return meaning+AppText.L(
                $"未承認タグ候補: {shown}{extra}\nモデル: {Model} ({Adapter} {AdapterVersion}) · 根拠: {EvidenceLabel} · {SourceStateLabel}",
                $"Pending tag candidates: {shown}{extra}\nModel: {Model} ({Adapter} {AdapterVersion}) · Evidence: {EvidenceLabel} · {SourceStateLabel}");
        }
    }
}

public sealed record SearchEvidence(string[] Direct, string[] Related, string[] Missing)
{
    // Same cap as the server's query word limit; words are display-only.
    public const int MaxWords = 16;
    public const int MaxWordLength = 64;
    public bool AllDirect => Direct.Length > 0 && Related.Length == 0 && Missing.Length == 0;
}

public sealed record SearchExpansion(string Term, string[] Added, bool Truncated);

public sealed class SearchResponse
{
    public string SimilarityStatus { get; set; } = "";
    public string SearchStatus { get; set; } = "";
    public string OriginKind { get; set; } = "";
    public int Total { get; set; }
    public int? PendingIndexRemaining { get; set; }
    public string ScoreKind { get; set; } = "";
    public double? GroupBoundary { get; set; }
    public int LeadingTotal { get; set; }
    public int OtherTotal { get; set; }
    public int? CoverageLimit { get; set; }
    public bool SearchComplete { get; set; }
    public int? SearchCandidateTotal { get; set; }
    public int? IndexedTotal { get; set; }
    public int HybridLiteralTotal { get; set; }
    public List<MediaRow> Items { get; set; } = [];
    public List<SearchExpansion> Expansions { get; set; } = [];
    // Set when no item had every word and the server fell back to items with all but one.
    public int? PartialWords { get; set; }
}

public sealed class SessionResponse
{
    public string Token { get; set; } = "";
}

public static class Protocol
{
    public static SessionResponse ParseSession(string text)
    {
        using var doc = JsonDocument.Parse(text);
        return new SessionResponse {
            Token = doc.RootElement.GetProperty("token").GetString() ?? ""
        };
    }

    public static SearchResponse ParseSearch(string text)
    {
        using var doc = JsonDocument.Parse(text);
        return ParseSearch(doc.RootElement);
    }

    public static SearchResponse ParseSearch(JsonElement root)
    {
        var result = new SearchResponse { Total = root.GetProperty("total").GetInt32(), CoverageLimit = root.TryGetProperty("coverage_limit",out var coverage) && coverage.ValueKind == JsonValueKind.Number ? coverage.GetInt32() : null };
        if(root.TryGetProperty("search_complete",out var complete))
        {
            if(complete.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
                throw new InvalidDataException(AppText.L("検索範囲の応答が無効です。", "Invalid search completeness response."));
            result.SearchComplete=complete.GetBoolean();
            if(result.SearchComplete)
            {
                var candidates=root.GetProperty("search_candidate_total").GetInt32();
                var indexed=root.GetProperty("indexed_total").GetInt32();
                var hybridLiteral=0;
                if(root.TryGetProperty("hybrid_literal_total",out var hlt))
                {
                    if(hlt.ValueKind!=JsonValueKind.Number||!hlt.TryGetInt32(out hybridLiteral)||hybridLiteral<0)
                        throw new InvalidDataException(AppText.L("検索対象の件数が無効です。", "Invalid search candidate count."));
                }
                if(candidates<0||indexed<0||indexed>candidates||hybridLiteral>candidates-indexed||result.Total<0||result.Total>indexed+hybridLiteral)
                    throw new InvalidDataException(AppText.L("検索対象の件数が無効です。", "Invalid search candidate count."));
                result.SearchCandidateTotal=candidates;result.IndexedTotal=indexed;result.HybridLiteralTotal=hybridLiteral;
                result.CoverageLimit=null; // Legacy coverage_limit describes index jobs, not search truncation.
            }
        }
        result.ScoreKind=root.TryGetProperty("score_kind",out var kind) && kind.ValueKind==JsonValueKind.String ? kind.GetString()??"" : "";
        result.SimilarityStatus=root.TryGetProperty("similarity_status",out var status) && status.ValueKind==JsonValueKind.String ? status.GetString()??"" : "";
        result.SearchStatus=root.TryGetProperty("search_status",out var searchStatus) && searchStatus.ValueKind==JsonValueKind.String ? searchStatus.GetString()??"" : "";
        result.OriginKind=root.TryGetProperty("origin_kind",out var originKind) && originKind.ValueKind==JsonValueKind.String ? originKind.GetString()??"" : "";
        result.GroupBoundary=root.TryGetProperty("group_boundary",out var boundary) && boundary.ValueKind==JsonValueKind.Number && boundary.TryGetDouble(out var cut) ? cut : null;
        result.LeadingTotal=root.TryGetProperty("leading_total",out var leading) && leading.TryGetInt32(out var n) ? n : result.Total;
        result.OtherTotal=root.TryGetProperty("other_total",out var other) && other.TryGetInt32(out var m) ? m : 0;
        foreach (var element in root.GetProperty("items").EnumerateArray())
        {
            var row=ReadRow(element);
            if(root.TryGetProperty("source",out var source) && source.ValueKind==JsonValueKind.String)
            {
                if(source.GetString()=="video-direct" && row.VideoMatchSource!="direct-video")
                    throw new InvalidDataException(AppText.L("動画の一致区間がありません。検索をやり直してください。", "Missing video match interval. Please search again."));
                if(source.GetString()=="video-audio-direct" && row.AudioMatchSource!="video-audio")
                    throw new InvalidDataException(AppText.L("動画内音声の一致区間がありません。検索をやり直してください。", "Missing video audio match interval. Please search again."));
            }
            row.ScoreKind=root.TryGetProperty("score_kind",out var scoreKind) && scoreKind.ValueKind==JsonValueKind.String ? scoreKind.GetString()??"" : "";
            result.Items.Add(row);
        }
        if (root.TryGetProperty("partial", out var partial) && partial.ValueKind == JsonValueKind.Object)
            result.PartialWords = partial.GetProperty("words").GetInt32();
        if (root.TryGetProperty("expansions", out var expansions) && expansions.ValueKind == JsonValueKind.Array)
            foreach (var entry in expansions.EnumerateArray())
                result.Expansions.Add(new SearchExpansion(
                    entry.GetProperty("term").GetString() ?? "",
                    entry.GetProperty("added").EnumerateArray().Select(word => word.GetString() ?? "").Where(word => word.Length > 0).ToArray(),
                    entry.TryGetProperty("truncated", out var truncated) && truncated.ValueKind == JsonValueKind.True));
        return result;
    }

    // Short, bounded notice text: which related words the literal search added.
    public static string DescribeExpansions(IReadOnlyList<SearchExpansion> expansions, int wordsPerTerm = 3)
    {
        var parts = expansions.Where(e => e.Added.Length > 0).Take(4).Select(e =>
        {
            var shown = string.Join(AppText.L("、", ", "), e.Added.Take(wordsPerTerm));
            var hidden = e.Added.Length - Math.Min(wordsPerTerm, e.Added.Length);
            return $"{e.Term}→{shown}{(hidden > 0 || e.Truncated ? AppText.L($" ほか{(hidden > 0 ? $"{hidden}語" : "")}", $" +{(hidden > 0 ? $"{hidden}" : "more")}") : "")}";
        }).ToList();
        if (parts.Count == 0) return "";
        return AppText.L(
            "登録した関連語も候補に含めています（" + string.Join(" / ", parts) + "）。入力した語に一致する作品を先に表示します。",
            "Including related terms from your dictionary (" + string.Join(" / ", parts) + "). Exact matches appear first.");
    }

    public static string DescribePartial(int? words) =>
        words is int count ? AppText.L(
            $"{count}語すべてに一致する作品はありません。{count - 1}語に一致する作品を表示しています。",
            $"No items matched all {count} words. Showing items matching {count - 1} words.") : "";

    public static MediaRow ParseItem(string text)
    {
        using var doc = JsonDocument.Parse(text);
        return ReadRow(doc.RootElement);
    }

    private static MediaRow ReadRow(JsonElement row)
    {
        var result = new MediaRow {
        Id = row.GetProperty("id").GetInt32(),
        Title = row.GetProperty("title").GetString() ?? "",
        Kind = row.GetProperty("kind").GetString() ?? "",
        Tags = row.GetProperty("tags").EnumerateArray().Select(t => t.GetString() ?? "").ToArray(),
        Shelf = row.GetProperty("shelf").GetString() ?? "",
        ShelfIds = row.TryGetProperty("shelf_ids", out var memberships) ? ShelfProtocol.ReadIds(memberships) : [],
        Favorite = row.GetProperty("favorite").GetBoolean(),
        Reviewed = row.GetProperty("reviewed").GetBoolean(),
        RootId = row.TryGetProperty("root_id", out var rootId) ? rootId.GetInt32() : 0,
        Modified = row.TryGetProperty("mtime_ns", out var modified) ? modified.GetInt64() : 0,
        Size = row.TryGetProperty("size_bytes", out var size) ? size.GetInt64() : 0,
        Location = row.TryGetProperty("relative_path", out var loc) ? loc.GetString() ?? "" : "",
        Availability = row.TryGetProperty("availability", out var av) ? av.GetString() ?? "" : "",
        SimilarityGroup = row.TryGetProperty("similarity_group",out var group) && group.ValueKind==JsonValueKind.String ? group.GetString()??"" : "",
        SimilarityOriginId = row.TryGetProperty("similarity_origin_id",out var origin) && origin.ValueKind==JsonValueKind.Number && origin.TryGetInt32(out var originId) && originId>0 ? originId : null,
        VideoMatchMs = row.TryGetProperty("video_match_ms",out var vms) && vms.ValueKind==JsonValueKind.Number && vms.TryGetInt32(out var vmsVal) && vmsVal is >=0 and <=86400000 ? vmsVal : null,
        VideoMatchEndMs = row.TryGetProperty("video_match_end_ms",out var vend) && vend.ValueKind==JsonValueKind.Number && vend.TryGetInt32(out var vendVal) && vendVal is >=0 and <=86400000 ? vendVal : null,
        VideoMatchSource = row.TryGetProperty("video_match_source",out var videoSource) && videoSource.ValueKind==JsonValueKind.String ? videoSource.GetString() : null,
        VideoMatchContract = row.TryGetProperty("video_match_contract",out var videoContract) && videoContract.ValueKind==JsonValueKind.String ? videoContract.GetString() : null,
        OriginMatchMs = row.TryGetProperty("origin_match_ms",out var oms) && oms.ValueKind==JsonValueKind.Number && oms.TryGetInt32(out var omsVal) && omsVal is >=0 and <=86400000 ? omsVal : null,
        OriginMatchEndMs = row.TryGetProperty("origin_match_end_ms",out var oend) && oend.ValueKind==JsonValueKind.Number && oend.TryGetInt32(out var oendVal) && oendVal is >=0 and <=86400000 ? oendVal : null,
        AudioMatchMs = row.TryGetProperty("audio_match_ms",out var ams) && ams.ValueKind==JsonValueKind.Number && ams.TryGetInt32(out var amsVal) && amsVal is >=0 and <=86400000 ? amsVal : null,
        AudioMatchEndMs = row.TryGetProperty("audio_match_end_ms",out var aend) && aend.ValueKind==JsonValueKind.Number && aend.TryGetInt32(out var aendVal) && aendVal is >=0 and <=86400000 ? aendVal : null,
        AudioMatchContract = row.TryGetProperty("audio_match_contract",out var audioContract) && audioContract.ValueKind==JsonValueKind.String ? audioContract.GetString() : null,
        AudioMatchSnippet = row.TryGetProperty("audio_match_snippet",out var snip) && snip.ValueKind==JsonValueKind.String ? (snip.GetString() is { Length: >0 } s ? (s.Length>120 ? s[..120]+"…" : s) : null) : null,
        AudioMatchSource = row.TryGetProperty("audio_match_source",out var audioSource)&&audioSource.ValueKind==JsonValueKind.String&&audioSource.GetString() is "direct-audio" or "video-audio"?audioSource.GetString():null,
        SemanticScore = row.TryGetProperty("semantic_score",out var score) && score.ValueKind==JsonValueKind.Number && score.TryGetDouble(out var value) && double.IsFinite(value) ? value : null,
        LiteralHits = row.TryGetProperty("literal_hits",out var hits) && hits.TryGetInt32(out var count) ? count : 0,
        LiteralWords = row.TryGetProperty("literal_words",out var words) && words.TryGetInt32(out var total) ? total : 0,
        MatchedModalities = ReadMatchedModalities(row),
        Match = row.TryGetProperty("match", out var match) && match.ValueKind == JsonValueKind.String ? match.GetString() ?? "" : "",
        AIPage = AIPageMatch.Read(row),
        Evidence = ReadEvidence(row)
        };
        // Video audio has a separate evidence contract. Never degrade an invalid
        // interval into representative-frame or legacy transcript evidence.
        if(result.AudioMatchSource=="video-audio" || result.Kind=="video" &&
            (row.TryGetProperty("audio_match_source",out _) || row.TryGetProperty("audio_match_contract",out _) || row.TryGetProperty("audio_match_end_ms",out _)))
        {
            static bool ValidAudioInterval(int? start,int? end)=>start is int a && end is int b && a>=0 && a<b && b<=86400000 && b-a<=30000;
            var hasOrigin=row.TryGetProperty("similarity_origin_id",out _);
            if(result.Kind!="video" || result.AudioMatchSource!="video-audio" || result.AudioMatchContract!="direct-audio-window:v1" ||
               !ValidAudioInterval(result.AudioMatchMs,result.AudioMatchEndMs) ||
               result.SemanticScore is null || result.AIPage is not null ||
               (hasOrigin && (result.SimilarityOriginId is null || !ValidAudioInterval(result.OriginMatchMs,result.OriginMatchEndMs))) ||
               (!hasOrigin && (row.TryGetProperty("origin_match_ms",out _) || row.TryGetProperty("origin_match_end_ms",out _))) ||
               row.TryGetProperty("video_match_ms",out _) || row.TryGetProperty("video_match_source",out _))
                throw new InvalidDataException(AppText.L("動画内音声の一致区間が無効です。検索をやり直してください。", "Invalid video audio match interval. Please search again."));
        }
        // Only direct-video rows carry these three fields. Never interpret a
        // missing or malformed interval as a legacy representative frame.
        if(row.TryGetProperty("video_match_source",out _) || row.TryGetProperty("video_match_contract",out _) || row.TryGetProperty("video_match_end_ms",out _))
        {
            static bool ValidInterval(int? start,int? end) => start is int a && end is int b && a>=0 && a<b && b<=86400000 && b-a<=16000;
            bool hasOrigin=row.TryGetProperty("similarity_origin_id",out _);
            if(result.Kind!="video" || result.VideoMatchSource!="direct-video" || result.VideoMatchContract!="direct-video-window:v1" ||
               !ValidInterval(result.VideoMatchMs,result.VideoMatchEndMs) ||
               (hasOrigin && (result.SimilarityOriginId is null || !ValidInterval(result.OriginMatchMs,result.OriginMatchEndMs))) ||
               (!hasOrigin && (row.TryGetProperty("origin_match_ms",out _) || row.TryGetProperty("origin_match_end_ms",out _))))
                throw new InvalidDataException(AppText.L("動画の一致区間が無効です。検索をやり直してください。", "Invalid video match interval. Please search again."));
        }
        return result;
    }

    private static string[] ReadMatchedModalities(JsonElement row)
    {
        if (!row.TryGetProperty("matched_modalities", out var list) || list.ValueKind != JsonValueKind.Array) return [];
        var items = new List<string>(7);
        foreach (var entry in list.EnumerateArray())
        {
            if (entry.ValueKind != JsonValueKind.String) continue;
            var token = entry.GetString();
            if (token is "name_tag" or "related_term" or "text_meaning" or "visual" or "page" or "video" or "audio" && !items.Contains(token))
                items.Add(token);
        }
        return items.ToArray();
    }

    private static SearchEvidence? ReadEvidence(JsonElement row)
    {
        if (!row.TryGetProperty("search_evidence", out var value) || value.ValueKind != JsonValueKind.Object) return null;
        var budget = SearchEvidence.MaxWords;
        string[] Words(string name)
        {
            if (!value.TryGetProperty(name, out var list) || list.ValueKind != JsonValueKind.Array) return [];
            var words = new List<string>();
            foreach (var word in list.EnumerateArray())
            {
                if (budget <= 0) break;
                if (word.ValueKind != JsonValueKind.String) continue;
                var text = (word.GetString() ?? "").Trim();
                if (text.Length == 0) continue;
                if (text.Length > SearchEvidence.MaxWordLength)
                {
                    var cut = char.IsHighSurrogate(text[SearchEvidence.MaxWordLength - 1]) ? SearchEvidence.MaxWordLength - 1 : SearchEvidence.MaxWordLength;
                    text = text[..cut] + "…";
                }
                words.Add(text); budget--;
            }
            return words.ToArray();
        }
        var evidence = new SearchEvidence(Words("direct_words"), Words("related_words"), Words("missing_words"));
        return evidence.Direct.Length + evidence.Related.Length + evidence.Missing.Length == 0 ? null : evidence;
    }

    // Short per-row reason. Distinguishes typed words found as-is, words found only through
    // the user's related-term dictionary, and words this row lacks. Not a confidence value.
    public static string DescribeEvidence(SearchEvidence? evidence, int wordsPerPart = 4)
    {
        if (evidence is null) return "";
        static string Part(string label, string[] words, int limit) =>
            words.Length == 0 ? "" : label + string.Join(AppText.L("、", ", "), words.Take(limit)) + (words.Length > limit ? AppText.L($" ほか{words.Length - limit}語", $" +{words.Length - limit} more") : "");
        var parts = new[] {
            Part(AppText.L("入力語で一致：", "Direct match: "), evidence.Direct, wordsPerPart),
            Part(AppText.L("関連語で一致：", "Related match: "), evidence.Related, wordsPerPart),
            Part(AppText.L("一致なし：", "Missing: "), evidence.Missing, wordsPerPart)
        }.Where(part => part.Length > 0);
        return string.Join(" / ", parts);
    }

    public static (string Primary, string? Score, string? Secondary) FormatTileEvidence(string icon, string summary)
    {
        var normalized = summary.Replace("\r\n", "\n");
        var rawLines = normalized.Split('\n', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
        if (rawLines.Length == 0) return (icon, null, null);
        string? primary = null;
        string? score = null;
        string? literalPart = null;
        var extraLines = new List<string>();
        for (var i = 0; i < rawLines.Length; i++)
        {
            var line = rawLines[i];
            if (i > 0 && (line.StartsWith("モデル:", StringComparison.Ordinal) || line.StartsWith("Model:", StringComparison.Ordinal))) continue;
            var parts = line.Split(" · ", StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
            var kept = new List<string>(parts.Length);
            var keepLiteralInline = i != 0 || parts.Any(p => p is "AI候補" or "AI candidate");
            foreach (var part in parts)
            {
                if (score is null && (part.StartsWith("一致率 ", StringComparison.Ordinal) || part.StartsWith("類似度 ", StringComparison.Ordinal)
                    || part.StartsWith("Match score ", StringComparison.Ordinal) || part.StartsWith("Similarity ", StringComparison.Ordinal)))
                {
                    score = part;
                    continue;
                }
                if (!keepLiteralInline && parts.Length > 1 && literalPart is null
                    && (part.StartsWith("文字一致", StringComparison.Ordinal) || part.StartsWith("Text match", StringComparison.Ordinal)))
                {
                    literalPart = part;
                    continue;
                }
                kept.Add(part);
            }
            var cleaned = string.Join(" · ", kept);
            if (i == 0)
            {
                primary = cleaned.Length > 0 ? cleaned : line;
            }
            else if (cleaned.Length > 0)
            {
                extraLines.Add(cleaned);
            }
        }
        var primaryBase = string.IsNullOrEmpty(primary) ? rawLines[0] : primary;
        var primaryText = primaryBase.StartsWith(icon, StringComparison.Ordinal) ? primaryBase : $"{icon} {primaryBase}";
        string? secondary = extraLines.Count > 0 ? string.Join(" · ", extraLines) : literalPart;
        return (primaryText, score, secondary);
    }

    public static string CreateUpdate(int id, IEnumerable<string> tags, string shelf, bool favorite, bool reviewed, IReadOnlyList<long>? shelfIds = null)
    {
        using var stream = new MemoryStream();
        using (var json = new Utf8JsonWriter(stream)) {
            json.WriteStartObject();
            json.WritePropertyName("ids");
            json.WriteStartArray();
            json.WriteNumberValue(id);
            json.WriteEndArray();
            json.WritePropertyName("changes");
            json.WriteStartObject();
            json.WritePropertyName("tags");
            json.WriteStartArray();
            foreach (var tag in tags) json.WriteStringValue(tag);
            json.WriteEndArray();
            if(shelfIds is null) json.WriteString("shelf", shelf);
            else {
                ShelfProtocol.ValidateIds(shelfIds);
                json.WritePropertyName("shelf_ids");json.WriteStartArray();
                foreach(var sid in shelfIds.Order()) json.WriteNumberValue(sid);
                json.WriteEndArray();
            }
            json.WriteBoolean("favorite", favorite);
            json.WriteBoolean("reviewed", reviewed);
            json.WriteEndObject();
            json.WriteEndObject();
        }
        return Encoding.UTF8.GetString(stream.ToArray());
    }
}
