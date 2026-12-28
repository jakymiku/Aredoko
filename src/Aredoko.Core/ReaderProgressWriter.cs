namespace Aredoko.Core;

// One in-flight save and one latest pending visible page. Close waits for both.
public sealed class ReaderProgressWriter(Func<ArchiveManifest,ReaderProgress,Task> save)
{
    private sealed record Pending(ArchiveManifest Book,ReaderProgress Progress,long Version);
    private readonly object sync=new();
    private Pending? pending;
    private Task drain=Task.CompletedTask;
    private bool running;
    private long version;
    private Exception? lastError;
    public Exception? LastError {get{lock(sync)return lastError;}}
    public event Action<Exception?>? StateChanged;
    public bool HasPending {get{lock(sync)return running;}}
    public void Queue(ArchiveManifest book,int page,ReaderDisplayMode mode)
    {
        book.Validate();var progress=new ReaderProgress(book.Revision,page,mode);progress.Validate();
        if(page>=book.PageCount)throw new ArgumentOutOfRangeException(nameof(page));
        TaskCompletionSource? completion=null;
        lock(sync)
        {
            pending=new(book,progress,++version);
            if(!running)
            {
                running=true;
                completion=new(TaskCreationOptions.RunContinuationsAsynchronously);
                drain=completion.Task;
            }
        }
        if(completion is not null)_ = DrainAsync(completion);
    }
    public Task FlushAsync(){lock(sync)return drain;}
    private async Task DrainAsync(TaskCompletionSource completion)
    {
        try
        {
            while(true)
            {
                Pending current;
                lock(sync)
                {
                    if(pending is null){running=false;break;}
                    current=pending;pending=null;
                }
                Exception? error=null;
                try{await save(current.Book,current.Progress);}
                catch(Exception ex){error=ex;}
                bool notify;
                lock(sync){notify=current.Version==version;if(notify)lastError=error;}
                if(notify)StateChanged?.Invoke(error);
            }
            completion.TrySetResult();
        }
        catch(Exception ex)
        {
            lock(sync){running=false;}
            completion.TrySetException(ex);
        }
    }
}
