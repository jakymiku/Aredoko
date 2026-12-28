namespace Aredoko.Core;
public enum PendingEdit { None, TagInput, UnsavedDraft }

public readonly record struct EditorState(string Tags, string Shelf, bool Favorite, bool Reviewed)
{
    public IReadOnlyList<string>? TagItems { get; init; }
    public IReadOnlyList<long>? ShelfIds { get; init; }
    public static bool IsDirty(EditorState saved, EditorState current) =>
        (saved.TagItems is not null || current.TagItems is not null
            ? !saved.ParsedTags.SequenceEqual(current.ParsedTags)
            : saved.Tags != current.Tags) ||
        saved.Favorite != current.Favorite || saved.Reviewed != current.Reviewed ||
        (saved.ShelfIds is null || current.ShelfIds is null
            ? saved.ShelfIds is not null || current.ShelfIds is not null || saved.Shelf != current.Shelf
            : !saved.ShelfIds.Order().SequenceEqual(current.ShelfIds.Order()));
    // Committing the input box moves tags into the draft before validation and I/O.
    // An empty input box therefore does not mean the draft has been saved.
    public PendingEdit PendingChanges(EditorState draft, string? tagInput) =>
        IsDirty(this, draft) ? PendingEdit.UnsavedDraft :
        !string.IsNullOrWhiteSpace(tagInput) ? PendingEdit.TagInput : PendingEdit.None;
    public string[] ParsedTags => TagItems is not null
        ? TagItems.Select(t => t.Trim()).Where(t => t.Length > 0).Distinct().ToArray()
        : Tags.Split([',','、'],StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).Distinct().ToArray();
    public string? Validate()
    {
        var tags = ParsedTags;
        return tags.Length > 30 || tags.Any(t=>t.Length > 60)
            ? AppText.L("タグは30個まで、各60文字以内です。","Up to 30 tags allowed (max 60 characters each).")
            : Shelf.Length > 80
                ? AppText.L("棚は80文字以内です。","Shelf name must be 80 characters or fewer.")
                : null;
    }
}
public sealed class RequestVersion { private long current; public long Next()=>Interlocked.Increment(ref current); public bool IsCurrent(long value)=>Interlocked.Read(ref current)==value; }
