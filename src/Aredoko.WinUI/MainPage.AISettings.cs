using Aredoko.Core;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using System.Text;
using System.Text.Json.Nodes;

namespace Aredoko_WinUI;

public sealed partial class MainPage
{
    private bool inlineAiBuilt;
    private string inlineAiLanguage="";
    private Microsoft.UI.Dispatching.DispatcherQueueTimer? inlineAiTimer;
    private CancellationTokenSource? inlineAiCts;
    private AIScopeEditor? inlineScopeEditor;
    private AudioPreparationPanel? inlineAudioPrep, inlineVideoAudioPrep;
    private VideoPreparationPanel? inlineVideoPrep;

    private Border? inlineModelCard, inlineResourceCard, inlineScopeCard, inlineSkipCard, inlineJobsCard;
    private Grid? inlineTopGrid, inlineMediaGrid;
    private ComboBox? inlineModelChoice, inlineModeChoice, inlineIdleChoice, inlinePauseChoice, inlineSkipReasonFilter;
    private Button? inlineModelApply, inlineSaveResource, inlineStartBtn, inlineCancelBtn, inlinePlanContBtn, inlineStartContBtn;
    private Button? inlineResumeBooks, inlineResumeChunks, inlineResumeCont, inlineReleaseBtn;
    private TextBlock? inlineModelCaps, inlineModelWarning, inlineModelFeedback, inlineAutoTuneSummary, inlineResourceResult, inlineReleaseResult;
    private TextBlock? inlineJobStatus, inlineScopePagesSummary, inlineScopeUnsavedNotice, inlineContinuationText, inlineSkipSummaryText;
    private Expander? inlineStatusDetailExpander;
    private TextBlock? inlineStatusDetailText;
    private TextBox? inlineSkipListBox;

    private string inlineSavedProfile="default";
    private string inlineSavedResourceMode="normal";
    private int inlineSavedIdleSeconds=0, inlineSavedPauseMs=0;
    private bool inlineResourceLoaded=false, inlineFetchingProfiles=false, inlineSavingProfile=false, inlineSavingResource=false;
    private bool inlineAvailableForIndex=false, inlineIndexRunning=false, inlineStarting=false, inlinePlanningCont=false, inlineReleasing=false, inlinePolling=false, inlineSkipPopulating=false;
    private string? inlineOwnedPageJob, inlineOwnedContJob, inlineActiveProfile;
    private IndexContinuationPlan? inlineContPlan;
    private IndexContinuationStatus? inlineResumableCont;
    private PageBatchStatus? inlineResumableBooks;
    private PageChunkStatus? inlineResumableChunks;
    private readonly Dictionary<string,string> inlineProfileWarnings=new(), inlineProfileLabels=new(), inlineProfileCaps=new();
    private int inlineRefreshGen=0;
    private JsonNode? lastSkipReportData;

    private bool HasUnsavedInlineAISettingsChanges()
    {
        if(!inlineAiBuilt)return false;
        var modelDirty=inlineModelApply?.IsEnabled==true;
        var resDirty=inlineResourceLoaded&&((inlineModeChoice?.SelectedItem as ComboBoxItem)?.Tag as string!=inlineSavedResourceMode
            ||(inlineIdleChoice?.SelectedItem as ComboBoxItem)?.Tag as int?!=inlineSavedIdleSeconds
            ||(inlinePauseChoice?.SelectedItem as ComboBoxItem)?.Tag as int?!=inlineSavedPauseMs);
        var scopeDirty=inlineScopeEditor?.HasUnsavedChanges==true;
        return modelDirty||resDirty||scopeDirty;
    }

    private void DisposeInlineAISettings()
    {
        inlineAiTimer?.Stop();
        inlineAiCts?.Cancel();
        inlineAiCts?.Dispose();
        inlineAiCts=null;
        inlineScopeEditor?.Dispose();
        inlineScopeEditor=null;
        inlineAudioPrep?.Dispose();
        inlineAudioPrep=null;
        inlineVideoPrep?.Dispose();
        inlineVideoPrep=null;
        inlineVideoAudioPrep?.Dispose();
        inlineVideoAudioPrep=null;
        inlineAiBuilt=false;
        inlineTopGrid=null;
        inlineMediaGrid=null;
        lastSettingsAiTopStacked=null;
        lastSettingsAiMediaStacked=null;
        if(SettingsAIDetailsHost is not null)SettingsAIDetailsHost.Children.Clear();
    }

    private void DeactivateInlineAISettings()
    {
        inlineAiTimer?.Stop();
        inlineAiCts?.Cancel();
        inlineAudioPrep?.StopObserving();
        inlineVideoPrep?.StopObserving();
        inlineVideoAudioPrep?.StopObserving();
    }

    private void EnsureInlineAISettingsBuilt()
    {
        if(SettingsAIDetailsHost is null)return;
        if(inlineAiBuilt&&inlineAiLanguage==AppText.CurrentLanguage)return;
        DisposeInlineAISettings();
        inlineAiBuilt=true;
        inlineAiLanguage=AppText.CurrentLanguage;
        inlineResourceLoaded=false;

        Border MakeCard(string heading,params UIElement[] items)
        {
            var stack=new StackPanel{Spacing=8};
            stack.Children.Add(new TextBlock{Text=heading,Style=(Style)Application.Current.Resources["SubtitleTextBlockStyle"]});
            foreach(var item in items)stack.Children.Add(item);
            return new Border{Style=(Style)Application.Current.Resources["AredokoSurfaceStyle"],Child=stack};
        }

        // 1. Model & Setup + Speed & Memory (2-column grid)
        var explanation=new TextBlock{Text=AppText.L("モデル・保存先の変更は再起動後に反映されます。","Model and folder changes take effect after restarting."),TextWrapping=TextWrapping.Wrap,Style=(Style)Resources["MediaMetadataStyle"]};
        var downloadBtn=new Button{Content=AppText.L("モデルをダウンロード","Download models"),Style=(Style)Resources["AccentButtonStyle"]};
        AutomationProperties.SetAutomationId(downloadBtn,"AIModelDownloadOpen");
        var envBtn=new Button{Content=AppText.L("手元のファイルを使う","Use local files")};
        AutomationProperties.SetAutomationId(envBtn,"AIEnvironmentOpen");
        var setupRow=new FlowWrapPanel{HorizontalSpacing=8,VerticalSpacing=8,Children={downloadBtn,envBtn}};
        inlineModelChoice=new ComboBox{Header=AppText.L("使用するモデル","Model to use"),HorizontalAlignment=HorizontalAlignment.Stretch};
        AutomationProperties.SetAutomationId(inlineModelChoice,"AIProfileChoice");
        inlineModelCaps=new TextBlock{TextWrapping=TextWrapping.Wrap,Style=(Style)Resources["MediaMetadataStyle"]};
        AutomationProperties.SetAutomationId(inlineModelCaps,"AIProfileCapabilities");
        inlineModelWarning=new TextBlock{TextWrapping=TextWrapping.Wrap};
        AutomationProperties.SetAutomationId(inlineModelWarning,"AIProfileWarning");
        inlineModelApply=new Button{Content=AppText.L("保存","Save"),IsEnabled=false};
        AutomationProperties.SetAutomationId(inlineModelApply,"AIProfileApply");
        inlineModelFeedback=new TextBlock{TextWrapping=TextWrapping.Wrap,Style=(Style)Resources["MediaMetadataStyle"]};
        AutomationProperties.SetAutomationId(inlineModelFeedback,"AIProfileFeedback");

        void UpdateProfileUi()
        {
            if(inlineModelChoice?.SelectedItem is not ComboBoxItem sel||sel.Tag is not string id)
            {
                if(inlineModelCaps is not null)inlineModelCaps.Text="";
                if(inlineModelApply is not null)inlineModelApply.IsEnabled=false;
                return;
            }
            if(inlineModelCaps is not null)inlineModelCaps.Text=inlineProfileCaps.GetValueOrDefault(id,"");
            if(inlineModelWarning is not null)inlineModelWarning.Text=inlineProfileWarnings.GetValueOrDefault(id,"");
            if(inlineModelApply is not null)inlineModelApply.IsEnabled=!inlineFetchingProfiles&&!inlineSavingProfile&&id!=inlineSavedProfile&&sel.IsEnabled;
        }
        inlineModelChoice.SelectionChanged+=(_,_)=>UpdateProfileUi();
        inlineModelApply.Click+=async(_,_)=>{
            if(inlineSavingProfile||inlineModelChoice.SelectedItem is not ComboBoxItem item||item.Tag is not string id)return;
            inlineSavingProfile=true;inlineModelApply.IsEnabled=false;inlineModelChoice.IsEnabled=false;
            try
            {
                await api.PostAsync("api/library/ai/profile",new JsonObject{{"id",id}});
                resultsNeedRefresh=true;
                await RefreshInlineProfilesAsync();
            }
            catch(Exception ex){if(inlineModelFeedback is not null)inlineModelFeedback.Text=AppText.L("設定を保存できません: ","Could not save settings: ")+AppText.TranslateBackend(ex.Message);}
            finally{inlineSavingProfile=false;inlineModelChoice.IsEnabled=true;UpdateProfileUi();}
        };
        downloadBtn.Click+=async(_,_)=>{await OpenAIDownloadDialogAsync();if(!disposed&&settingsHubOpen)await RefreshInlineAISettingsAsync();};
        envBtn.Click+=async(_,_)=>{await OpenAIEnvironmentDialogAsync();if(!disposed&&settingsHubOpen)await RefreshInlineAISettingsAsync();};
        inlineModelCard=MakeCard(AppText.L("モデルとセットアップ","Models & Setup"),setupRow,explanation,inlineModelChoice,inlineModelCaps,inlineModelWarning,inlineModelApply,inlineModelFeedback);

        inlineReleaseBtn=new Button{Content=AppText.L("メモリを解放","Release memory"),IsEnabled=false};
        AutomationProperties.SetAutomationId(inlineReleaseBtn,"AIRelease");
        inlineReleaseResult=new TextBlock{TextWrapping=TextWrapping.Wrap,Style=(Style)Resources["MediaMetadataStyle"]};
        AutomationProperties.SetAutomationId(inlineReleaseResult,"AIReleaseResult");
        inlineModeChoice=new ComboBox{Header=AppText.L("索引作成の速度モード","Indexing speed mode"),HorizontalAlignment=HorizontalAlignment.Stretch};
        AutomationProperties.SetAutomationId(inlineModeChoice,"AIIndexMode");
        inlineAutoTuneSummary=new TextBlock{Text=AppText.L("初回索引時にGPU性能を自動計測し、最適なバッチサイズに調整します。","Automatically benchmarks your GPU on first batch indexing to tune batch size."),TextWrapping=TextWrapping.Wrap,Style=(Style)Resources["MediaMetadataStyle"]};
        AutomationProperties.SetAutomationId(inlineAutoTuneSummary,"AIAutoTuneSummary");
        inlineIdleChoice=new ComboBox{Header=AppText.L("未使用時の自動解放","Auto-unload when idle"),HorizontalAlignment=HorizontalAlignment.Stretch};
        AutomationProperties.SetAutomationId(inlineIdleChoice,"AIIdleRelease");
        inlinePauseChoice=new ComboBox{Header=AppText.L("作成中の休止（負荷軽減）","Pause between items (reduce load)"),HorizontalAlignment=HorizontalAlignment.Stretch};
        AutomationProperties.SetAutomationId(inlinePauseChoice,"AIIndexPause");
        inlineSaveResource=new Button{Content=AppText.L("保存","Save")};
        AutomationProperties.SetAutomationId(inlineSaveResource,"AISaveResource");
        ToolTipService.SetToolTip(inlineSaveResource,AppText.L("保存後すぐ適用されます（GPU使用率やゲームFPSの上限は保証しません）","Applies right away after saving (does not cap GPU usage or game FPS)."));
        inlineResourceResult=new TextBlock{TextWrapping=TextWrapping.Wrap,Style=(Style)Resources["MediaMetadataStyle"]};
        AutomationProperties.SetAutomationId(inlineResourceResult,"AIResourceStatus");
        void AddOpt(ComboBox box,object tag,string label)
        {
            var opt=new ComboBoxItem{Content=label,Tag=tag};
            AutomationProperties.SetAutomationId(opt,$"{AutomationProperties.GetAutomationId(box)}_{tag}");
            box.Items.Add(opt);
        }
        AddOpt(inlineModeChoice,"normal",AppText.L("普段使い（省負荷・バランス）","Everyday (balanced, lower load)"));
        AddOpt(inlineModeChoice,"turbo",AppText.L("ターボ（一括作成向け・最大速度）","Turbo (max throughput for bulk indexing)"));
        foreach(var s in new[]{0,60,300,900})AddOpt(inlineIdleChoice,s,s==0?AppText.L("使わない","Off"):s<60?AppText.L($"{s}秒",$"{s}s"):AppText.L($"{s/60}分",$"{s/60}m"));
        foreach(var ms in new[]{0,50,200,500,1000})AddOpt(inlinePauseChoice,ms,ms==0?AppText.L("待機なし","None"):$"{ms}ms");
        inlineReleaseBtn.Click+=async(_,_)=>{
            inlineReleasing=true;inlineReleaseBtn.IsEnabled=false;
            try
            {
                var res=await api.PostAsync("api/library/ai/release",new JsonObject());
                inlineReleaseResult.Text=res["released"]?.GetValue<bool>()==true?AppText.L("解放しました。次の検索でモデルを準備します。","Released. The model will load again on the next search."):AppText.L("AIは既にメモリから解放されています。","AI is already unloaded from memory.");
            }
            catch(Exception ex){inlineReleaseResult.Text=AppText.L("解放できません: ","Could not release: ")+AppText.TranslateBackend(ex.Message);}
            finally{inlineReleasing=false;await RefreshInlineStatusAsync(force:true);}
        };
        inlineSaveResource.Click+=async(_,_)=>{
            if(inlineSavingResource||inlineIdleChoice.SelectedItem is not ComboBoxItem idle||idle.Tag is not int idleVal||
               inlinePauseChoice.SelectedItem is not ComboBoxItem pause||pause.Tag is not int pauseVal)return;
            var modeVal=(inlineModeChoice.SelectedItem as ComboBoxItem)?.Tag as string??"normal";
            inlineSavingResource=true;inlineSaveResource.IsEnabled=false;inlineModeChoice.IsEnabled=false;inlineIdleChoice.IsEnabled=false;inlinePauseChoice.IsEnabled=false;
            try
            {
                await api.PostAsync("api/library/ai/resource",new JsonObject{{"idle_release_seconds",idleVal},{"index_pause_ms",pauseVal},{"index_mode",modeVal}});
                inlineSavedResourceMode=modeVal;inlineSavedIdleSeconds=idleVal;inlineSavedPauseMs=pauseVal;inlineResourceLoaded=true;
                inlineResourceResult.Text=AppText.L("✓ 保存しました（次のバッチ／待機時間から有効）","✓ Saved (takes effect on next batch/idle step)");
            }
            catch(Exception ex){inlineResourceResult.Text=AppText.L("保存できません: ","Could not save: ")+AppText.TranslateBackend(ex.Message);}
            finally{inlineSavingResource=false;inlineSaveResource.IsEnabled=true;inlineModeChoice.IsEnabled=true;inlineIdleChoice.IsEnabled=true;inlinePauseChoice.IsEnabled=true;}
        };
        var releaseRow=new FlowWrapPanel{HorizontalSpacing=8,VerticalSpacing=8,Children={inlineReleaseBtn,inlineSaveResource}};
        inlineResourceCard=MakeCard(AppText.L("メモリと速度設定","Memory & Speed Settings"),inlineModeChoice,inlineAutoTuneSummary,inlineIdleChoice,inlinePauseChoice,releaseRow,inlineReleaseResult,inlineResourceResult);

        inlineTopGrid=new Grid{ColumnSpacing=12,RowSpacing=12};
        inlineTopGrid.RowDefinitions.Add(new RowDefinition{Height=GridLength.Auto});
        inlineTopGrid.RowDefinitions.Add(new RowDefinition{Height=GridLength.Auto});
        inlineTopGrid.ColumnDefinitions.Add(new ColumnDefinition{Width=new GridLength(1,GridUnitType.Star)});
        inlineTopGrid.ColumnDefinitions.Add(new ColumnDefinition{Width=new GridLength(1,GridUnitType.Star)});
        Grid.SetColumn(inlineModelCard,0);Grid.SetColumn(inlineResourceCard,1);
        inlineTopGrid.Children.Add(inlineModelCard);inlineTopGrid.Children.Add(inlineResourceCard);
        SettingsAIDetailsHost.Children.Add(inlineTopGrid);

        // 2. Scope Card (OPEN by default, 2 columns)
        inlineScopePagesSummary=new TextBlock{TextWrapping=TextWrapping.Wrap,Style=(Style)Resources["MediaMetadataStyle"]};
        AutomationProperties.SetAutomationId(inlineScopePagesSummary,"AIScopePagesSummary");
        inlineScopeUnsavedNotice=new TextBlock{TextWrapping=TextWrapping.Wrap,Visibility=Visibility.Collapsed,Style=(Style)Resources["MediaMetadataStyle"]};
        AutomationProperties.SetAutomationId(inlineScopeUnsavedNotice,"AIScopeUnsavedNotice");
        void UpdateScopePagesSummary()=>inlineScopePagesSummary.Text=AppText.L("CBZ・本の対象: ","CBZ & book pages: ")+(aiScope?["book_pages"]?.GetValue<string>()=="all_pages"?AppText.L("内部のすべての画像を含む","Include all inner pages"):AppText.L("表紙のみ","Covers only"));
        inlineScopeEditor=new AIScopeEditor(api,value=>{
            if(!JsonNode.DeepEquals(aiScope,value))
            {
                resultsNeedRefresh=true;
                _ = LoadSettingsStatusAsync();
            }
            aiScope=value;
            aiScopeError=AppText.L("AI検索の対象範囲を選び直して保存してください。","Please re-select and save your AI search scope.");
            UpdateScopePagesSummary();
        },wrapInExpander:false);
        void UpdateInlineButtons()
        {
            if(inlineStartBtn is null||inlinePlanContBtn is null||inlineStartContBtn is null||inlineResumeBooks is null||inlineResumeChunks is null||inlineResumeCont is null||inlineScopeEditor is null)return;
            inlineStartBtn.IsEnabled=inlineAvailableForIndex&&!inlineIndexRunning&&!inlineStarting&&!inlinePlanningCont&&inlineScopeEditor.Ready;
            inlinePlanContBtn.IsEnabled=inlineAvailableForIndex&&!inlineIndexRunning&&!inlineStarting&&!inlinePlanningCont&&inlineScopeEditor.Ready&&aiScope is not null;
            inlineStartContBtn.IsEnabled=inlineAvailableForIndex&&!inlineIndexRunning&&!inlineStarting&&!inlinePlanningCont&&inlineContPlan?.CanStart==true&&inlineContPlan?.Profile==inlineActiveProfile&&aiScope is not null;
            inlineResumeBooks.IsEnabled=inlineStartBtn.IsEnabled&&inlineResumableBooks?.CanResume==true;
            inlineResumeChunks.IsEnabled=inlineStartBtn.IsEnabled&&inlineResumableChunks?.CanResume==true&&aiScope is not null&&inlineResumableChunks.MatchesScope(aiScope);
            inlineResumeCont.IsEnabled=inlineStartBtn.IsEnabled&&inlineResumableCont?.CanResume==true&&aiScope is not null&&inlineResumableCont.MatchesScope(aiScope);
            if(inlineScopeUnsavedNotice is not null)
            {
                inlineScopeUnsavedNotice.Visibility=inlineScopeEditor.HasUnsavedChanges?Visibility.Visible:Visibility.Collapsed;
                if(inlineScopeEditor.HasUnsavedChanges)
                {
                    inlineScopeUnsavedNotice.Text=inlineScopeEditor.JobBusy
                        ? AppText.L("⚠ 対象範囲に未保存の変更があります（AI作成中は保存できません）。","⚠ Unsaved scope changes (cannot save while AI indexing is running).")
                        : inlineScopeEditor.CanSave
                        ? AppText.L("⚠ 対象範囲に未保存の変更があります。「対象範囲」内の「保存」を押してください。","⚠ Unsaved scope changes. Click Save inside \"AI Search Scope\".")
                        : AppText.L("⚠ 対象範囲に未保存の変更があります。「件数を確認」のあと「保存」を押してください。","⚠ Unsaved scope changes. Click Check Counts, then Save.");
                }
            }
        }
        inlineScopeEditor.ScopeEdited+=()=>{inlineContPlan=null;if(inlineContinuationText is not null){inlineContinuationText.Text="";inlineContinuationText.Visibility=Visibility.Collapsed;}if(inlineStartContBtn is not null)inlineStartContBtn.Visibility=Visibility.Collapsed;};
        inlineScopeEditor.StateChanged+=UpdateInlineButtons;
        UpdateScopePagesSummary();
        inlineScopeCard=MakeCard(AppText.L("AI検索の対象範囲","AI Search Scope"),inlineScopeEditor.RootElement);
        SettingsAIDetailsHost.Children.Add(inlineScopeCard);

        // 3. Skip Details Card (OPEN by default)
        inlineSkipSummaryText=new TextBlock{Text=AppText.L("確認中…","Checking…"),TextWrapping=TextWrapping.Wrap,Style=(Style)Resources["MediaMetadataStyle"]};
        inlineSkipReasonFilter=new ComboBox{MinWidth=200};
        AutomationProperties.SetAutomationId(inlineSkipReasonFilter,"AISkipReasonFilter");
        var refreshSkipBtn=new Button{Content=AppText.L("更新","Refresh")};
        AutomationProperties.SetAutomationId(refreshSkipBtn,"BtnRefreshSkipped");
        var retrySkipBtn=new Button{Content=AppText.L("スキップ分を再試行","Retry skipped items")};
        AutomationProperties.SetAutomationId(retrySkipBtn,"BtnRetrySkipped");
        var copySkipBtn=new Button{Content=AppText.L("一覧をコピー","Copy list")};
        AutomationProperties.SetAutomationId(copySkipBtn,"BtnCopySkipped");
        var openAiLogBtn=new Button{Content=AppText.L("AIログを見る","View AI log")};
        AutomationProperties.SetAutomationId(openAiLogBtn,"BtnOpenAILog");
        var skipToolbar=new FlowWrapPanel{HorizontalSpacing=8,VerticalSpacing=8,Children={inlineSkipReasonFilter,refreshSkipBtn,retrySkipBtn,copySkipBtn,openAiLogBtn}};
        inlineSkipListBox=new TextBox
        {
            IsReadOnly=true,AcceptsReturn=true,TextWrapping=TextWrapping.NoWrap,Height=220,
            FontFamily=new Microsoft.UI.Xaml.Media.FontFamily("Consolas, Cascadia Code, monospace")
        };
        ScrollViewer.SetVerticalScrollBarVisibility(inlineSkipListBox,ScrollBarVisibility.Auto);
        ScrollViewer.SetHorizontalScrollBarVisibility(inlineSkipListBox,ScrollBarVisibility.Auto);
        AutomationProperties.SetAutomationId(inlineSkipListBox,"AISkipListBox");
        inlineSkipReasonFilter.SelectionChanged+=async(_,__)=>{if(!inlineAiBuilt||inlineSkipPopulating||disposed)return;var rc=(inlineSkipReasonFilter.SelectedItem as ComboBoxItem)?.Tag as string??"";await RefreshSkippedReportAsync(rc);};
        refreshSkipBtn.Click+=async(_,__)=>{var rc=(inlineSkipReasonFilter.SelectedItem as ComboBoxItem)?.Tag as string??"";await RefreshSkippedReportAsync(rc);};
        retrySkipBtn.Click+=async(_,__)=>await RetrySkippedItemsAsync((inlineSkipReasonFilter.SelectedItem as ComboBoxItem)?.Tag as string??"");
        copySkipBtn.Click+=(_,__)=>{
            if(string.IsNullOrEmpty(inlineSkipListBox.Text))return;
            var pkg=new Windows.ApplicationModel.DataTransfer.DataPackage();
            pkg.SetText(DiagnosticsReport.RedactText(inlineSkipListBox.Text));
            Windows.ApplicationModel.DataTransfer.Clipboard.SetContent(pkg);
            SettingsInstantStatus.Text=AppText.L("✓ スキップ一覧をコピーしました（パスのユーザー名等はマスク済み）","✓ Copied skip list to clipboard (user paths redacted)");
        };
        openAiLogBtn.Click+=(_,__)=>{SetSettingsCategory("maintenance");_ = LoadLogViewerAsync("ai-index.log");};
        inlineSkipCard=MakeCard(AppText.L("スキップされた作品・理由","Skipped Items & Reasons"),inlineSkipSummaryText,skipToolbar,inlineSkipListBox);
        AutomationProperties.SetAutomationId(inlineSkipCard,"AISkipReportCard");
        SettingsAIDetailsHost.Children.Add(inlineSkipCard);

        // 4. Jobs + Audio / Video Preparation Cards (OPEN by default, 3 columns)
        inlineJobStatus=new TextBlock{TextWrapping=TextWrapping.Wrap};
        AutomationProperties.SetAutomationId(inlineJobStatus,"AIStatus");
        inlineStatusDetailText=new TextBlock{TextWrapping=TextWrapping.Wrap,IsTextSelectionEnabled=true,Style=(Style)Resources["MediaMetadataStyle"]};
        inlineStatusDetailExpander=new Expander{Header=AppText.L("詳細情報","Details"),Content=inlineStatusDetailText,Visibility=Visibility.Collapsed,HorizontalAlignment=HorizontalAlignment.Stretch};
        AutomationProperties.SetAutomationId(inlineStatusDetailExpander,"AIIndexErrorDetails");
        inlineContinuationText=new TextBlock{TextWrapping=TextWrapping.Wrap,Visibility=Visibility.Collapsed};
        AutomationProperties.SetAutomationId(inlineContinuationText,"AIContinuationSummary");
        inlineStartBtn=new Button{Content=AppText.L("AI検索データを作成","Build AI search index"),Style=(Style)Resources["AccentButtonStyle"],IsEnabled=false};
        AutomationProperties.SetAutomationId(inlineStartBtn,"StartAIIndex");
        inlineCancelBtn=new Button{Content=AppText.L("中止","Cancel"),IsEnabled=false};
        AutomationProperties.SetAutomationId(inlineCancelBtn,"CancelAIIndex");
        inlinePlanContBtn=new Button{Content=AppText.L("未作成の対象を確認","Check unindexed items"),IsEnabled=false};
        AutomationProperties.SetAutomationId(inlinePlanContBtn,"PlanAIContinuation");
        inlineStartContBtn=new Button{Content=AppText.L("続きから作成","Continue indexing"),Visibility=Visibility.Collapsed,IsEnabled=false};
        AutomationProperties.SetAutomationId(inlineStartContBtn,"StartAIContinuation");
        inlineResumeCont=new Button{Content=AppText.L("前回の続きから作成","Resume previous continuation"),Visibility=Visibility.Collapsed};
        AutomationProperties.SetAutomationId(inlineResumeCont,"ResumeAIContinuation");
        inlineResumeBooks=new Button{Content=AppText.L("前回の本の追加を再開","Resume previous book batch"),Visibility=Visibility.Collapsed};
        AutomationProperties.SetAutomationId(inlineResumeBooks,"ResumeBookBatch");
        inlineResumeChunks=new Button{Content=AppText.L("前回のページ追加を再開","Resume previous page batch"),Visibility=Visibility.Collapsed};
        AutomationProperties.SetAutomationId(inlineResumeChunks,"ResumeBookChunks");

        inlineStartBtn.Click+=async(_,_)=>{
            if(!inlineStartBtn.IsEnabled||aiScope is null)return;
            inlineStarting=true;UpdateInlineButtons();
            try{await api.PostAsync("api/library/ai/index",AIScopeRequests.Scoped(aiScope));resultsNeedRefresh=true;await RefreshInlineStatusAsync(force:true);}
            catch(Exception ex){inlineJobStatus.Text=AppText.TranslateBackend(ex.Message);}
            finally{inlineStarting=false;UpdateInlineButtons();}
        };
        inlinePlanContBtn.Click+=async(_,_)=>{
            if(!inlinePlanContBtn.IsEnabled||aiScope is null||inlineActiveProfile is null)return;
            inlinePlanningCont=true;UpdateInlineButtons();
            try
            {
                var plan=await api.Continuation.PlanAsync(aiScope,inlineActiveProfile);
                inlineContPlan=plan;
                inlineContinuationText.Text=plan.DetailSummary+(plan.CanStart?"\n"+plan.Summary:AppText.L("\n追加する未準備アイテムはありません。","\nNo remaining unindexed items."));
                inlineContinuationText.Visibility=Visibility.Visible;
                if(plan.CanStart){inlineStartContBtn.Content=AppText.L($"続きから作成（残り {plan.SelectedTotal:N0}件）",$"Continue indexing ({plan.SelectedTotal:N0} left)");inlineStartContBtn.Visibility=Visibility.Visible;}
                else inlineStartContBtn.Visibility=Visibility.Collapsed;
            }
            catch(Exception ex){inlineContinuationText.Text=AppText.L("計画を作成できません: ","Could not build plan: ")+AppText.TranslateBackend(ex.Message);inlineContinuationText.Visibility=Visibility.Visible;inlineContPlan=null;inlineStartContBtn.Visibility=Visibility.Collapsed;}
            finally{inlinePlanningCont=false;UpdateInlineButtons();}
        };
        inlineStartContBtn.Click+=async(_,_)=>{
            if(!inlineStartContBtn.IsEnabled||inlineContPlan is null||aiScope is null)return;
            inlineStarting=true;UpdateInlineButtons();
            try{var s=await api.Continuation.StartAsync(inlineContPlan);resultsNeedRefresh=true;inlineOwnedContJob=s.JobId;inlineContPlan=null;inlineStartContBtn.Visibility=Visibility.Collapsed;inlineContinuationText.Visibility=Visibility.Collapsed;await RefreshInlineStatusAsync(force:true);}
            catch(Exception ex){inlineJobStatus.Text=ex.Message;}
            finally{inlineStarting=false;UpdateInlineButtons();}
        };
        inlineResumeBooks.Click+=async(_,_)=>{
            if(!inlineResumeBooks.IsEnabled||inlineResumableBooks is null||aiScope is null)return;
            inlineStarting=true;UpdateInlineButtons();
            try{await api.PageEvidences.ResumeBatchAsync(inlineResumableBooks.JobId,aiScope,inlineResumableBooks.Profile);resultsNeedRefresh=true;await RefreshInlineStatusAsync(force:true);}
            catch(Exception ex){inlineJobStatus.Text=ex.Message;}
            finally{inlineStarting=false;UpdateInlineButtons();}
        };
        inlineResumeChunks.Click+=async(_,_)=>{
            if(!inlineResumeChunks.IsEnabled||inlineResumableChunks is null||aiScope is null)return;
            inlineStarting=true;UpdateInlineButtons();
            try{await api.PageEvidences.ResumeChunksAsync(inlineResumableChunks,aiScope);resultsNeedRefresh=true;await RefreshInlineStatusAsync(force:true);}
            catch(Exception ex){inlineJobStatus.Text=ex.Message;}
            finally{inlineStarting=false;UpdateInlineButtons();}
        };
        inlineResumeCont.Click+=async(_,_)=>{
            if(!inlineResumeCont.IsEnabled||inlineResumableCont is null||aiScope is null)return;
            inlineStarting=true;UpdateInlineButtons();
            try{var r=await api.Continuation.ResumeAsync(inlineResumableCont,aiScope);resultsNeedRefresh=true;inlineOwnedContJob=r.JobId;await RefreshInlineStatusAsync(force:true);}
            catch(Exception ex){inlineJobStatus.Text=ex.Message;}
            finally{inlineStarting=false;UpdateInlineButtons();}
        };
        inlineCancelBtn.Click+=async(_,_)=>{
            inlineCancelBtn.IsEnabled=false;
            try
            {
                if(inlineOwnedPageJob is not null)await api.PostAsync("api/library/ai/pages/cancel",new JsonObject{{"job_id",inlineOwnedPageJob}});
                else if(inlineOwnedContJob is not null)await api.Continuation.CancelAsync(inlineOwnedContJob);
                else await api.PostAsync("api/library/ai/cancel",new JsonObject());
                resultsNeedRefresh=true;await RefreshInlineStatusAsync(force:true);
            }
            catch(Exception ex){inlineJobStatus.Text=ex.Message;}
            finally{UpdateInlineButtons();}
        };

        var jobActions=new FlowWrapPanel{HorizontalSpacing=8,VerticalSpacing=8,Children={inlineStartBtn,inlineCancelBtn,inlinePlanContBtn,inlineStartContBtn}};
        inlineAudioPrep=new AudioPreparationPanel(api.AudioContent,AudioIndexConditions,wrapInExpander:false);
        inlineVideoPrep=new VideoPreparationPanel(api.VideoContent,AudioIndexConditions,wrapInExpander:false);
        inlineVideoAudioPrep=new AudioPreparationPanel(api.VideoAudioContent,AudioIndexConditions,wrapInExpander:false);
        inlineMediaGrid=new Grid{ColumnSpacing=10,RowSpacing=10};
        inlineMediaGrid.RowDefinitions.Add(new RowDefinition{Height=GridLength.Auto});
        inlineMediaGrid.RowDefinitions.Add(new RowDefinition{Height=GridLength.Auto});
        inlineMediaGrid.RowDefinitions.Add(new RowDefinition{Height=GridLength.Auto});
        inlineMediaGrid.ColumnDefinitions.Add(new ColumnDefinition{Width=new GridLength(1,GridUnitType.Star)});
        inlineMediaGrid.ColumnDefinitions.Add(new ColumnDefinition{Width=new GridLength(1,GridUnitType.Star)});
        inlineMediaGrid.ColumnDefinitions.Add(new ColumnDefinition{Width=new GridLength(1,GridUnitType.Star)});
        Grid.SetColumn(inlineAudioPrep.RootElement,0);
        Grid.SetColumn(inlineVideoPrep.RootElement,1);
        Grid.SetColumn(inlineVideoAudioPrep.RootElement,2);
        inlineMediaGrid.Children.Add(inlineAudioPrep.RootElement);
        inlineMediaGrid.Children.Add(inlineVideoPrep.RootElement);
        inlineMediaGrid.Children.Add(inlineVideoAudioPrep.RootElement);

        inlineJobsCard=MakeCard(
            AppText.L("詳細ステータス・動画・音声の個別作成","Detailed Index Jobs & Video/Audio Prep"),
            inlineJobStatus,inlineScopePagesSummary,inlineScopeUnsavedNotice,inlineStatusDetailExpander,inlineContinuationText,
            jobActions,inlineResumeCont,inlineResumeBooks,inlineResumeChunks,inlineMediaGrid);
        SettingsAIDetailsHost.Children.Add(inlineJobsCard);
        UpdateSettingsLayout();
    }

    private async Task RefreshInlineAISettingsAsync()
    {
        if(!inlineAiBuilt||disposed)return;
        var rc=(inlineSkipReasonFilter?.SelectedItem as ComboBoxItem)?.Tag as string??"";
        await Task.WhenAll(RefreshInlineProfilesAsync(),RefreshInlineResourceAsync(),RefreshInlineStatusAsync(force:true),RefreshSkippedReportAsync(rc));
        if(!disposed&&settingsHubOpen)_ = LoadSettingsStatusAsync();
    }

    private void ScrollInlineAISettingsTo(string? scrollTarget)
    {
        if(scrollTarget=="media"&&inlineJobsCard is not null)DispatcherQueue.TryEnqueue(()=>inlineJobsCard.StartBringIntoView());
        else if(scrollTarget=="skipped"&&inlineSkipCard is not null)DispatcherQueue.TryEnqueue(()=>inlineSkipCard.StartBringIntoView());
        else if(scrollTarget=="details"&&SettingsAIDetailsHost is not null)DispatcherQueue.TryEnqueue(()=>SettingsAIDetailsHost.StartBringIntoView());
    }

    private async Task ActivateInlineAISettingsAsync(string? scrollTarget=null)
    {
        EnsureInlineAISettingsBuilt();
        inlineAiCts?.Cancel();
        inlineAiCts?.Dispose();
        inlineAiCts=new CancellationTokenSource();
        if(inlineAiTimer is null)
        {
            inlineAiTimer=DispatcherQueue.CreateTimer();
            inlineAiTimer.Interval=TimeSpan.FromSeconds(1);
            inlineAiTimer.Tick+=async(_,_)=>{if(!disposed&&settingsHubOpen&&currentSettingsCategory is "all" or "ai")await RefreshInlineStatusAsync();};
        }
        if(!inlineAiTimer.IsRunning)inlineAiTimer.Start();
        await Task.WhenAll(RefreshInlineProfilesAsync(),RefreshInlineResourceAsync(),RefreshInlineStatusAsync(force:true),RefreshSkippedReportAsync());
        if(inlineAudioPrep is not null)_ = inlineAudioPrep.StartObservingAsync();
        if(inlineVideoPrep is not null)_ = inlineVideoPrep.StartObservingAsync();
        if(inlineVideoAudioPrep is not null)_ = inlineVideoAudioPrep.StartObservingAsync();
        ScrollInlineAISettingsTo(scrollTarget);
    }

    private async Task RefreshInlineProfilesAsync()
    {
        if(inlineModelChoice is null||inlineModelApply is null||inlineModelCaps is null||inlineModelWarning is null||inlineModelFeedback is null)return;
        inlineFetchingProfiles=true;inlineModelApply.IsEnabled=false;
        try
        {
            var data=await api.GetAsync("api/library/ai/profiles");
            inlineSavedProfile=data["selected"]?.GetValue<string>()??"default";
            inlineProfileWarnings.Clear();inlineProfileLabels.Clear();inlineProfileCaps.Clear();inlineModelChoice.Items.Clear();
            foreach(var entry in data["profiles"]!.AsArray())
            {
                if(entry is null)continue;
                var id=entry["id"]!.GetValue<string>();
                var label=entry["label"]?.GetValue<string>()??id;
                var valid=entry["valid"]?.GetValue<bool>()==true;
                var ready=entry["ready"]?.GetValue<bool>()==true;
                var caps=DescribeProfileCapabilities(entry["modalities"],entry["adapter"]?.GetValue<string>());
                var item=new ComboBoxItem{Content=AppText.L($"{label}（{(ready?"準備済み":"未準備")}）",$"{label} ({(ready?"Ready":"Not ready")})"),Tag=id,IsEnabled=valid};
                AutomationProperties.SetAutomationId(item,"AIProfile_"+id.Replace(':','_'));
                inlineProfileLabels[id]=label;
                inlineProfileCaps[id]=AppText.L($"対応：{caps} · {(ready?"このPCでファイル確認済み":"未準備")}",$"Supports: {caps} · {(ready?"Verified on this PC":"Not ready")}");
                inlineProfileWarnings[id]=AppText.TranslateBackend(entry["warning"]?.GetValue<string>()??"");
                inlineModelChoice.Items.Add(item);
                if(id==inlineSavedProfile)inlineModelChoice.SelectedItem=item;
            }
            if(inlineModelChoice.SelectedItem is null&&inlineModelChoice.Items.Count>0)inlineModelChoice.SelectedIndex=0;
            var activeP=data["active"]?.GetValue<string>()??"default";
            var overridden=data["command_line_override"]?.GetValue<bool>()==true;
            var restart=data["restart_required"]?.GetValue<bool>()==true;
            var activeLabel=activeP=="command-line"?AppText.L("起動引数で指定したモデル","Model set by launch argument"):inlineProfileLabels.GetValueOrDefault(activeP,AppText.L("確認が必要","Needs attention"));
            var selectedLabel=inlineProfileLabels.GetValueOrDefault(inlineSavedProfile,inlineSavedProfile);
            inlineModelFeedback.Text=AppText.L($"使用中: {activeLabel}\n設定: {selectedLabel}",$"Active: {activeLabel}\nConfigured: {selectedLabel}")
                +(overridden?AppText.L("\n起動引数の指定が優先されています","\nOverridden by launch argument"):restart?AppText.L("\n再起動後に切り替わります","\nTakes effect after restart"):"")
                +(data["error"]?.GetValue<string>() is string err&&err.Length>0?"\n"+AppText.TranslateBackend(err):"");
        }
        catch(Exception ex){inlineModelFeedback.Text=AppText.L("モデル一覧を取得できません: ","Could not load model list: ")+AppText.TranslateBackend(ex.Message);}
        finally
        {
            inlineFetchingProfiles=false;
            if(inlineModelChoice.SelectedItem is ComboBoxItem sel&&sel.Tag is string id)
            {
                inlineModelCaps.Text=inlineProfileCaps.GetValueOrDefault(id,"");
                inlineModelWarning.Text=inlineProfileWarnings.GetValueOrDefault(id,"");
                inlineModelApply.IsEnabled=!inlineSavingProfile&&id!=inlineSavedProfile&&sel.IsEnabled;
            }
        }
        _ = StartRuntimeVerifyPollingAsync();
    }

    private async Task RefreshInlineResourceAsync()
    {
        if(inlineModeChoice is null||inlineIdleChoice is null||inlinePauseChoice is null||inlineResourceResult is null)return;
        try
        {
            var policy=await api.GetAsync("api/library/ai/resource");
            inlineSavedResourceMode=policy["policy"]?["index_mode"]?.GetValue<string>()??"normal";
            inlineSavedIdleSeconds=policy["policy"]?["idle_release_seconds"]?.GetValue<int>()??0;
            inlineSavedPauseMs=policy["policy"]?["index_pause_ms"]?.GetValue<int>()??0;
            void SelInt(ComboBox b,int v){var m=b.Items.OfType<ComboBoxItem>().FirstOrDefault(x=>x.Tag is int t&&t==v);b.SelectedItem=m??b.Items.FirstOrDefault();}
            var ms=inlineModeChoice.Items.OfType<ComboBoxItem>().FirstOrDefault(x=>x.Tag as string==inlineSavedResourceMode);
            inlineModeChoice.SelectedItem=ms??inlineModeChoice.Items.FirstOrDefault();
            SelInt(inlineIdleChoice,inlineSavedIdleSeconds);
            SelInt(inlinePauseChoice,inlineSavedPauseMs);
            inlineResourceLoaded=true;
            inlineResourceResult.Text=AppText.L("保存後すぐ適用されます","Applies right away after saving");
        }
        catch(Exception ex){inlineResourceResult.Text=AppText.L("設定を取得できません: ","Could not load settings: ")+AppText.TranslateBackend(ex.Message);}
    }

    private async Task RefreshInlineStatusAsync(bool force=false)
    {
        if(disposed||!settingsHubOpen||currentSettingsCategory is not ("all" or "ai")||(!force&&inlinePolling))return;
        if(inlineJobStatus is null||inlineStatusDetailText is null||inlineStatusDetailExpander is null||inlineAutoTuneSummary is null||inlineReleaseBtn is null||inlineCancelBtn is null)return;
        var gen=++inlineRefreshGen;
        inlinePolling=true;
        var token=inlineAiCts?.Token??CancellationToken.None;
        try
        {
            var data=await api.GetAsync("api/library/ai/status",token);
            if(disposed||token.IsCancellationRequested||gen!=inlineRefreshGen)return;
            var available=data["available"]?.GetValue<bool>()==true;
            var state=data["state"]?.GetValue<string>()??"idle";
            var running=state is "running" or "cancelling";
            var label=AISearchStatus.StatusLabel(state);
            var model=data["model"]?.GetValue<string>()??AppText.L("未選択","None selected");
            var caps=DescribeProfileCapabilities(data["modalities"],data["adapter"]?.GetValue<string>());
            var errorText=AppText.TranslateBackend(data["error"]?.GetValue<string>()??"");
            if(available)
            {
                var jobName=data["job"]?.GetValue<string>();
                var isPageOnlyJob=jobName is "book-pages" or "book-page-batch" or "book-pages-chunked";
                var unit=isPageOnlyJob?AppText.L("ページ","pages"):AppText.L("件","items");
                var processedCount=data["processed"]?.GetValue<int>()??0;
                var totalCount=data["total"]?.GetValue<int>()??0;
                var indexedCount=data["indexed"]?.GetValue<int>()??0;
                var reusedCount=data["reused"]?.GetValue<int>()??0;
                var reusedLine=(running&&!isPageOnlyJob&&reusedCount>0)
                    ? AppText.L($"\n新規作成: {Math.Max(0,indexedCount-reusedCount):N0} 件 · 作成済みスキップ: {reusedCount:N0} 件（残り {Math.Max(0,totalCount-processedCount):N0} 件）",
                        $"\nNew: {Math.Max(0,indexedCount-reusedCount):N0} · Skipped (already indexed): {reusedCount:N0} ({Math.Max(0,totalCount-processedCount):N0} left)")
                    : "";
                inlineJobStatus.Text=AppText.L($"{model}（対応：{caps}）\n作成状況: {label} · {processedCount:N0}/{totalCount:N0} {unit}{reusedLine}{(string.IsNullOrEmpty(errorText)?"":$"\n{errorText}")}",
                    $"{model} ({caps})\nStatus: {label} · {processedCount:N0}/{totalCount:N0} {unit}{reusedLine}{(string.IsNullOrEmpty(errorText)?"":$"\n{errorText}")}");
                inlineStatusDetailText.Text="";inlineStatusDetailExpander.Visibility=Visibility.Collapsed;
            }
            else
            {
                inlineJobStatus.Text=AppText.L("AI環境または検索モデルが未設定です。上の「モデルとセットアップ」カードから用意してください。","AI runtime or search model is missing. Configure them in Models & Setup above.");
                inlineStatusDetailText.Text=errorText;
                inlineStatusDetailExpander.Visibility=string.IsNullOrEmpty(errorText)?Visibility.Collapsed:Visibility.Visible;
            }
            inlineActiveProfile=data["profile"]?.GetValue<string>();
            inlineResumableBooks=null;if(inlineResumeBooks is not null)inlineResumeBooks.Visibility=Visibility.Collapsed;
            inlineResumableChunks=null;if(inlineResumeChunks is not null)inlineResumeChunks.Visibility=Visibility.Collapsed;
            inlineResumableCont=null;if(inlineResumeCont is not null)inlineResumeCont.Visibility=Visibility.Collapsed;
            inlineOwnedPageJob=running&&data["job"]?.GetValue<string>() is "book-pages" or "book-page-batch" or "book-pages-chunked"?data["job_id"]?.GetValue<string>():null;
            inlineOwnedContJob=running&&data["job"]?.GetValue<string>()=="library-continuation-v1"?data["job_id"]?.GetValue<string>():null;
            if(data["job"]?.GetValue<string>()=="library-continuation-v1")
            {
                try
                {
                    var cont=IndexContinuationStatus.Parse(Encoding.UTF8.GetBytes(data.ToJsonString()),data["profile"]?.GetValue<string>()??"");
                    inlineJobStatus.Text+="\n"+cont.Summary;
                    if(cont.CanResume&&inlineResumeCont is not null){inlineResumableCont=cont;inlineResumeCont.Visibility=Visibility.Visible;}
                }
                catch(System.IO.InvalidDataException){}
            }
            if(data["job"]?.GetValue<string>()=="book-pages-chunked")
            {
                try
                {
                    var chunk=PageChunkStatus.Parse(Encoding.UTF8.GetBytes(data.ToJsonString()),data["profile"]!.GetValue<string>());
                    inlineJobStatus.Text+="\n"+chunk.Summary;
                    if(chunk.CanResume&&inlineResumeChunks is not null){inlineResumableChunks=chunk;inlineResumeChunks.Visibility=Visibility.Visible;}
                }
                catch(System.IO.InvalidDataException){}
            }
            if(data["job"]?.GetValue<string>()=="book-page-batch")
            {
                var batch=PageBatchStatus.Parse(Encoding.UTF8.GetBytes(data.ToJsonString()),data["profile"]!.GetValue<string>());
                inlineJobStatus.Text+="\n"+batch.Summary;
                if(batch.CanResume&&inlineResumeBooks is not null){inlineResumableBooks=batch;inlineResumeBooks.Visibility=Visibility.Visible;}
            }
            var wasRunning=inlineIndexRunning;
            inlineAvailableForIndex=available;inlineIndexRunning=running;
            inlineScopeEditor?.SetJobBusy(running);
            inlineCancelBtn.IsEnabled=running;
            var resident=data["resident"]?.GetValue<bool>()==true;
            inlineReleaseBtn.IsEnabled=available&&!running&&resident&&!inlineReleasing;
            if(available)inlineJobStatus.Text+=(resident?AppText.L("\nAIはメモリ内で待機中。","\nAI is loaded and ready in memory."):AppText.L("\nAIは待機中・次の検索でモデルを準備します。","\nAI is idle; model loads on next search."));
            if(data["telemetry"]?["auto_tune"] is JsonObject tuned)
            {
                var imgBs=tuned["tuned_image_batch"]?.GetValue<int>()??0;
                var txtBs=tuned["tuned_text_batch"]?.GetValue<int>()??0;
                var ips=tuned["tuned_images_per_sec"]?.GetValue<double>()??0.0;
                var tunedDev=(tuned["device"]?.GetValue<string>()??"cpu").ToUpperInvariant();
                if(imgBs>0)
                    inlineAutoTuneSummary.Text=AppText.L($"自動調整済み: 画像バッチ {imgBs}・テキスト {txtBs}"+(ips>0?$"（約 {ips:F1} 枚/秒・{tunedDev}）":$"（{tunedDev}）"),$"Auto-tuned: image batch {imgBs}, text {txtBs}"+(ips>0?$" (~{ips:F1} img/s · {tunedDev})":$" ({tunedDev})"));
            }
            ApplyRuntimeVerificationSnapshot(data);
            if(wasRunning&&!running)_ = RefreshSkippedReportAsync((inlineSkipReasonFilter?.SelectedItem as ComboBoxItem)?.Tag as string??"");
        }
        catch(OperationCanceledException) when(token.IsCancellationRequested){}
        catch(Exception ex){if(!token.IsCancellationRequested&&gen==inlineRefreshGen){inlineAvailableForIndex=false;inlineJobStatus.Text=AppText.TranslateBackend(ex.Message);}}
        finally
        {
            if(gen==inlineRefreshGen)inlinePolling=false;
            if(inlineStartBtn is not null)inlineStartBtn.IsEnabled=inlineAvailableForIndex&&!inlineIndexRunning&&!inlineStarting&&!inlinePlanningCont&&inlineScopeEditor?.Ready==true;
            if(inlinePlanContBtn is not null)inlinePlanContBtn.IsEnabled=inlineAvailableForIndex&&!inlineIndexRunning&&!inlineStarting&&!inlinePlanningCont&&inlineScopeEditor?.Ready==true&&aiScope is not null;
        }
    }

    private async Task RefreshSkippedReportAsync(string reasonFilter="")
    {
        if(inlineSkipSummaryText is null||inlineSkipListBox is null||inlineSkipReasonFilter is null)return;
        try
        {
            var q=string.IsNullOrEmpty(reasonFilter)?"":$"?reason={Uri.EscapeDataString(reasonFilter)}&limit=200";
            var data=await api.GetAsync("api/library/ai/skipped"+(q.Length==0?"?limit=200":q));
            if(disposed||!inlineAiBuilt)return;
            lastSkipReportData=data;
            var total=data["total"]?.GetValue<int>()??0;
            var filteredTotal=data["filtered_total"]?.GetValue<int>()??total;
            var byReason=data["by_reason"] as JsonObject;
            var items=data["items"] as JsonArray;

            var prevTag=(inlineSkipReasonFilter.SelectedItem as ComboBoxItem)?.Tag as string??reasonFilter;
            inlineSkipPopulating=true;
            try
            {
                inlineSkipReasonFilter.Items.Clear();
                inlineSkipReasonFilter.Items.Add(new ComboBoxItem{Content=AppText.L($"すべて ({total:N0} 件)",$"All reasons ({total:N0})"),Tag=""});
                if(byReason is not null)
                {
                    foreach(var kv in byReason.OrderByDescending(p=>p.Value?.GetValue<int>()??0))
                    {
                        var cnt=kv.Value?.GetValue<int>()??0;
                        inlineSkipReasonFilter.Items.Add(new ComboBoxItem{Content=$"{AISearchStatus.SkipReasonLabel(kv.Key)} ({cnt:N0})",Tag=kv.Key});
                    }
                }
                var match=inlineSkipReasonFilter.Items.OfType<ComboBoxItem>().FirstOrDefault(x=>x.Tag as string==prevTag)??inlineSkipReasonFilter.Items.FirstOrDefault();
                inlineSkipReasonFilter.SelectedItem=match;
            }
            finally{inlineSkipPopulating=false;}

            if(total==0)
            {
                inlineSkipSummaryText.Text=AppText.L("記録されたスキップ項目はありません。すべての対象作品が正常に処理されています。","No skipped items recorded. All target items were processed cleanly.");
                inlineSkipListBox.Text="";
                return;
            }
            var summaryParts=byReason is null?new List<string>():byReason.OrderByDescending(p=>p.Value?.GetValue<int>()??0).Select(kv=>$"{AISearchStatus.SkipReasonLabel(kv.Key)}: {kv.Value?.GetValue<int>()??0:N0}").ToList();
            inlineSkipSummaryText.Text=AppText.L($"合計 {total:N0} 件スキップ済み — ","Total skipped: "+$"{total:N0} — ")+string.Join(" / ",summaryParts);
            var sb=new StringBuilder();
            if(items is not null)
            {
                foreach(var node in items)
                {
                    if(node is not JsonObject obj)continue;
                    var kind=obj["kind"]?.GetValue<string>()??"";
                    var scopeKind=obj["scope_kind"]?.GetValue<string>()??"item";
                    var title=obj["title"]?.GetValue<string>()??"";
                    var path=obj["relative_path"]?.GetValue<string>()??"";
                    var rc=obj["reason_code"]?.GetValue<string>()??"";
                    var det=obj["detail"]?.GetValue<string>()??"";
                    var when=obj["skipped_at"]?.GetValue<string>()??"";
                    var scopeLabel=scopeKind=="book_pages"?AppText.L("内部ページ","Inner pages"):kind;
                    sb.AppendLine($"[{scopeLabel}] {title}  ({path})");
                    sb.AppendLine($"  {AISearchStatus.SkipReasonLabel(rc)} : {det}  [{when}]");
                }
            }
            if(items is not null&&filteredTotal>items.Count)
                sb.AppendLine(AppText.L($"... 他 {filteredTotal-items.Count:N0} 件（全ログは ai-index.log で確認できます）",$"... {filteredTotal-items.Count:N0} more (see ai-index.log for full entries)"));
            inlineSkipListBox.Text=sb.ToString();
        }
        catch(Exception ex)
        {
            inlineSkipSummaryText.Text=AppText.L("スキップ一覧を取得できません: ","Could not load skip list: ")+AppText.TranslateBackend(ex.Message);
        }
    }

    private async Task RetrySkippedItemsAsync(string reasonCode="")
    {
        if(aiActionPending||disposed||dialogOpen||saving)return;
        try
        {
            await api.PostAsync("api/library/ai/skipped/clear",string.IsNullOrEmpty(reasonCode)?new JsonObject():new JsonObject{["reason_code"]=reasonCode});
            await StartScopedAIIndexAsync();
            if(settingsHubOpen&&currentSettingsCategory is "all" or "ai")
            {
                await RefreshInlineStatusAsync(force:true);
                await RefreshSkippedReportAsync();
            }
            if(settingsHubOpen)_ = LoadSettingsStatusAsync();
        }
        catch(Exception ex){Failure(ex);}
    }
}
