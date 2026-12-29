using Aredoko.Core;
using System.Text.Json.Nodes;

static class AuditRegressionTests
{
    public static async Task Run(Action<bool, string> check)
    {
        // H04 (B06): Approved tag containing Japanese touten ("、") is preserved intact across shelf/reviewed edits.
        var saved = new EditorState("赤、白", "棚A", false, false) { TagItems = ["赤、白"], ShelfIds = [1] };
        var shelfChanged = saved with { Shelf = "棚B", ShelfIds = [2] };
        check(saved.ParsedTags.SequenceEqual(["赤、白"]), "TagItems preserves touten tag without splitting");
        check(shelfChanged.ParsedTags.SequenceEqual(["赤、白"]), "shelf edit keeps touten tag intact");
        check(EditorState.IsDirty(saved, shelfChanged), "shelf change with TagItems marks dirty");
        check(!EditorState.IsDirty(saved, saved with { TagItems = ["赤、白"] }), "identical TagItems is clean");

        // M09 + Review #7: PageChunkRequests.Scope accepts shelf_ids, shelf_filter_ids, tag, and canonicalizes multi-kind identically to Python ai_scope.
        var extendedScope = JsonNode.Parse("""{"root_ids":[2,1],"kind":"image,book","shelf":null,"shelf_ids":[5,3],"shelf_filter_ids":[8],"tag":" 幻想郷 ","book_pages":"all_pages"}""")!.AsObject();
        var plan = PageChunkRequests.Plan(10, new string('a', 64), extendedScope, 16, "profile-key");
        var normalizedScope = plan["scope"]!.AsObject();
        check(normalizedScope["kind"]!.GetValue<string>() == "book,image", "PageChunkRequests canonicalizes multi-kind order");
        check(normalizedScope["shelf_ids"]!.AsArray().Select(n => n!.GetValue<long>()).SequenceEqual([3L, 5L]), "PageChunkRequests sorts shelf_ids");
        check(normalizedScope["tag"]!.GetValue<string>() == "幻想郷", "PageChunkRequests trims tag");
        var fullCanonical = PageChunkRequests.Plan(10, new string('a', 64), JsonNode.Parse("""{"root_ids":null,"kind":"material,compressed,audio,video,image,book","shelf":null}""")!.AsObject(), 16, "profile-key")["scope"]!.AsObject();
        check(fullCanonical["kind"]!.GetValue<string>() == "", "PageChunkRequests collapses all 6 canonical kinds to empty");
        var fullStorage = PageChunkRequests.Plan(10, new string('a', 64), JsonNode.Parse("""{"root_ids":null,"kind":"archive,material,audio,video,image,book","shelf":null}""")!.AsObject(), 16, "profile-key")["scope"]!.AsObject();
        check(fullStorage["kind"]!.GetValue<string>() == "", "PageChunkRequests collapses all 6 storage kinds to empty");
        var archiveOnly = PageChunkRequests.Plan(10, new string('a', 64), JsonNode.Parse("""{"root_ids":null,"kind":"archive","shelf":null}""")!.AsObject(), 16, "profile-key")["scope"]!.AsObject();
        check(archiveOnly["kind"]!.GetValue<string>() == "archive", "PageChunkRequests preserves standalone archive kind");
        bool badKindRejected = false;
        try { PageChunkRequests.Plan(10, new string('a', 64), JsonNode.Parse("""{"root_ids":null,"kind":"book,bogus","shelf":null}""")!.AsObject(), 16, "profile-key"); }
        catch (ArgumentException) { badKindRejected = true; }
        check(badKindRejected, "PageChunkRequests rejects unknown kind token");

        // Review #1: PageBatchStatus.Parse accepts completed book with skipped pages (0 <= indexed <= total).
        var jobId = new string('1', 32);
        var bookRev = new string('d', 64);
        var skippedBatchJson = $$"""
        {"job":"book-page-batch","job_id":"{{jobId}}","profile":"prof","state":"complete","total":4,"processed":4,"indexed":2,"reused":0,"books_total":1,"books_completed":1,"books_failed":0,"error":"","books":[{"item_id":7,"revision":"{{bookRev}}","state":"complete","total":4,"processed":4,"indexed":2,"reused":0,"error":""}]}
        """;
        var parsedBatch = PageBatchStatus.Parse(System.Text.Encoding.UTF8.GetBytes(skippedBatchJson), "prof", jobId);
        check(parsedBatch.State == "complete" && parsedBatch.Indexed == 2 && parsedBatch.Total == 4 && parsedBatch.Books[0].Indexed == 2, "PageBatchStatus accepts completed book with skipped pages");
        var badPendingBatchJson = $$"""
        {"job":"book-page-batch","job_id":"{{jobId}}","profile":"prof","state":"running","total":4,"processed":2,"indexed":1,"reused":0,"books_total":1,"books_completed":0,"books_failed":0,"error":"","books":[{"item_id":7,"revision":"{{bookRev}}","state":"running","total":4,"processed":2,"indexed":1,"reused":0,"error":""}]}
        """;
        bool badPendingRejected = false;
        try { PageBatchStatus.Parse(System.Text.Encoding.UTF8.GetBytes(badPendingBatchJson), "prof", jobId); }
        catch (InvalidDataException) { badPendingRejected = true; }
        check(badPendingRejected, "PageBatchStatus still rejects indexed>0 for non-complete book");

        // M09: ReaderProgressWriter recovers after StateChanged subscriber throws & never deadlocks on re-entrant Queue.
        var manifest = new ArchiveManifest(1, 10, new string('b', 64));
        int saveCalls = 0;
        var writer = new ReaderProgressWriter((_, _) => { saveCalls++; return Task.CompletedTask; });
        int notifyCalls = 0;
        writer.StateChanged += _ =>
        {
            notifyCalls++;
            if (notifyCalls == 1) throw new InvalidOperationException("simulated UI failure");
        };
        writer.Queue(manifest, 1, ReaderDisplayMode.Single);
        bool faulted = false;
        try { await writer.FlushAsync(); } catch (InvalidOperationException) { faulted = true; }
        check(faulted && !writer.HasPending, "ReaderProgressWriter resets running after StateChanged failure");
        writer.Queue(manifest, 2, ReaderDisplayMode.Single);
        await writer.FlushAsync();
        check(saveCalls == 2 && notifyCalls == 2, "ReaderProgressWriter continues saving after StateChanged failure");

        // M09 + Review #12: ViewerPageCache keeps cached entry intact when revalidation cancels inside source().
        using var pageCache = new ViewerPageCache<int, string>(capacity: 4, budget: 1024);
        var etag = "W/\"" + new string('c', 64) + "\"";
        var v1 = await pageCache.ReadAsync(
            0,
            (_, _) => Task.FromResult(new ViewerSource([1, 2, 3], etag, "image/png", false)),
            (_, _, _) => Task.FromResult(new DecodedViewerPage<string>("page-0", 16)),
            CancellationToken.None);
        check(v1 == "page-0" && pageCache.Count == 1, "ViewerPageCache stores initial page");
        using var cancelCts = new CancellationTokenSource();
        bool sourceEntered = false;
        bool cancelled = false;
        try
        {
            await pageCache.ReadAsync(
                0,
                (_, ct) =>
                {
                    sourceEntered = true;
                    cancelCts.Cancel();
                    return Task.FromCanceled<ViewerSource>(ct);
                },
                (_, _, _) => throw new Exception("should not decode"),
                cancelCts.Token);
        }
        catch (OperationCanceledException) { cancelled = true; }
        check(sourceEntered && cancelled && pageCache.Count == 1, "ViewerPageCache preserves valid entry on in-flight source OperationCanceledException");

        // Protocol null coverage_limit does not crash & JsonElement overload matches string overload.
        var nullCov = Protocol.ParseSearch("""{"total":0,"items":[],"coverage_limit":null}""");
        check(nullCov.CoverageLimit is null, "Protocol.ParseSearch tolerates null coverage_limit");
        using (var elemDoc = System.Text.Json.JsonDocument.Parse("""{"total":1,"items":[{"id":7,"title":"test.png","kind":"image","tags":["a"],"shelf":"","favorite":false,"reviewed":true}]}"""))
        {
            var fromElem = Protocol.ParseSearch(elemDoc.RootElement);
            check(fromElem.Total == 1 && fromElem.Items.Count == 1 && fromElem.Items[0].Id == 7, "Protocol.ParseSearch(JsonElement) parses items directly");
        }

        // ErrorText & UiStrings new translations.
        var prevLang = AppText.CurrentLanguage;
        try
        {
            AppText.Apply("ja");
            check(ErrorText.Localize("Compat video unavailable").Contains("互換形式"), "ErrorText translates compat video error");
            check(ErrorText.Localize("Page source changed; review again").Contains("元ファイルが変わりました"), "ErrorText translates page source changed error");
            check(ErrorText.Localize("Backup destination cannot overlap the logs directory").Contains("ログフォルダ"), "ErrorText translates backup-in-logs error");
            check(ErrorText.Localize("Database busy; retry shortly").Contains("データベース"), "ErrorText translates database busy 503 error");
            AppText.Apply("en");
            check(AppText.TranslateBackend("設定は保存済みです。状態の再確認が必要です。") == "Settings saved. Status refresh is required.", "UiStrings translates ai_setup_jobs post-save message");
        }
        finally { AppText.Apply(prevLang); }

        // Wave 5.2 U04: FolderScopeDescriber.DescribeShelfIntersection warns on disjoint or partial AI shelf scope overlap.
        var shelves = new[] { new ShelfDescriptor(1, "棚A", 2, null), new ShelfDescriptor(2, "棚B", 3, null), new ShelfDescriptor(3, "棚C", 1, null) };
        var scopeIds = JsonNode.Parse("""{"root_ids":null,"kind":"","shelf":null,"shelf_ids":[1,2]}""")!.AsObject();
        check(FolderScopeDescriber.DescribeShelfIntersection(shelves, null, scopeIds) is null, "DescribeShelfIntersection null when no UI shelf filter");
        check(FolderScopeDescriber.DescribeShelfIntersection(shelves, [1], scopeIds) is null, "DescribeShelfIntersection null on full overlap");
        var partialWarn = FolderScopeDescriber.DescribeShelfIntersection(shelves, [1, 3], scopeIds);
        check(partialWarn is not null && partialWarn.Contains("1/2"), "DescribeShelfIntersection reports partial overlap");
        var disjointWarn = FolderScopeDescriber.DescribeShelfIntersection(shelves, [3], scopeIds);
        check(disjointWarn is not null && disjointWarn.Contains("0"), "DescribeShelfIntersection warns on disjoint shelf_ids");
        var unshelvedScope = JsonNode.Parse("""{"root_ids":null,"kind":"","shelf":""}""")!.AsObject();
        var unshelvedWarn = FolderScopeDescriber.DescribeShelfIntersection(shelves, [1], unshelvedScope);
        check(unshelvedWarn is not null && unshelvedWarn.Contains("0"), "DescribeShelfIntersection warns when AI scope is unshelved-only");

        // Wave 6.1 U01: Protocol parses matched_modalities & hybrid_literal_total contract safely.
        var hybridResp = Protocol.ParseSearch("""
        {"total":3,"search_complete":true,"search_candidate_total":5,"indexed_total":2,"hybrid_literal_total":1,"score_kind":"reciprocal-rank","items":[{"id":1,"title":"博麗霊夢.jpg","kind":"image","tags":["巫女"],"shelf":"","favorite":false,"reviewed":false,"semantic_score":0.031,"literal_words":2,"literal_hits":2,"matched_modalities":["name_tag","related_term","visual","ignored_token"]}]}
        """);
        check(hybridResp.Total == 3 && hybridResp.IndexedTotal == 2 && hybridResp.HybridLiteralTotal == 1, "Protocol accepts valid hybrid_literal_total within candidate budget");
        check(hybridResp.Items[0].MatchedModalities.SequenceEqual(["name_tag", "related_term", "visual"]), "Protocol filters and preserves matched_modalities tokens");
        check(hybridResp.Items[0].AIEvidence.Contains("関連語") && hybridResp.Items[0].ModalitySummary.Contains("関連語"), "MediaRow surfaces related_term evidence cleanly");
        bool badHybridRejected = false;
        try { Protocol.ParseSearch("""{"total":4,"items":[],"search_complete":true,"search_candidate_total":5,"indexed_total":2,"hybrid_literal_total":1}"""); }
        catch (InvalidDataException) { badHybridRejected = true; }
        check(badHybridRejected, "Protocol rejects total exceeding indexed_total + hybrid_literal_total");
        bool badOverflowHybridRejected = false;
        try { Protocol.ParseSearch("""{"total":3,"items":[],"search_complete":true,"search_candidate_total":3,"indexed_total":2,"hybrid_literal_total":2}"""); }
        catch (InvalidDataException) { badOverflowHybridRejected = true; }
        check(badOverflowHybridRejected, "Protocol rejects indexed_total + hybrid_literal_total exceeding search_candidate_total");
    }
}
