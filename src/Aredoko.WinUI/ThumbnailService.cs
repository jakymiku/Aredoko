using Aredoko.Core;
using Microsoft.UI.Xaml.Media.Imaging;
using Windows.Storage.Streams;

namespace Aredoko_WinUI;

internal sealed class ThumbnailService(LibraryApi api)
{
    private const int MaxMemoryEntries = 2000;
    private const long MaxMemoryBytes = 768L * 1024 * 1024;
    private const int MaxPngEntries = 6000;
    private const long MaxPngBytes = 384L * 1024 * 1024;
    private sealed class InflightFetch(CancellationTokenSource cts, Task<byte[]?> task, bool isPrefetch = false)
    {
        public CancellationTokenSource Cts { get; } = cts;
        public Task<byte[]?> Task { get; } = task;
        public bool IsPrefetch { get; } = isPrefetch;
        public int Waiters = 1;
        public bool Completed;
        public bool Retired;
        private int ctsRefs = 2;
        public void ReleaseCts()
        {
            if (Interlocked.Decrement(ref ctsRefs) == 0) Cts.Dispose();
        }
    }

    private readonly SemaphoreSlim workers = new(8, 8);
    private readonly SemaphoreSlim prefetchWorkers = new(3, 3);
    private readonly object cacheLock = new();
    private readonly Dictionary<(long Generation, int ItemId, int Edge), LinkedListNode<CacheEntry>> cacheMap = new();
    private readonly LinkedList<CacheEntry> cacheOrder = new();
    private readonly Dictionary<(long Generation, int ItemId, int Edge), LinkedListNode<PngEntry>> pngMap = new();
    private readonly LinkedList<PngEntry> pngOrder = new();
    private readonly Dictionary<(long Generation, int ItemId, int Edge), InflightFetch> inflight = new();
    private CancellationTokenSource generationCts = new();
    private long currentMemoryBytes;
    private long currentPngBytes;
    private long generation = 1;

    private readonly record struct CacheEntry((long Generation, int ItemId, int Edge) Key, BitmapImage Image, long Bytes);
    private readonly record struct PngEntry((long Generation, int ItemId, int Edge) Key, byte[] Data);

    public BitmapImage? TryGetCached(MediaRow row, int edge)
    {
        if (row.Availability != "present" || (row.Kind != "image" && row.Kind != "book" && row.Kind != "archive" && row.Kind != "video")) return null;
        lock (cacheLock)
        {
            var key = (generation, row.Id, edge);
            if (!cacheMap.TryGetValue(key, out var node)) return null;
            cacheOrder.Remove(node);
            cacheOrder.AddFirst(node);
            return node.Value.Image;
        }
    }

    private byte[]? TryGetPng(long expectedGeneration, int itemId, int edge)
    {
        lock (cacheLock)
        {
            if (expectedGeneration != generation) return null;
            var key = (expectedGeneration, itemId, edge);
            if (!pngMap.TryGetValue(key, out var node)) return null;
            pngOrder.Remove(node);
            pngOrder.AddFirst(node);
            return node.Value.Data;
        }
    }

    private bool HasPng(long expectedGeneration, int itemId, int edge)
    {
        lock (cacheLock)
        {
            if (expectedGeneration != generation) return false;
            var key = (expectedGeneration, itemId, edge);
            return cacheMap.ContainsKey(key) || pngMap.ContainsKey(key);
        }
    }

    public void ResetSession()
    {
        CancellationTokenSource previous;
        List<InflightFetch> retired;
        lock (cacheLock)
        {
            generation++;
            previous = generationCts;
            generationCts = new CancellationTokenSource();
            retired = [];
            foreach (var entry in inflight.Values)
            {
                if (!entry.Retired)
                {
                    entry.Retired = true;
                    retired.Add(entry);
                }
            }
            inflight.Clear();
            cacheMap.Clear();
            cacheOrder.Clear();
            currentMemoryBytes = 0;
            pngMap.Clear();
            pngOrder.Clear();
            currentPngBytes = 0;
        }
        previous.Cancel();
        foreach (var entry in retired)
            entry.ReleaseCts();
    }

    public void InvalidateItem(int itemId)
    {
        List<InflightFetch> retired;
        lock (cacheLock)
        {
            retired = [];
            foreach (var key in inflight.Keys.Where(k => k.ItemId == itemId).ToArray())
            {
                if (inflight.Remove(key, out var entry) && !entry.Retired)
                {
                    entry.Retired = true;
                    retired.Add(entry);
                }
            }
            foreach (var key in cacheMap.Keys.Where(k => k.ItemId == itemId).ToArray())
            {
                if (cacheMap.Remove(key, out var node))
                {
                    cacheOrder.Remove(node);
                    currentMemoryBytes = Math.Max(0, currentMemoryBytes - node.Value.Bytes);
                }
            }
            foreach (var key in pngMap.Keys.Where(k => k.ItemId == itemId).ToArray())
            {
                if (pngMap.Remove(key, out var node))
                {
                    pngOrder.Remove(node);
                    currentPngBytes = Math.Max(0, currentPngBytes - node.Value.Data.LongLength);
                }
            }
        }
        foreach (var entry in retired)
        {
            entry.Cts.Cancel();
            entry.ReleaseCts();
        }
    }

    private void PutPng(long expectedGeneration, int itemId, int edge, byte[] png)
    {
        if (png.LongLength > MaxPngBytes) return;
        lock (cacheLock)
        {
            if (expectedGeneration != generation) return;
            var key = (expectedGeneration, itemId, edge);
            if (pngMap.TryGetValue(key, out var existing))
            {
                pngOrder.Remove(existing);
                pngMap.Remove(key);
                currentPngBytes = Math.Max(0, currentPngBytes - existing.Value.Data.LongLength);
            }
            var node = new LinkedListNode<PngEntry>(new PngEntry(key, png));
            pngOrder.AddFirst(node);
            pngMap[key] = node;
            currentPngBytes += png.LongLength;
            while ((pngOrder.Count > MaxPngEntries || (currentPngBytes > MaxPngBytes && pngOrder.Count > 1)) && pngOrder.Last is { } oldest)
            {
                pngOrder.RemoveLast();
                pngMap.Remove(oldest.Value.Key);
                currentPngBytes = Math.Max(0, currentPngBytes - oldest.Value.Data.LongLength);
            }
        }
    }

    private void Put(long expectedGeneration, int itemId, int edge, BitmapImage image, long estimatedBytes)
    {
        lock (cacheLock)
        {
            if (expectedGeneration != generation) return;
            var key = (expectedGeneration, itemId, edge);
            if (cacheMap.TryGetValue(key, out var existing))
            {
                cacheOrder.Remove(existing);
                cacheMap.Remove(key);
                currentMemoryBytes = Math.Max(0, currentMemoryBytes - existing.Value.Bytes);
            }
            var node = new LinkedListNode<CacheEntry>(new CacheEntry(key, image, estimatedBytes));
            cacheOrder.AddFirst(node);
            cacheMap[key] = node;
            currentMemoryBytes += estimatedBytes;
            while ((cacheOrder.Count > MaxMemoryEntries || (currentMemoryBytes > MaxMemoryBytes && cacheOrder.Count > 1)) && cacheOrder.Last is { } oldest)
            {
                cacheOrder.RemoveLast();
                cacheMap.Remove(oldest.Value.Key);
                currentMemoryBytes = Math.Max(0, currentMemoryBytes - oldest.Value.Bytes);
            }
        }
    }

    private static async Task<InMemoryRandomAccessStream> CreateMemoryStreamAsync(byte[] png, CancellationToken cancellation)
    {
        var stream = new InMemoryRandomAccessStream();
        try
        {
            using (var writer = new DataWriter(stream))
            {
                writer.WriteBytes(png);
                await writer.StoreAsync().AsTask(cancellation).ConfigureAwait(false);
                writer.DetachStream();
            }
            stream.Seek(0);
            return stream;
        }
        catch
        {
            stream.Dispose();
            throw;
        }
    }

    private async Task<byte[]?> FetchBytesAsync(int itemId, int edge, CancellationToken genToken)
    {
        await workers.WaitAsync(genToken).ConfigureAwait(false);
        try
        {
            genToken.ThrowIfCancellationRequested();
            return await api.ThumbnailAsync(itemId, edge, genToken).ConfigureAwait(false);
        }
        finally { workers.Release(); }
    }

    private async Task<byte[]?> FetchPrefetchBytesAsync(int itemId, int edge, CancellationToken genToken)
    {
        await prefetchWorkers.WaitAsync(genToken).ConfigureAwait(false);
        try
        {
            genToken.ThrowIfCancellationRequested();
            return await api.ThumbnailAsync(itemId, edge, genToken, nearby: true).ConfigureAwait(false);
        }
        finally { prefetchWorkers.Release(); }
    }

    private InflightFetch RegisterInflightUnlocked((long Generation, int ItemId, int Edge) key, bool isPrefetch)
    {
        var cts = CancellationTokenSource.CreateLinkedTokenSource(generationCts.Token);
        var task = isPrefetch
            ? FetchPrefetchBytesAsync(key.ItemId, key.Edge, cts.Token)
            : FetchBytesAsync(key.ItemId, key.Edge, cts.Token);
        var created = new InflightFetch(cts, task, isPrefetch);
        inflight[key] = created;
        _ = created.Task.ContinueWith(t =>
        {
            if (t.IsFaulted) _ = t.Exception;
            bool releaseRetired = false;
            lock (cacheLock)
            {
                created.Completed = true;
                if (inflight.TryGetValue(key, out var current) && ReferenceEquals(current, created))
                    inflight.Remove(key);
                if (!created.Retired) { created.Retired = true; releaseRetired = true; }
            }
            created.ReleaseCts();
            if (releaseRetired) created.ReleaseCts();
        }, CancellationToken.None, TaskContinuationOptions.ExecuteSynchronously, TaskScheduler.Default);
        return created;
    }

    private void ReleaseInflightWaiter((long Generation, int ItemId, int Edge) key, InflightFetch sharedFetch)
    {
        var cancelNow = false;
        var disposeNow = false;
        lock (cacheLock)
        {
            sharedFetch.Waiters--;
            if (sharedFetch.Waiters == 0 && !sharedFetch.Retired)
            {
                sharedFetch.Retired = true;
                if (inflight.TryGetValue(key, out var current) && ReferenceEquals(current, sharedFetch))
                    inflight.Remove(key);
                cancelNow = !sharedFetch.Completed;
                disposeNow = true;
            }
        }
        if (cancelNow) sharedFetch.Cts.Cancel();
        if (disposeNow) sharedFetch.ReleaseCts();
    }

    public async Task<BitmapImage?> GetAsync(MediaRow row, CancellationToken cancellation, int edge = PreviewPolicy.Edge)
    {
        if (row.Availability != "present" || (row.Kind != "image" && row.Kind != "book" && row.Kind != "archive" && row.Kind != "video")) return null;
        cancellation.ThrowIfCancellationRequested();
        if (TryGetCached(row, edge) is { } cached) return cached;
        (long Generation, int ItemId, int Edge) key;
        byte[]? cachedPng;
        InflightFetch? sharedFetch = null;
        lock (cacheLock)
        {
            key = (generation, row.Id, edge);
            cachedPng = pngMap.TryGetValue(key, out var pngNode) ? pngNode.Value.Data : null;
            if (cachedPng is not null)
            {
                pngOrder.Remove(pngNode!);
                pngOrder.AddFirst(pngNode!);
            }
            else if (inflight.TryGetValue(key, out var existing) && !existing.Cts.IsCancellationRequested)
            {
                existing.Waiters++;
                sharedFetch = existing;
            }
            else
            {
                sharedFetch = RegisterInflightUnlocked(key, isPrefetch: false);
            }
        }
        try
        {
            // All supported media thumbnails (including videos) flow through the
            // guarded persistent thumbnail endpoint with live source validation.
            byte[]? png = null;
            if (cachedPng is not null)
            {
                cancellation.ThrowIfCancellationRequested();
                png = cachedPng;
            }
            else
            {
                var retryVisible = false;
                try
                {
                    cancellation.ThrowIfCancellationRequested();
                    png = await sharedFetch!.Task.WaitAsync(cancellation);
                    if (png is null && sharedFetch.IsPrefetch) retryVisible = true;
                }
                catch (Exception ex) when (sharedFetch!.IsPrefetch && !cancellation.IsCancellationRequested && ex is HttpRequestException or IOException or OperationCanceledException)
                {
                    // A nearby-priority prefetch may be shed (503) under load; fall back once to visible priority.
                    retryVisible = true;
                }
                finally
                {
                    ReleaseInflightWaiter(key, sharedFetch!);
                }
                if (retryVisible)
                {
                    cancellation.ThrowIfCancellationRequested();
                    InflightFetch visibleFetch;
                    lock (cacheLock)
                    {
                        if (key.Generation != generation) return null;
                        if (pngMap.TryGetValue(key, out var racedPng))
                        {
                            pngOrder.Remove(racedPng);
                            pngOrder.AddFirst(racedPng);
                            png = racedPng.Value.Data;
                            visibleFetch = null!;
                        }
                        else if (inflight.TryGetValue(key, out var existing) && !existing.IsPrefetch && !existing.Cts.IsCancellationRequested)
                        {
                            existing.Waiters++;
                            visibleFetch = existing;
                        }
                        else
                        {
                            visibleFetch = RegisterInflightUnlocked(key, isPrefetch: false);
                        }
                    }
                    if (png is null)
                    {
                        try
                        {
                            cancellation.ThrowIfCancellationRequested();
                            png = await visibleFetch.Task.WaitAsync(cancellation);
                        }
                        finally
                        {
                            ReleaseInflightWaiter(key, visibleFetch);
                        }
                    }
                }
            }
            if (png is null) return null;
            if (cachedPng is null)
                PutPng(key.Generation, row.Id, edge, png);
            cancellation.ThrowIfCancellationRequested();
            if (TryGetCached(row, edge) is { } racedHit) return racedHit;
            using var stream = await CreateMemoryStreamAsync(png, cancellation);
            var image = new BitmapImage();
            await image.SetSourceAsync(stream);
            cancellation.ThrowIfCancellationRequested();
            var pixelBytes = (long)image.PixelWidth * image.PixelHeight * 4L;
            var estimatedBytes = pixelBytes > 0 ? pixelBytes : Math.Max((long)edge * edge * 4L, png.LongLength * 4L);
            Put(key.Generation, row.Id, edge, image, estimatedBytes);
            return image;
        }
        catch (OperationCanceledException) { throw; }
        catch (Exception ex) when (ex is HttpRequestException or ObjectDisposedException or IOException)
        {
            // Transient transport/offline failures are retried on next realization.
            cancellation.ThrowIfCancellationRequested(); return null;
        }
        catch (Exception ex) when (ex is System.Runtime.InteropServices.COMException or ArgumentException or InvalidDataException)
        {
            // Unsupported codecs, corrupt sources, and offline media use a label.
            cancellation.ThrowIfCancellationRequested(); return null;
        }
    }

    public async Task PrefetchRowsAsync(IReadOnlyList<MediaRow> rows, int edge, CancellationToken cancellation)
    {
        if (rows.Count == 0) return;
        long expectedGen;
        CancellationToken genToken;
        lock (cacheLock)
        {
            expectedGen = generation;
            genToken = generationCts.Token;
        }
        using var linked = CancellationTokenSource.CreateLinkedTokenSource(cancellation, genToken);
        var token = linked.Token;
        try
        {
            // Let newly realized viewport items issue their visible-priority requests first.
            await Task.Delay(120, token).ConfigureAwait(false);
            var tasks = new List<Task>(rows.Count);
            foreach (var row in rows)
            {
                if (token.IsCancellationRequested) break;
                if (row.Availability != "present" || (row.Kind != "image" && row.Kind != "book" && row.Kind != "archive" && row.Kind != "video")) continue;
                if (HasPng(expectedGen, row.Id, edge)) continue;
                tasks.Add(PrefetchOneAsync(row, edge, expectedGen, token));
            }
            if (tasks.Count > 0) await Task.WhenAll(tasks).ConfigureAwait(false);
        }
        catch (OperationCanceledException) { }
    }

    private async Task PrefetchOneAsync(MediaRow row, int edge, long expectedGen, CancellationToken token)
    {
        if (token.IsCancellationRequested || HasPng(expectedGen, row.Id, edge)) return;
        var key = (expectedGen, row.Id, edge);
        InflightFetch? sharedFetch;
        lock (cacheLock)
        {
            if (expectedGen != generation || cacheMap.ContainsKey(key) || pngMap.ContainsKey(key) || inflight.ContainsKey(key)) return;
            sharedFetch = RegisterInflightUnlocked(key, isPrefetch: true);
        }
        try
        {
            token.ThrowIfCancellationRequested();
            var png = await sharedFetch.Task.WaitAsync(token).ConfigureAwait(false);
            if (png is null || token.IsCancellationRequested) return;
            PutPng(expectedGen, row.Id, edge, png);
        }
        catch (OperationCanceledException) { }
        catch (Exception ex) when (ex is HttpRequestException or ObjectDisposedException or IOException)
        {
            // Best-effort speculative warm into PNG byte cache; UI decodes only on realization.
        }
        finally
        {
            ReleaseInflightWaiter(key, sharedFetch);
        }
    }
}
