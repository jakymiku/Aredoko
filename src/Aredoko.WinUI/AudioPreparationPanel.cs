using Aredoko.Core;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using System.Text.Json.Nodes;

namespace Aredoko_WinUI;

// Dialog-owned controls only. Jobs, scopes, persistence and model ownership stay
// in the backend; closing this panel stops observation, not a committed job.
internal sealed class AudioPreparationPanel : IDisposable
{
    private readonly AudioContentClient client;
    private readonly Func<JsonObject> conditions;
    private readonly TextBlock currentItem=new(){MaxLines=1,TextTrimming=TextTrimming.CharacterEllipsis,Visibility=Visibility.Collapsed};
    private readonly TextBlock status=new(){TextWrapping=TextWrapping.Wrap};
    private readonly Button start=new(){Content=AppText.L("AI検索データを作成", "Build AI Index"),IsEnabled=false};
    private readonly Button cancel=new(){Content=AppText.L("中止", "Cancel"),IsEnabled=false};
    private readonly ProgressBar progress=new(){Visibility=Visibility.Collapsed,IsIndeterminate=true};
    private readonly Image stateArt=VisualAssets.Sticker(64);
    private readonly DispatcherTimer timer=new(){Interval=TimeSpan.FromSeconds(1)};
    private readonly CancellationTokenSource lifetime=new();
    private AudioContentStatus? latest;
    private bool disposed,observing,activeObservation,command;
    private long version;
    private bool VideoAudio=>client.SourceKind=="video";
    private string Subject=>VideoAudio?AppText.L("動画の音", "Video Audio"):AppText.L("音声", "Audio");
    public Expander Content {get;}
    public FrameworkElement RootElement {get;}

    public AudioPreparationPanel(AudioContentClient client,Func<JsonObject> conditions,bool wrapInExpander=true)
    {
        this.client=client;this.conditions=conditions;
        var panel=new StackPanel{Spacing=8};
        var scopeDesc=new TextBlock{Text=VideoAudio?AppText.L("現在の範囲の動画（先頭音声）が対象 · 閉じても続行", "Videos in current scope (first audio track) · Continues if closed"):AppText.L("現在の範囲の音声が対象 · 閉じても続行", "Audio files in current scope · Continues if closed"),TextWrapping=TextWrapping.Wrap};
        ToolTipService.SetToolTip(scopeDesc,VideoAudio?AppText.L("作成後は「動画の音（AI）」で探せます（文字起こしは保存しません）。", "Search with Video Audio (AI) once built (no transcripts are stored)."):AppText.L("作成後は「音声（AI）」で探せます（文字起こしは保存しません）。", "Search with Audio Content (AI) once built (no transcripts are stored)."));
        panel.Children.Add(scopeDesc);
        var stateRow=new Grid{ColumnSpacing=12};
        stateRow.ColumnDefinitions.Add(new ColumnDefinition{Width=GridLength.Auto});
        stateRow.ColumnDefinitions.Add(new ColumnDefinition{Width=new GridLength(1,GridUnitType.Star)});
        var statusStack=new StackPanel{Spacing=6,VerticalAlignment=VerticalAlignment.Center};
        statusStack.Children.Add(currentItem);statusStack.Children.Add(status);statusStack.Children.Add(progress);
        Grid.SetColumn(statusStack,1);
        stateRow.Children.Add(stateArt);stateRow.Children.Add(statusStack);
        panel.Children.Add(stateRow);
        var actions=new FlowWrapPanel{HorizontalSpacing=8,VerticalSpacing=8};
        actions.Children.Add(start);actions.Children.Add(cancel);panel.Children.Add(actions);
        if(wrapInExpander)
        {
            Content=new Expander{Header=VideoAudio?AppText.L("動画の音", "Video Audio"):AppText.L("音声", "Audio"),Content=panel,HorizontalAlignment=HorizontalAlignment.Stretch,HorizontalContentAlignment=HorizontalAlignment.Stretch};
            RootElement=Content;
        }
        else
        {
            Content=new Expander{Header=VideoAudio?AppText.L("動画の音", "Video Audio"):AppText.L("音声", "Audio"),Content=new Border(),HorizontalAlignment=HorizontalAlignment.Stretch,HorizontalContentAlignment=HorizontalAlignment.Stretch};
            var card=new Border{Style=(Style)Application.Current.Resources["AredokoSurfaceStyle"],Child=new StackPanel{Spacing=8,Children={new TextBlock{Text=VideoAudio?AppText.L("動画の音", "Video Audio"):AppText.L("音声", "Audio"),Style=(Style)Application.Current.Resources["BodyStrongTextBlockStyle"]},panel}}};
            RootElement=card;
        }
        var automationPrefix=VideoAudio?"VideoAudioContent":"AudioContent";
        AutomationProperties.SetAutomationId(RootElement,automationPrefix+"Options");
        AutomationProperties.SetAutomationId(status,automationPrefix+"Status");
        AutomationProperties.SetAutomationId(currentItem,automationPrefix+"CurrentItem");
        AutomationProperties.SetAutomationId(progress,automationPrefix+"Progress");
        AutomationProperties.SetName(progress,AppText.L(Subject+"のAI検索データ作成の進捗", $"{Subject} AI indexing progress"));
        AutomationProperties.SetAutomationId(start,"Start"+automationPrefix);
        AutomationProperties.SetAutomationId(cancel,"Cancel"+automationPrefix);
        start.Content=AppText.L("AI検索データを作成", "Build AI Index");
        ToolTipService.SetToolTip(start,AppText.L($"作成済みの{Subject}は再利用します。残りがある場合はもう一度押すと続きへ進みます", $"Already indexed {Subject} items are reused. Click again to process remaining items."));
        ToolTipService.SetToolTip(cancel,AppText.L("完了分は保存済みです。処理中の対象のみ次回やり直します", "Completed items are saved. Only the active item will re-run next time."));
        if(wrapInExpander)
        {
            Content.Expanding+=async(_,_)=>{if(disposed)return;activeObservation=true;timer.Start();await RefreshAsync();};
            Content.SizeChanged+=(_,args)=>
            {
                if(!disposed&&Content.IsExpanded&&args.NewSize.Height>args.PreviousSize.Height)Content.StartBringIntoView();
            };
            Content.Collapsed+=(_,_)=>{activeObservation=false;timer.Stop();};
        }
        timer.Tick+=Tick;
        start.Click+=async(_,_)=>await CommandAsync(true);
        cancel.Click+=async(_,_)=>await CommandAsync(false);
        status.Text=wrapInExpander
            ? AppText.L($"展開すると{Subject}の準備状況を確認できます。", $"Expand to check {Subject} preparation status.")
            : AppText.L($"{Subject}の準備状況を確認しています…", $"Checking {Subject} preparation status…");
    }

    public async Task StartObservingAsync()
    {
        if(disposed)return;
        activeObservation=true;
        if(!timer.IsEnabled)timer.Start();
        await RefreshAsync();
    }
    public void StopObserving(){activeObservation=false;timer.Stop();}

    private async void Tick(object? sender,object e)=>await RefreshAsync();
    private void Apply(AudioContentStatus value)
    {
        if(disposed)return;
        latest=value;var own=value.SourceKind==client.SourceKind;
        currentItem.Text=own&&value.Busy?value.ItemProgress?.ItemTitle??"":"";
        currentItem.Visibility=string.IsNullOrEmpty(currentItem.Text)?Visibility.Collapsed:Visibility.Visible;
        if(currentItem.Visibility==Visibility.Visible)ToolTipService.SetToolTip(currentItem,currentItem.Text);
        status.Text=!own&&value.Supported&&value.Available
            ?value.Busy?value.Message+AppText.L("\nこの対象の索引は、現在の準備が終わってから作成できます。", "\nIndexing for this target can start after the active build finishes."):AppText.L($"{Subject}の索引を作成できます。準備済みの対象は再利用します。", $"Ready to index {Subject}. Already prepared items are reused.")
            :value.Message;
        start.Content=own&&value.RemainingCandidates>0?AppText.L($"続きから作成（残り {value.RemainingCandidates:N0}件）", $"Continue ({value.RemainingCandidates:N0} left)"):AppText.L("AI検索データを作成", "Build AI Index");
        start.IsEnabled=!command&&value.Supported&&value.Available&&!value.Busy;
        cancel.IsEnabled=!command&&own&&value.Busy&&value.State!="cancelling";
        progress.Visibility=value.Busy?Visibility.Visible:Visibility.Collapsed;
        var current=own&&value.State=="running"?value.ItemProgress:null;
        progress.IsIndeterminate=!own||value.State!="running"||value.Target==0||current is {TotalMs:null};
        progress.Maximum=current?.TotalMs is int total?Math.Max(1,total):Math.Max(1,value.Target);
        progress.Value=current is {TotalMs:not null} tracked?tracked.PreparedMs:value.Processed;
        AutomationProperties.SetName(progress,current is null?AppText.L(Subject+"の索引作成の進捗", $"{Subject} indexing progress"):AppText.L("現在の"+Subject+"の解析進捗。解析済み時刻で、保存前です。", $"Current {Subject} analysis progress (unsaved position)."));
        VisualAssets.State(stateArt,!own?null:value.Busy?"indexing":value.State=="failed"?"error":(value.State=="complete"||(value.Target>0&&value.RemainingCandidates==0))?"completed":null);
        if(value.Busy&&activeObservation){if(!timer.IsEnabled)timer.Start();}
        else if(timer.IsEnabled)timer.Stop();
    }
    private async Task RefreshAsync()
    {
        if(disposed||observing||command)return;
        observing=true;var expected=version;
        try
        {
            var value=await client.StatusAsync(lifetime.Token);
            if(!disposed&&expected==version)Apply(value);
        }
        catch(OperationCanceledException)when(disposed){}
        catch(Exception ex){if(!disposed&&expected==version)status.Text=AppText.L(Subject+"の準備状況を確認できません。", $"Unable to check {Subject} status. ")+ex.Message;}
        finally{observing=false;}
    }
    private async Task CommandAsync(bool begin)
    {
        if(disposed||command)return;
        command=true;version++;start.IsEnabled=false;cancel.IsEnabled=false;
        try
        {
            var value=begin?await client.StartAsync(conditions(),lifetime.Token):await client.CancelAsync(lifetime.Token);
            if(!disposed){latest=value;status.Text=value.Message;}
        }
        catch(OperationCanceledException)when(disposed){}
        catch(Exception ex){if(!disposed)status.Text=AppText.L(Subject+"の準備を開始・中断できません。", $"Unable to start or cancel {Subject} indexing. ")+ex.Message;}
        finally
        {
            command=false;
            if(!disposed&&latest is not null)
            {
                var message=status.Text;Apply(latest);status.Text=message;
            }
        }
    }
    public void Dispose()
    {
        if(disposed)return;
        disposed=true;activeObservation=false;version++;timer.Stop();timer.Tick-=Tick;lifetime.Cancel();lifetime.Dispose();
    }
}
