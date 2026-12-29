using Aredoko.Core;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using System.Text.Json.Nodes;

namespace Aredoko_WinUI;

public sealed partial class MainPage
{
    private bool settingsPopulating;
    private bool? savedVerificationState;
    private string settingsReturnCount="";
    private CancellationTokenSource? settingsLoadLifetime;
    private CancellationTokenSource? folderAiLoadLifetime;
    private Microsoft.UI.Dispatching.DispatcherQueueTimer? settingsAiPollTimer;
    private Microsoft.UI.Dispatching.DispatcherQueueTimer? folderAiPollTimer;
    private bool pollingSettingsAi, pollingFolderAi, aiActionPending;
    private long aiSnapshotGeneration, folderAiLatestRequestId, settingsAiLatestRequestId;
    private JsonNode? lastAiStatusData;
    private int? lastAiCovTarget, lastAiCovFresh;
    private int lastAiCovSkipped, lastAiBookPagesRemaining, lastAiBookTargetTotal, lastAiBookPagesSkipped;
    private int lastAiUnscopedPresentTotal;
    private bool lastAiScopeInvalid, lastAiWasRunning;
    private string lastAiScopeInvalidHint="";
    private bool logViewerPopulating;
    private string selectedLogFileId="";
    private bool? lastSettingsStepCompact, lastSettingsRowStacked, lastSettingsTilesStacked, lastSettingsAiTopStacked, lastSettingsAiMediaStacked;

    private async void Navigation_ItemInvoked(NavigationView sender,NavigationViewItemInvokedEventArgs args)
    {
        if(args.InvokedItemContainer is NavigationViewItem {Tag:"settings"})await OpenSettingsAsync("all");
        else if(args.InvokedItemContainer is NavigationViewItem {Tag:"ai"})await OpenSettingsAsync("ai");
        else if(!shelfHubOpen&&selectedShelfIds is not null&&args.InvokedItemContainer is NavigationViewItem {Tag:"shelf"})await OpenShelfHubAsync();
    }

    private void CloseSettingsHubCore()
    {
        if(!settingsHubOpen&&SettingsHubView?.Visibility!=Visibility.Visible)return;
        DeactivateInlineAISettings();
        settingsAiPollTimer?.Stop();
        settingsLoadLifetime?.Cancel();
        settingsLoadLifetime?.Dispose();
        settingsLoadLifetime=null;
        settingsHubOpen=false;
        if(SettingsHubView is not null)SettingsHubView.Visibility=Visibility.Collapsed;
        UpdateLibraryHeading();
        ItemSearchRow.Visibility=SearchTools.Visibility=ItemListContainer.Visibility=ItemPagerRow.Visibility=Visibility.Visible;
    }

    private void SetSettingsCategory(string category,string? aiScrollTarget=null)
    {
        currentSettingsCategory=category;
        var selected=ThemeStyle("SelectedSegmentButtonStyle");
        var unselected=ThemeStyle("UnselectedSegmentButtonStyle");
        if(SettingsCatAllButton is not null)SettingsCatAllButton.Style=category=="all"?selected:unselected;
        if(SettingsCatGeneralButton is not null)SettingsCatGeneralButton.Style=category=="general"?selected:unselected;
        if(SettingsCatLibraryButton is not null)SettingsCatLibraryButton.Style=category=="library"?selected:unselected;
        if(SettingsCatAIButton is not null)SettingsCatAIButton.Style=category=="ai"?selected:unselected;
        if(SettingsCatMaintenanceButton is not null)SettingsCatMaintenanceButton.Style=category=="maintenance"?selected:unselected;
        if(SettingsSectionAI is not null)SettingsSectionAI.Visibility=category is "all" or "ai"?Visibility.Visible:Visibility.Collapsed;
        if(SettingsSectionAIDetails is not null)SettingsSectionAIDetails.Visibility=category is "all" or "ai"?Visibility.Visible:Visibility.Collapsed;
        if(SettingsSectionGeneral is not null)SettingsSectionGeneral.Visibility=category is "all" or "general"?Visibility.Visible:Visibility.Collapsed;
        if(SettingsSectionLibrary is not null)SettingsSectionLibrary.Visibility=category is "all" or "library"?Visibility.Visible:Visibility.Collapsed;
        if(SettingsSectionMaintenance is not null)SettingsSectionMaintenance.Visibility=category is "all" or "maintenance"?Visibility.Visible:Visibility.Collapsed;
        if(SettingsAIIndexButton is not null)
            SettingsAIIndexButton.Content=AppText.L("詳細項目へ移動","Jump to AI details");
        if(category is "all" or "ai")_ = ActivateInlineAISettingsAsync(aiScrollTarget);
        else DeactivateInlineAISettings();
        if(category is "all" or "maintenance")_ = LoadLogViewerAsync();
        UpdateSettingsLayout();
        if(aiScrollTarget is null)SettingsScroll?.ChangeView(null,0,null,true);
        RestoreNavigation();
        if(ready&&settingsHubOpen)RememberCurrentLocation();
    }

    private void SettingsHubView_SizeChanged(object sender,SizeChangedEventArgs e)=>UpdateSettingsLayout();

    private void UpdateSettingsLayout()
    {
        var w=SettingsHubView is {ActualWidth:>0}?SettingsHubView.ActualWidth:LibraryLayout?.ActualWidth??0;
        if(w<=0)return;

        if(SettingsAIStepGrid is not null&&SettingsAIStepGrid.Children.Count==4&&SettingsAIStepGrid.ColumnDefinitions.Count>=4)
        {
            var stepCompact=w<760;
            if(stepCompact!=lastSettingsStepCompact)
            {
                lastSettingsStepCompact=stepCompact;
                SettingsAIStepGrid.ColumnDefinitions[2].Width=stepCompact?new GridLength(0):new GridLength(1,GridUnitType.Star);
                SettingsAIStepGrid.ColumnDefinitions[3].Width=stepCompact?new GridLength(0):new GridLength(1,GridUnitType.Star);
                for(var i=0;i<4;i++)
                {
                    if(SettingsAIStepGrid.Children[i] is FrameworkElement tile)
                    {
                        Grid.SetRow(tile,stepCompact?i/2:0);
                        Grid.SetColumn(tile,stepCompact?i%2:i);
                    }
                }
            }
        }

        var rowStacked=w<620;
        if(rowStacked!=lastSettingsRowStacked)
        {
            lastSettingsRowStacked=rowStacked;
            foreach(var rowGrid in new[]{SettingsRowLanguage,SettingsRowTheme,SettingsRowWheel,SettingsRowDoubleClick,SettingsRowClickDetails,SettingsRowGuide,SettingsRowClearHistory})
            {
                if(rowGrid is null||rowGrid.ColumnDefinitions.Count<2||rowGrid.Children.Count<2)continue;
                rowGrid.ColumnDefinitions[1].Width=rowStacked?new GridLength(0):GridLength.Auto;
                if(rowGrid.Children[0] is FrameworkElement label)Grid.SetColumnSpan(label,rowStacked?2:1);
                if(rowGrid.Children[1] is FrameworkElement ctrl)
                {
                    Grid.SetRow(ctrl,rowStacked?1:0);
                    Grid.SetColumn(ctrl,rowStacked?0:1);
                    Grid.SetColumnSpan(ctrl,rowStacked?2:1);
                }
            }
        }

        var tilesStacked=w<680;
        if(tilesStacked!=lastSettingsTilesStacked)
        {
            lastSettingsTilesStacked=tilesStacked;
            foreach(var tileGrid in new[]{SettingsLibraryTilesGrid,SettingsMaintenanceTilesGrid})
            {
                if(tileGrid is null||tileGrid.ColumnDefinitions.Count<3||tileGrid.Children.Count<3)continue;
                tileGrid.ColumnDefinitions[1].Width=tilesStacked?new GridLength(0):new GridLength(1,GridUnitType.Star);
                tileGrid.ColumnDefinitions[2].Width=tilesStacked?new GridLength(0):new GridLength(1,GridUnitType.Star);
                for(var i=0;i<3;i++)
                {
                    if(tileGrid.Children[i] is FrameworkElement tile)
                    {
                        Grid.SetRow(tile,tilesStacked?i:0);
                        Grid.SetColumn(tile,tilesStacked?0:i);
                    }
                }
            }
        }

        if(inlineTopGrid is not null&&inlineTopGrid.ColumnDefinitions.Count>=2&&inlineTopGrid.Children.Count>=2)
        {
            var topStacked=w<760;
            if(topStacked!=lastSettingsAiTopStacked)
            {
                lastSettingsAiTopStacked=topStacked;
                inlineTopGrid.ColumnDefinitions[1].Width=topStacked?new GridLength(0):new GridLength(1,GridUnitType.Star);
                if(inlineTopGrid.Children[0] is FrameworkElement c0)Grid.SetColumnSpan(c0,topStacked?2:1);
                if(inlineTopGrid.Children[1] is FrameworkElement c1)
                {
                    Grid.SetRow(c1,topStacked?1:0);
                    Grid.SetColumn(c1,topStacked?0:1);
                    Grid.SetColumnSpan(c1,topStacked?2:1);
                }
            }
        }

        if(inlineMediaGrid is not null&&inlineMediaGrid.ColumnDefinitions.Count>=3&&inlineMediaGrid.Children.Count>=3)
        {
            var mediaStacked=w<920;
            if(mediaStacked!=lastSettingsAiMediaStacked)
            {
                lastSettingsAiMediaStacked=mediaStacked;
                inlineMediaGrid.ColumnDefinitions[1].Width=mediaStacked?new GridLength(0):new GridLength(1,GridUnitType.Star);
                inlineMediaGrid.ColumnDefinitions[2].Width=mediaStacked?new GridLength(0):new GridLength(1,GridUnitType.Star);
                for(var i=0;i<3;i++)
                {
                    if(inlineMediaGrid.Children[i] is FrameworkElement card)
                    {
                        Grid.SetRow(card,mediaStacked?i:0);
                        Grid.SetColumn(card,mediaStacked?0:i);
                    }
                }
            }
        }
    }

    private async Task OpenSettingsAsync(string? category=null,string? aiScrollTarget=null)
    {
        if(!ready||disposed||dialogOpen||saving)
        {
            RestoreNavigation();
            return;
        }
        if(settingsHubOpen)
        {
            if(category is not null)SetSettingsCategory(category,aiScrollTarget);
            return;
        }
        if(!await transitions.WaitAsync(0))
        {
            RestoreNavigation();
            return;
        }
        try
        {
            if(!await ConfirmDiscardAsync())
            {
                RestoreNavigation();
                return;
            }
            CloseBrowseMenus();
            if(!folderHubOpen&&!shelfHubOpen)settingsReturnCount=Count.Text;
            CloseFolderHubCore();
            CloseShelfHubCore();
            settingsHubOpen=true;
            active=null;initialSavedItemId=null;
            Details.IsPaneOpen=false;
            DetailsButton.IsEnabled=false;
            MainViewTitle.Text=AppText.L("設定","Settings");
            Count.Text="";
            ItemSearchRow.Visibility=SearchTools.Visibility=ItemListContainer.Visibility=ItemPagerRow.Visibility=Visibility.Collapsed;
            SettingsHubView.Visibility=Visibility.Visible;
            settingsPopulating=true;
            try
            {
                if(SettingsLanguageCombo is not null)SettingsLanguageCombo.SelectedIndex=ViewerOptions.Value.Language switch{"ja"=>1,"en"=>2,_=>0};
                SettingsThemeCombo.SelectedIndex=ViewerOptions.Value.Theme switch{"light"=>1,"dark"=>2,_=>0};
                SettingsDoubleClickCheck.IsChecked=ViewerOptions.Value.OpenExternally;
                SettingsClickOpenDetailsCheck.IsChecked=ViewerOptions.Value.OpenDetailsOnClick;
                SettingsWheelCombo.SelectedIndex=ViewerOptions.Value.WheelUpAdvances?1:0;
                SettingsInstantStatus.Text=AppText.L("変更した設定はすぐに反映されます","Changes apply immediately");
            }
            finally{settingsPopulating=false;}
            SetSettingsCategory(category??"all",aiScrollTarget);
            RecordNavigationLocation();
        }
        catch(Exception ex){Failure(ex);}
        finally{transitions.Release();}
        if(settingsHubOpen&&!disposed)_ = LoadSettingsStatusAsync();
    }

    private async Task<bool> FetchAISummarySnapshotAsync(bool fetchCoverage, CancellationToken token)
    {
        var gen=++aiSnapshotGeneration;
        var statusData=await api.GetAsync("api/library/ai/status",token);
        if(gen!=aiSnapshotGeneration||token.IsCancellationRequested||disposed)return false;
        lastAiStatusData=statusData;
        ApplyRuntimeVerificationSnapshot(statusData);
        var available=statusData["available"]?.GetValue<bool>()==true;
        var state=statusData["state"]?.GetValue<string>()??"idle";
        var running=state is "running" or "cancelling";
        var transitionedToIdle=lastAiWasRunning&&!running;
        lastAiWasRunning=running;
        if(available&&!running&&(fetchCoverage||transitionedToIdle||lastAiCovTarget is null))
        {
            var scopeInvalid=false;
            var scopeInvalidHint="";
            var unscopedPresentTotal=0;
            JsonObject? effectiveScope=null;
            try
            {
                var scopeData=await api.GetAsync("api/library/ai/scope",token);
                if(gen!=aiSnapshotGeneration||token.IsCancellationRequested||disposed)return false;
                if(scopeData["valid"]?.GetValue<bool>()==true&&scopeData["scope"] is JsonObject validScope)
                {
                    effectiveScope=(JsonObject)validScope.DeepClone();
                    aiScope=(JsonObject)effectiveScope.DeepClone();
                }
                else
                {
                    scopeInvalid=true;
                    scopeInvalidHint=AppText.TranslateBackend(scopeData["error"]?.GetValue<string>()??aiScopeError);
                }
            }
            catch(OperationCanceledException) when(token.IsCancellationRequested){throw;}
            catch(Exception scopeEx)
            {
                AppLog.Error(scopeEx);
                effectiveScope=aiScope is not null?(JsonObject)aiScope.DeepClone():null;
            }
            if(gen!=aiSnapshotGeneration||token.IsCancellationRequested||disposed)return false;
            lastAiScopeInvalid=scopeInvalid;
            lastAiScopeInvalidHint=scopeInvalidHint;
            if(!scopeInvalid&&effectiveScope is not null)
            {
                if(effectiveScope["root_ids"] is JsonArray scopedRoots)
                {
                    var scopedIds=scopedRoots.Select(node=>node?.GetValue<int>()??-1).Where(id=>id>0).ToHashSet();
                    unscopedPresentTotal=knownRoots.Where(root=>root.Enabled&&!scopedIds.Contains(root.Id)).Sum(root=>root.PresentCount);
                }
                lastAiUnscopedPresentTotal=unscopedPresentTotal;
                try
                {
                    var covData=await api.PostAsync("api/library/ai/coverage",AIScopeRequests.Scoped(effectiveScope),token);
                    if(gen!=aiSnapshotGeneration||token.IsCancellationRequested||disposed)return false;
                    lastAiCovTarget=covData["target_total"]?.GetValue<int>();
                    lastAiCovFresh=covData["fresh_total"]?.GetValue<int>();
                    lastAiCovSkipped=covData["skipped_total"]?.GetValue<int>()??0;
                    lastAiBookPagesRemaining=covData["book_pages_remaining_total"]?.GetValue<int>()??0;
                    lastAiBookTargetTotal=covData["book_target_total"]?.GetValue<int>()??0;
                    lastAiBookPagesSkipped=covData["book_pages_skipped_total"]?.GetValue<int>()??0;
                }
                catch(OperationCanceledException) when(token.IsCancellationRequested){throw;}
                catch(Exception covEx){AppLog.Error(covEx);}
            }
            else if(scopeInvalid)
            {
                lastAiCovTarget=null;
                lastAiCovFresh=null;
                lastAiCovSkipped=0;
                lastAiBookPagesRemaining=0;
                lastAiBookTargetTotal=0;
                lastAiBookPagesSkipped=0;
                lastAiUnscopedPresentTotal=0;
            }
        }
        else if(!available)
        {
            lastAiScopeInvalid=false;
            lastAiScopeInvalidHint="";
            lastAiCovTarget=null;
            lastAiCovFresh=null;
            lastAiCovSkipped=0;
            lastAiBookPagesRemaining=0;
            lastAiBookTargetTotal=0;
            lastAiBookPagesSkipped=0;
            lastAiUnscopedPresentTotal=0;
        }
        return gen==aiSnapshotGeneration&&!token.IsCancellationRequested&&!disposed;
    }

    private void ApplySettingsAISnapshotToUI()
    {
        if(lastAiStatusData is not {} statusData)return;
        var available=statusData["available"]?.GetValue<bool>()==true;
        var accent=ThemeStyle("AccentButtonStyle");
        var defaultButton=ThemeStyle("DefaultButtonStyle");
        var state=statusData["state"]?.GetValue<string>()??"idle";
        var running=state is "running" or "cancelling";
        var processed=statusData["processed"]?.GetValue<int>()??0;
        var total=statusData["total"]?.GetValue<int>()??0;
        var indexed=statusData["indexed"]?.GetValue<int>()??0;
        var reused=statusData["reused"]?.GetValue<int>()??0;
        var model=statusData["model"]?.GetValue<string>()??"";
        var statusCode=statusData["status_code"]?.GetValue<string>()??"";
        var skipped=statusData["skipped"]?.GetValue<int>()??0;
        var errorText=AppText.TranslateBackend(statusData["error"]?.GetValue<string>()??"");
        if(SettingsAIEnvironmentButton is not null)SettingsAIEnvironmentButton.Style=available?defaultButton:accent;
        if(SettingsAISetupPlanButton is not null)SettingsAISetupPlanButton.Style=defaultButton;
        if(SettingsAISetupRowLabel is not null)SettingsAISetupRowLabel.Text=available?AppText.L("環境の再構成・用途選び：","Reconfigure or switch profile:"):AppText.L("初回セットアップ：","Initial setup:");
        if(SettingsAIBuildProgressBar is not null)
        {
            SettingsAIBuildProgressBar.Visibility=running?Visibility.Visible:Visibility.Collapsed;
            SettingsAIBuildProgressBar.IsIndeterminate=total<=0;
            SettingsAIBuildProgressBar.Value=total>0?Math.Clamp(processed*100.0/total,0.0,100.0):0.0;
        }
        if(available)
        {
            SettingsAIStep1Status.Text=AppText.L("✓ 導入済み","✓ Installed");
            SettingsAIStep2Status.Text=string.IsNullOrWhiteSpace(model)?AppText.L("✓ 使用可能","✓ Ready"):$"✓ {model}";
            var remainingItems=lastAiCovTarget is int target&&lastAiCovFresh is int fresh
                ? Math.Max(0,target-Math.Clamp(fresh,0,Math.Max(0,target))-Math.Clamp(lastAiCovSkipped,0,Math.Max(0,target-Math.Clamp(fresh,0,Math.Max(0,target)))))
                : -1;
            var hasUnindexed=remainingItems>=0
                ? (remainingItems>0||lastAiBookPagesRemaining>0)
                : (state is "cancelled" or "interrupted" or "failed" or "partial" or "idle");
            var hasSkipped=lastAiCovTarget is int?(lastAiCovSkipped>0||lastAiBookPagesSkipped>0):(state=="complete"&&skipped>0);
            if(lastAiScopeInvalid)
            {
                SettingsAIStep3Status.Text=AppText.L("対象範囲の要確認","Scope needs attention");
                SettingsAINextHint.Text=string.IsNullOrWhiteSpace(lastAiScopeInvalidHint)?AppText.L("下の［AI検索の詳細設定］の「対象範囲」を選び直して保存してください。","Open \"AI Search Scope\" and re-save your search scope."):lastAiScopeInvalidHint;
            }
            else
            {
                var (step3Text,nextHint)=AISearchStatus.SettingsDataStatus(state,processed,total,lastAiCovTarget,lastAiCovFresh,lastAiUnscopedPresentTotal,reused,indexed,lastAiBookPagesRemaining,lastAiBookTargetTotal,skipped,errorText,lastAiCovSkipped,lastAiBookPagesSkipped);
                SettingsAIStep3Status.Text=step3Text;
                SettingsAINextHint.Text=nextHint;
            }
            if(SettingsAIBuildButton is not null)
            {
                if(!running&&!lastAiScopeInvalid&&hasUnindexed)
                {
                    ConfigureAIBuildButton(SettingsAIBuildButton,state);
                    SettingsAIBuildButton.Visibility=Visibility.Visible;
                    SettingsAIBuildButton.IsEnabled=!aiActionPending;
                }
                else
                {
                    SettingsAIBuildButton.Visibility=Visibility.Collapsed;
                    ToolTipService.SetToolTip(SettingsAIBuildButton,null);
                }
            }
            if(SettingsAICancelButton is not null)
            {
                SettingsAICancelButton.Visibility=running?Visibility.Visible:Visibility.Collapsed;
                SettingsAICancelButton.IsEnabled=state=="running"&&!aiActionPending;
                SettingsAICancelButton.Content=state=="cancelling"?AppText.L("中断中…","Canceling…"):AppText.L("中止","Cancel");
            }
            if(SettingsAISkipViewButton is not null)
                SettingsAISkipViewButton.Visibility=!running&&hasSkipped?Visibility.Visible:Visibility.Collapsed;
            if(SettingsAISkipRetryButton is not null)
            {
                SettingsAISkipRetryButton.Visibility=!running&&hasSkipped?Visibility.Visible:Visibility.Collapsed;
                SettingsAISkipRetryButton.IsEnabled=!aiActionPending;
            }
            if(SettingsAIIndexButton is not null)
            {
                SettingsAIIndexButton.Content=AppText.L("詳細項目へ移動","Jump to AI details");
                SettingsAIIndexButton.Style=(SettingsAIBuildButton?.Visibility==Visibility.Visible||running)?defaultButton:accent;
            }
            if(SettingsAIStatusArt is not null)
                VisualAssets.State(SettingsAIStatusArt,running?"indexing":state=="failed"?"error":(!lastAiScopeInvalid&&remainingItems==0&&lastAiBookPagesRemaining==0&&(lastAiCovTarget??0)>0)?"completed":"greeting");
        }
        else
        {
            var needsRuntime=statusCode.Contains("runtime")||errorText.Contains("Python")||errorText.Contains("ライブラリ")||errorText.Contains("library",StringComparison.OrdinalIgnoreCase);
            if(needsRuntime)
            {
                SettingsAIStep1Status.Text=AppText.L("未導入","Not installed");
                SettingsAIStep2Status.Text=AppText.L("環境導入後に設定","Set up after runtime");
                SettingsAIStep3Status.Text=AppText.L("待機中","Waiting");
                SettingsAINextHint.Text=AppText.L("［AIの自動セットアップ］または［AI検索の詳細設定］から実行環境を用意してください。","Run \"AI Auto-Setup\" or \"Open AI settings\" to install the runtime.");
            }
            else
            {
                SettingsAIStep1Status.Text=AppText.L("✓ 導入済み","✓ Installed");
                SettingsAIStep2Status.Text=AppText.L("未導入 / 要確認","Missing / needs setup");
                SettingsAIStep3Status.Text=AppText.L("待機中","Waiting");
                SettingsAINextHint.Text=AppText.L("［AI検索の詳細設定］から検索モデルをダウンロードまたは指定してください。","Open \"Open AI settings\" to download or select a search model.");
            }
            if(SettingsAIBuildButton is not null)SettingsAIBuildButton.Visibility=Visibility.Collapsed;
            if(SettingsAICancelButton is not null)SettingsAICancelButton.Visibility=Visibility.Collapsed;
            if(SettingsAISkipViewButton is not null)SettingsAISkipViewButton.Visibility=Visibility.Collapsed;
            if(SettingsAISkipRetryButton is not null)SettingsAISkipRetryButton.Visibility=Visibility.Collapsed;
            if(SettingsAIIndexButton is not null)
            {
                SettingsAIIndexButton.Content=AppText.L("詳細項目へ移動","Jump to AI details");
                SettingsAIIndexButton.Style=defaultButton;
            }
            if(SettingsAIStatusArt is not null)
                VisualAssets.State(SettingsAIStatusArt,state=="failed"?"error":"greeting");
        }
        if(running)EnsureSettingsAIPollTimer();
        else settingsAiPollTimer?.Stop();
    }

    private void EnsureSettingsAIPollTimer()
    {
        if(disposed)return;
        if(settingsAiPollTimer is null)
        {
            settingsAiPollTimer=DispatcherQueue.CreateTimer();
            settingsAiPollTimer.Interval=TimeSpan.FromSeconds(1);
            settingsAiPollTimer.Tick+=async (_,_)=>await PollSettingsAIStatusAsync();
        }
        if(!settingsAiPollTimer.IsRunning)settingsAiPollTimer.Start();
    }

    private async Task PollSettingsAIStatusAsync(bool force=false)
    {
        if((!force&&pollingSettingsAi)||disposed||!settingsHubOpen)return;
        var reqId=++settingsAiLatestRequestId;
        pollingSettingsAi=true;
        try
        {
            var token=settingsLoadLifetime?.Token??CancellationToken.None;
            if(await FetchAISummarySnapshotAsync(fetchCoverage:false,token)&&!disposed&&settingsHubOpen)
                ApplySettingsAISnapshotToUI();
        }
        catch(OperationCanceledException){}
        catch(Exception ex){AppLog.Error(ex);}
        finally{if(reqId==settingsAiLatestRequestId)pollingSettingsAi=false;}
    }

    private async Task LoadSettingsStatusAsync()
    {
        settingsLoadLifetime?.Cancel();
        settingsLoadLifetime?.Dispose();
        var cts=new CancellationTokenSource();
        settingsLoadLifetime=cts;
        var token=cts.Token;
        if(SettingsVerifyAIRuntimeCheck is not null)SettingsVerifyAIRuntimeCheck.IsEnabled=false;
        try
        {
            var setupTask=api.GetAsync("api/library/ai/setup",token);
            var snapshotTask=FetchAISummarySnapshotAsync(fetchCoverage:true,token);
            await Task.WhenAll(setupTask,snapshotTask);
            if(token.IsCancellationRequested||disposed||!settingsHubOpen)return;

            var setup=await setupTask;
            savedVerificationState=setup["verify_ai_runtime"]?.GetValue<bool>()??true;
            var taggerReady=setup["tagger"]?["available"]?.GetValue<bool>()==true;
            if(SettingsAIStep4Status is not null)SettingsAIStep4Status.Text=taggerReady?AppText.L("✓ 使用可能 (WD Tagger)","✓ Ready (WD Tagger)"):AppText.L("モデル未導入","Model not installed");
            if(SettingsAIDownloadTaggerButton is not null)SettingsAIDownloadTaggerButton.Content=taggerReady?AppText.L("🏷 タグ付けモデルの再取得・設定","🏷 Re-download / configure tagger"):AppText.L("🏷 タグ付けモデルを取得","🏷 Download tagger model");
            settingsPopulating=true;
            try
            {
                if(SettingsVerifyAIRuntimeCheck is not null)
                {
                    SettingsVerifyAIRuntimeCheck.IsChecked=savedVerificationState;
                    SettingsVerifyAIRuntimeCheck.IsEnabled=true;
                }
            }
            finally{settingsPopulating=false;}

            if(await snapshotTask)ApplySettingsAISnapshotToUI();
        }
        catch(OperationCanceledException) when(token.IsCancellationRequested){}
        catch(Exception ex)
        {
            AppLog.Error(ex);
            if(!token.IsCancellationRequested&&!disposed&&settingsHubOpen)
            {
                SettingsAIStep1Status.Text=AppText.L("確認できません","Unavailable");
                SettingsAIStep2Status.Text="—";
                SettingsAIStep3Status.Text="—";
                if(SettingsAIStep4Status is not null)SettingsAIStep4Status.Text="—";
                SettingsAINextHint.Text=AppText.L("バックエンドに接続できないため状態を取得できませんでした。","Could not retrieve status because the backend is unreachable.");
                if(SettingsAIStatusArt is not null)VisualAssets.State(SettingsAIStatusArt,"error");
            }
        }
    }

    private void ConfigureAIBuildButton(Button button, string state)
    {
        if(lastAiCovTarget is int t&&lastAiCovFresh is int f)
        {
            var remaining=Math.Max(0,t-Math.Clamp(f,0,Math.Max(0,t))-Math.Clamp(lastAiCovSkipped,0,Math.Max(0,t-Math.Clamp(f,0,Math.Max(0,t)))));
            if(remaining>0&&f==0&&lastAiCovSkipped==0)
            {
                button.Content=AppText.L($"✨ AI検索データを作成 ({remaining:N0}件)",$"✨ Build AI index ({remaining:N0})");
                ToolTipService.SetToolTip(button,null);
                return;
            }
            if(remaining>0)
            {
                button.Content=lastAiBookPagesRemaining>0
                    ? AppText.L($"✨ 未作成分を追加作成 (残り {remaining:N0}件・内部ページ {lastAiBookPagesRemaining:N0}冊)",$"✨ Build remaining ({remaining:N0} left · {lastAiBookPagesRemaining:N0} books)")
                    : AppText.L($"✨ 未作成分を追加作成 (残り {remaining:N0}件)",$"✨ Build remaining AI index ({remaining:N0} left)");
                ToolTipService.SetToolTip(button,AppText.L($"作成済みの {f:N0} 件は自動でスキップし、未作成分だけを作成します。",$"Already indexed items ({f:N0}) are skipped automatically; only remaining items are built."));
                return;
            }
            if(lastAiBookPagesRemaining>0)
            {
                button.Content=AppText.L($"✨ 内部ページのAIデータを作成 ({lastAiBookPagesRemaining:N0}冊)",$"✨ Build book inner pages ({lastAiBookPagesRemaining:N0})");
                ToolTipService.SetToolTip(button,AppText.L("作成済みの表紙・文字データはスキップし、未作成の本・CBZの内部ページを作成します。","Already indexed covers/text are skipped; only unindexed book/CBZ inner pages are built."));
                return;
            }
        }
        button.Content=state is "cancelled" or "interrupted" or "failed"
            ? AppText.L("✨ 続きからAIデータを作成","✨ Continue AI index")
            : AppText.L("✨ AI検索データを作成","✨ Build AI search index");
        ToolTipService.SetToolTip(button,null);
    }

    private void UpdateFolderAIStatusUI()
    {
        if(FolderAIStatusText is null||FolderAIBuildButton is null||FolderAIProgressBar is null||FolderAIStatusDetail is null)return;
        if(lastAiStatusData is not {} statusData)
        {
            FolderAIStatusText.Text=AppText.L("AI検索データ: 確認中…","AI Index: Checking…");
            FolderAIStatusDetail.Visibility=Visibility.Collapsed;
            FolderAIBuildButton.Visibility=Visibility.Collapsed;
            FolderAIProgressBar.Visibility=Visibility.Collapsed;
            return;
        }
        var available=statusData["available"]?.GetValue<bool>()==true;
        var state=statusData["state"]?.GetValue<string>()??"idle";
        var running=state is "running" or "cancelling";
        var processed=statusData["processed"]?.GetValue<int>()??0;
        var total=statusData["total"]?.GetValue<int>()??0;
        var indexed=statusData["indexed"]?.GetValue<int>()??0;
        var reused=statusData["reused"]?.GetValue<int>()??0;
        var skipped=statusData["skipped"]?.GetValue<int>()??0;
        var errorText=AppText.TranslateBackend(statusData["error"]?.GetValue<string>()??"");
        FolderAIStatusText.Text=AISearchStatus.FolderSummary(available,state,processed,total,lastAiScopeInvalid,lastAiCovTarget,lastAiCovFresh,lastAiUnscopedPresentTotal,reused,indexed,lastAiBookPagesRemaining,lastAiBookTargetTotal,skipped,errorText,lastAiCovSkipped,lastAiBookPagesSkipped);
        var folderSkippedCount=lastAiCovSkipped>0?lastAiCovSkipped:(state=="complete"?skipped:0);
        var folderRemainingItems=lastAiCovTarget is int ct&&lastAiCovFresh is int cf
            ? Math.Max(0,ct-Math.Clamp(cf,0,Math.Max(0,ct))-Math.Clamp(lastAiCovSkipped,0,Math.Max(0,ct-Math.Clamp(cf,0,Math.Max(0,ct)))))
            : -1;
        var detail=lastAiScopeInvalid
            ? (string.IsNullOrWhiteSpace(lastAiScopeInvalidHint)?AppText.L("［⚙ 設定 → AI］で対象範囲を選び直して保存してください。","Open \"⚙ Settings → AI\" to re-save your search scope."):lastAiScopeInvalidHint)
            : state=="failed"&&!string.IsNullOrWhiteSpace(errorText)
            ? errorText
            : folderSkippedCount>0||lastAiBookPagesSkipped>0
            ? AppText.L($"スキップ {folderSkippedCount:N0} 件は［⚙ 設定 → AI検索］の「スキップされた作品・理由」で原因を確認・再試行できます。",$"{folderSkippedCount:N0} skipped item(s) can be checked and retried in Settings → AI Search.")
            : "";
        FolderAIStatusDetail.Text=detail;
        FolderAIStatusDetail.Visibility=string.IsNullOrWhiteSpace(detail)?Visibility.Collapsed:Visibility.Visible;
        FolderAIProgressBar.Visibility=running?Visibility.Visible:Visibility.Collapsed;
        FolderAIProgressBar.IsIndeterminate=total<=0;
        FolderAIProgressBar.Value=total>0?Math.Clamp(processed*100.0/total,0.0,100.0):0.0;
        if(state=="running")
        {
            FolderAIBuildButton.Content=AppText.L("中止","Cancel");
            FolderAIBuildButton.Style=ThemeStyle("DefaultButtonStyle");
            ToolTipService.SetToolTip(FolderAIBuildButton,null);
            FolderAIBuildButton.IsEnabled=!aiActionPending;
            FolderAIBuildButton.Visibility=Visibility.Visible;
        }
        else if(state=="cancelling")
        {
            FolderAIBuildButton.Content=AppText.L("中断中…","Canceling…");
            FolderAIBuildButton.Style=ThemeStyle("DefaultButtonStyle");
            ToolTipService.SetToolTip(FolderAIBuildButton,null);
            FolderAIBuildButton.IsEnabled=false;
            FolderAIBuildButton.Visibility=Visibility.Visible;
        }
        else if(available&&!lastAiScopeInvalid&&(folderRemainingItems>=0?(folderRemainingItems>0||lastAiBookPagesRemaining>0):(state is "cancelled" or "interrupted" or "failed" or "partial" or "idle")))
        {
            ConfigureAIBuildButton(FolderAIBuildButton,state);
            FolderAIBuildButton.Style=ThemeStyle("AccentButtonStyle");
            FolderAIBuildButton.IsEnabled=!aiActionPending;
            FolderAIBuildButton.Visibility=Visibility.Visible;
        }
        else
        {
            FolderAIBuildButton.Visibility=Visibility.Collapsed;
            ToolTipService.SetToolTip(FolderAIBuildButton,null);
        }
        if(running&&folderHubOpen)EnsureFolderAIPollTimer();
        else folderAiPollTimer?.Stop();
    }

    private void EnsureFolderAIPollTimer()
    {
        if(disposed)return;
        if(folderAiPollTimer is null)
        {
            folderAiPollTimer=DispatcherQueue.CreateTimer();
            folderAiPollTimer.Interval=TimeSpan.FromSeconds(1);
            folderAiPollTimer.Tick+=async (_,_)=>await RefreshFolderAIStatusAsync(fetchCoverage:false);
        }
        if(!folderAiPollTimer.IsRunning)folderAiPollTimer.Start();
    }

    private async Task RefreshFolderAIStatusAsync(bool fetchCoverage, bool force=false)
    {
        if((!force&&!fetchCoverage&&pollingFolderAi)||disposed||!folderHubOpen)return;
        var reqId=++folderAiLatestRequestId;
        pollingFolderAi=true;
        try
        {
            if(fetchCoverage||force)
            {
                folderAiLoadLifetime?.Cancel();
                folderAiLoadLifetime?.Dispose();
                folderAiLoadLifetime=new CancellationTokenSource();
            }
            var token=folderAiLoadLifetime?.Token??CancellationToken.None;
            if(await FetchAISummarySnapshotAsync(fetchCoverage,token)&&!disposed&&folderHubOpen)
                UpdateFolderAIStatusUI();
        }
        catch(OperationCanceledException){}
        catch(Exception ex)
        {
            AppLog.Error(ex);
            if(!disposed&&folderHubOpen&&FolderAIStatusText is not null&&lastAiStatusData is null)
                FolderAIStatusText.Text=AppText.L("AI検索データ: 状態を確認できません","AI Index: Status unavailable");
        }
        finally{if(reqId==folderAiLatestRequestId)pollingFolderAi=false;}
    }

    private async Task StartScopedAIIndexAsync(string? retrySkippedReason=null)
    {
        if(aiActionPending||disposed||dialogOpen||saving)return;
        aiActionPending=true;
        ApplySettingsAISnapshotToUI();
        UpdateFolderAIStatusUI();
        try
        {
            if(aiScope is null)await LoadAIScopeAsync();
            if(aiScope is null)
            {
                Notice(AppText.L("AI検索の対象範囲を確認してください","Check AI search scope"),aiScopeError,InfoBarSeverity.Warning);
                return;
            }
            var body=AIScopeRequests.Scoped(aiScope);
            if(retrySkippedReason is not null)body["retry_skipped_reason"]=retrySkippedReason;
            var started=await api.PostAsync("api/library/ai/index",body);
            ++aiSnapshotGeneration;
            folderAiLoadLifetime?.Cancel();
            folderAiLoadLifetime?.Dispose();
            folderAiLoadLifetime=null;
            lastAiStatusData=started;
            lastAiWasRunning=true;
            if(SearchMethod.FromIndex(lastMode).IsAI||similarityOrigin is not null)resultsNeedRefresh=true;
            if(settingsHubOpen)ApplySettingsAISnapshotToUI();
            if(folderHubOpen)UpdateFolderAIStatusUI();
        }
        catch(Exception ex){Failure(ex);}
        finally
        {
            aiActionPending=false;
            if(!disposed)
            {
                if(settingsHubOpen)ApplySettingsAISnapshotToUI();
                if(folderHubOpen)UpdateFolderAIStatusUI();
            }
        }
    }

    private async Task CancelActiveAIIndexAsync()
    {
        if(aiActionPending||disposed)return;
        aiActionPending=true;
        ApplySettingsAISnapshotToUI();
        UpdateFolderAIStatusUI();
        try
        {
            var job=lastAiStatusData?["job"]?.GetValue<string>();
            var jobId=lastAiStatusData?["job_id"]?.GetValue<string>();
            if(job is "book-pages" or "book-page-batch" or "book-pages-chunked"&&!string.IsNullOrEmpty(jobId))
                await api.PostAsync("api/library/ai/pages/cancel",new JsonObject{["job_id"]=jobId});
            else if(job=="library-continuation-v1"&&!string.IsNullOrEmpty(jobId))
                await api.Continuation.CancelAsync(jobId);
            else
                await api.PostAsync("api/library/ai/cancel",new JsonObject());
            if(settingsHubOpen)await PollSettingsAIStatusAsync(force:true);
            if(folderHubOpen)await RefreshFolderAIStatusAsync(fetchCoverage:false,force:true);
        }
        catch(Exception ex){Failure(ex);}
        finally
        {
            aiActionPending=false;
            if(!disposed)
            {
                if(settingsHubOpen)ApplySettingsAISnapshotToUI();
                if(folderHubOpen)UpdateFolderAIStatusUI();
            }
        }
    }

    private void SaveInstantViewerOptions(Func<string> statusMessageFactory)
    {
        var selectedLanguage=SettingsLanguageCombo?.SelectedIndex switch{1=>"ja",2=>"en",_=>"system"};
        var selectedTheme=SettingsThemeCombo.SelectedIndex switch{1=>"light",2=>"dark",_=>"system"};
        var openExternally=SettingsDoubleClickCheck.IsChecked==true;
        var openDetailsOnClick=SettingsClickOpenDetailsCheck?.IsChecked==true;
        var wheelUp=SettingsWheelCombo.SelectedIndex==1;
        var prevResolved=AppText.CurrentLanguage;
        ViewerOptions.SavePreferences(wheelUp,selectedTheme,ViewerOptions.Value.EnlargeSmallImages,openExternally,openDetailsOnClick,selectedLanguage);
        var nextResolved=AppText.Apply(selectedLanguage);
        MainWindow.Current.ApplyTheme(selectedTheme);
        if(prevResolved!=nextResolved)
        {
            MainWindow.Current.ApplyLanguage();
            ApplyLanguage();
            if(settingsHubOpen)_ = LoadSettingsStatusAsync();
        }
        RefreshThumbnailTooltips();
        SettingsInstantStatus.Text=statusMessageFactory();
    }

    private void ApplyLanguage()
    {
        UiText.Apply(this);
        for(var index=0;index<SearchMode.Items.Count;index++)
            if(SearchMode.Items[index] is ComboBoxItem option)
            {
                var hint=SearchModeDescription(index);
                ToolTipService.SetToolTip(option,hint);
                AutomationProperties.SetHelpText(option,hint);
            }
        if(tagReview is not null)UiText.Apply(tagReview);
        UpdateSearchMethod();
        UpdateLibraryHeading();
        UpdateSelectionSummaryDetails();
        if(settingsHubOpen)
        {
            MainViewTitle.Text=AppText.L("設定","Settings");
            if(SettingsAIIndexButton is not null)
                SettingsAIIndexButton.Content=AppText.L("詳細項目へ移動","Jump to AI details");
            if(currentSettingsCategory is "all" or "ai")_ = ActivateInlineAISettingsAsync();
            else if(inlineAiBuilt)DisposeInlineAISettings();
            if(currentSettingsCategory is "all" or "maintenance")_ = LoadLogViewerAsync();
        }
        if(folderHubOpen)
        {
            RenderFolderHub();
            UpdateFolderDraftState();
            UpdateFolderAIStatusUI();
        }
        if(shelfHubOpen&&!disposed)_ = ReloadShelfHubAsync();
        else if(resultSession is not null)RenderRows();
    }

    private void SettingsInstantCombo_Changed(object sender,SelectionChangedEventArgs e)
    {
        if(!ready||settingsPopulating||disposed||!settingsHubOpen)return;
        try{SaveInstantViewerOptions(()=>ReferenceEquals(sender,SettingsLanguageCombo)?AppText.L("✓ 表示言語を反映しました","✓ Display language updated"):AppText.L("✓ 表示・操作設定を反映しました","✓ Display and control settings updated"));}
        catch(Exception ex){SettingsInstantStatus.Text=AppText.L("保存できません: ","Failed to save: ")+ex.Message;}
    }

    private async void SettingsInstantPreference_Changed(object sender,RoutedEventArgs e)
    {
        if(!ready||settingsPopulating||disposed||!settingsHubOpen)return;
        if(ReferenceEquals(sender,SettingsDoubleClickCheck)||ReferenceEquals(sender,SettingsClickOpenDetailsCheck))
        {
            try{SaveInstantViewerOptions(()=>ReferenceEquals(sender,SettingsClickOpenDetailsCheck)?AppText.L("✓ 作品クリック時の詳細表示を反映しました","✓ Open details on click updated"):AppText.L("✓ 閲覧設定を反映しました","✓ Viewing settings updated"));}
            catch(Exception ex){SettingsInstantStatus.Text=AppText.L("保存できません: ","Failed to save: ")+ex.Message;}
            return;
        }
        if(ReferenceEquals(sender,SettingsVerifyAIRuntimeCheck))
        {
            var enabled=SettingsVerifyAIRuntimeCheck.IsChecked==true;
            if(savedVerificationState is bool prev&&prev==enabled)return;
            SettingsVerifyAIRuntimeCheck.IsEnabled=false;
            try
            {
                await api.PostAsync("api/library/ai/runtime-verification",new System.Text.Json.Nodes.JsonObject{["enabled"]=enabled});
                savedVerificationState=enabled;
                SettingsInstantStatus.Text=enabled?AppText.L("✓ 起動時AIチェックを有効にしました（次回起動から）","✓ Startup AI check enabled (next launch)"):AppText.L("✓ 起動時AIチェックを簡略化しました（次回起動から）","✓ Startup AI check streamlined (next launch)");
            }
            catch(Exception ex)
            {
                SettingsInstantStatus.Text=AppText.L("保存できません: ","Failed to save: ")+ex.Message;
                settingsPopulating=true;
                try{SettingsVerifyAIRuntimeCheck.IsChecked=savedVerificationState??true;}
                finally{settingsPopulating=false;}
            }
            finally{if(!disposed&&SettingsVerifyAIRuntimeCheck is not null)SettingsVerifyAIRuntimeCheck.IsEnabled=true;}
        }
    }

    private async void SettingsCategory_Click(object sender,RoutedEventArgs e)
    {
        if(sender is Button {Tag:string cat})
        {
            if(cat is not ("all" or "ai")&&currentSettingsCategory is ("all" or "ai")&&!await ConfirmDiscardInlineAISettingsAsync())return;
            SetSettingsCategory(cat);
        }
    }

    private async Task<bool> ConfirmDiscardInlineAISettingsAsync()
    {
        if(!HasUnsavedInlineAISettingsChanges()||dialogOpen||disposed)return true;
        dialogOpen=true;
        try
        {
            var dlg=new ContentDialog
            {
                XamlRoot=XamlRoot,RequestedTheme=ActualTheme,
                Title=AppText.L("未保存の変更があります","Unsaved AI settings"),
                Content=new TextBlock{Text=AppText.L("「モデル」「メモリと速度」または「対象範囲」に未保存の変更があります。破棄して移動しますか？","You have unsaved changes in AI model, speed/memory, or search scope. Discard changes and leave?"),TextWrapping=TextWrapping.Wrap},
                PrimaryButtonText=AppText.L("破棄して移動","Discard & leave"),
                CloseButtonText=AppText.L("このまま編集","Keep editing"),
                DefaultButton=ContentDialogButton.Close
            };
            return await dlg.ShowAsync()==ContentDialogResult.Primary;
        }
        finally{dialogOpen=false;}
    }

    private async void CloseSettings_Click(object sender,RoutedEventArgs e)
    {
        if(!ready||disposed||dialogOpen||saving)return;
        if(!await ConfirmDiscardInlineAISettingsAsync())return;
        if(!await transitions.WaitAsync(0))return;
        var needLoad=false;
        var reuseSession=false;
        try
        {
            RememberCurrentLocation();
            CloseSettingsHubCore();
            RestoreNavigation();
            UpdateSearchMethod();
            UpdateLibraryHeading();
            reuseSession=CanRestoreLoadedResultSession(page,out var pageInLoadedWindow);
            if(reuseSession&&pageInLoadedWindow)
            {
                RestoreLoadedLibraryView();
                RecordNavigationLocation();
            }
            else
            {
                needLoad=true;
            }
        }
        finally{transitions.Release();}
        if(needLoad&&!disposed)await LoadAsync(reuseSession:reuseSession);
    }

    private async void SettingsAIBuild_Click(object sender,RoutedEventArgs e)=>await StartScopedAIIndexAsync();
    private async void SettingsAICancel_Click(object sender,RoutedEventArgs e)=>await CancelActiveAIIndexAsync();
    private void SettingsAISkipView_Click(object sender,RoutedEventArgs e)=>JumpToInlineAISection("skipped");
    private async void SettingsAISkipRetry_Click(object sender,RoutedEventArgs e)=>await RetrySkippedItemsAsync();
    private async void FolderAIBuild_Click(object sender,RoutedEventArgs e)
    {
        if(lastAiStatusData?["state"]?.GetValue<string>()=="running")await CancelActiveAIIndexAsync();
        else await StartScopedAIIndexAsync();
    }
    private async void FolderAISettings_Click(object sender,RoutedEventArgs e)=>await OpenSettingsAsync("ai");

    private async void SettingsGettingStarted_Click(object sender,RoutedEventArgs e)=>await OpenGettingStartedGuideAsync(fromSettings:true);
    private void SettingsAIIndex_Click(object sender,RoutedEventArgs e)=>JumpToInlineAISection("details");
    private void SettingsAIMediaPrep_Click(object sender,RoutedEventArgs e)=>JumpToInlineAISection("media");
    private void JumpToInlineAISection(string target)
    {
        if(currentSettingsCategory is "all" or "ai")ScrollInlineAISettingsTo(target);
        else SetSettingsCategory("ai",target);
    }
    private async Task LoadLogViewerAsync(string? preferFile=null)
    {
        if(disposed||SettingsLogFileCombo is null||SettingsMaxLogSizeCombo is null||SettingsLogUsageText is null||SettingsLogStatusText is null||SettingsLogContentBox is null)return;
        try
        {
            var data=await api.GetAsync("api/library/logs");
            if(disposed)return;
            UpdateLogOverviewUi(data);
            var targetId=preferFile;
            if(string.IsNullOrEmpty(targetId))targetId=selectedLogFileId;
            if(!SettingsLogFileCombo.Items.OfType<ComboBoxItem>().Any(x=>x.Tag as string==targetId))
                targetId=SettingsLogFileCombo.Items.OfType<ComboBoxItem>().FirstOrDefault()?.Tag as string??"";
            logViewerPopulating=true;
            try
            {
                SettingsLogFileCombo.SelectedItem=SettingsLogFileCombo.Items.OfType<ComboBoxItem>().FirstOrDefault(x=>x.Tag as string==targetId)??SettingsLogFileCombo.Items.FirstOrDefault();
            }
            finally{logViewerPopulating=false;}
            var activeId=(SettingsLogFileCombo.SelectedItem as ComboBoxItem)?.Tag as string??"";
            if(!string.IsNullOrEmpty(activeId))await ReadLogFileAsync(activeId);
            else {SettingsLogContentBox.Text="";SettingsLogStatusText.Text=AppText.L("表示できるログファイルはまだありません。","No log files available yet.");}
        }
        catch(Exception ex)
        {
            if(SettingsLogStatusText is not null)SettingsLogStatusText.Text=AppText.L("ログ一覧を取得できません: ","Could not load log list: ")+AppText.TranslateBackend(ex.Message);
        }
    }
    private void UpdateLogOverviewUi(JsonNode data)
    {
        if(SettingsMaxLogSizeCombo is null||SettingsLogUsageText is null||SettingsLogFileCombo is null)return;
        var maxMb=data["max_log_mb"]?.GetValue<int>()??ViewerOptions.Value.MaxLogMb;
        var totalBytes=data["total_bytes"]?.GetValue<long>()??0;
        SettingsLogUsageText.Text=AppText.L($"現在のログ合計: {FormatLogBytes(totalBytes)} / 上限 {maxMb} MB（上限を超えると古いセッションから自動削除されます）",$"Current log total: {FormatLogBytes(totalBytes)} / limit {maxMb} MB (older sessions are pruned automatically)");
        logViewerPopulating=true;
        try
        {
            var match=SettingsMaxLogSizeCombo.Items.OfType<ComboBoxItem>().FirstOrDefault(x=>int.TryParse(x.Tag?.ToString(),out var v)&&v==maxMb);
            if(match is null)
            {
                match=new ComboBoxItem{Content=$"{maxMb} MB",Tag=maxMb.ToString()};
                SettingsMaxLogSizeCombo.Items.Add(match);
            }
            SettingsMaxLogSizeCombo.SelectedItem=match;
            var prevTag=(SettingsLogFileCombo.SelectedItem as ComboBoxItem)?.Tag as string??selectedLogFileId;
            SettingsLogFileCombo.Items.Clear();
            if(data["files"] is JsonArray arr)
            {
                foreach(var node in arr)
                {
                    if(node is not JsonObject f)continue;
                    var id=f["id"]?.GetValue<string>()??"";
                    var sz=f["size_bytes"]?.GetValue<long>()??0;
                    var mtime=f["modified_at"]?.GetValue<string>()??"";
                    var active=f["active"]?.GetValue<bool>()==true;
                    var label=$"{id}  ({FormatLogBytes(sz)} · {mtime}"+(active?AppText.L(" · 今回実行中"," · current"):")")+ (active?")":"");
                    SettingsLogFileCombo.Items.Add(new ComboBoxItem{Content=label,Tag=id});
                }
            }
            if(!string.IsNullOrEmpty(prevTag))
                SettingsLogFileCombo.SelectedItem=SettingsLogFileCombo.Items.OfType<ComboBoxItem>().FirstOrDefault(x=>x.Tag as string==prevTag);
        }
        finally{logViewerPopulating=false;}
    }
    private static string FormatLogBytes(long bytes)=>bytes<1024?$"{bytes} B":bytes<1024*1024?$"{bytes/1024.0:F1} KB":$"{bytes/(1024.0*1024.0):F2} MB";
    private long logReadGeneration;
    private async Task ReadLogFileAsync(string fileId)
    {
        if(disposed||SettingsLogContentBox is null||SettingsLogStatusText is null||string.IsNullOrEmpty(fileId))return;
        selectedLogFileId=fileId;
        var gen=++logReadGeneration;
        try
        {
            var data=await api.GetAsync($"api/library/logs/read?file={Uri.EscapeDataString(fileId)}&max_bytes=131072");
            if(disposed||gen!=logReadGeneration||!string.Equals(selectedLogFileId,fileId,StringComparison.Ordinal))return;
            var sz=data["size_bytes"]?.GetValue<long>()??0;
            var trunc=data["truncated"]?.GetValue<bool>()==true;
            var content=data["content"]?.GetValue<string>()??"";
            SettingsLogContentBox.Text=string.IsNullOrEmpty(content)?AppText.L("（このログはまだ空です）","(This log file is currently empty)"):content;
            SettingsLogStatusText.Text=trunc
                ? AppText.L($"{fileId} の最新部分を表示中（全体 {FormatLogBytes(sz)}）",$"Showing latest tail of {fileId} (total {FormatLogBytes(sz)})")
                : AppText.L($"{fileId} を表示中（{FormatLogBytes(sz)}）",$"Viewing {fileId} ({FormatLogBytes(sz)})");
        }
        catch(Exception ex){if(!disposed&&gen==logReadGeneration)SettingsLogStatusText.Text=AppText.L("ログを読み込めません: ","Could not read log: ")+AppText.TranslateBackend(ex.Message);}
    }
    private async void SettingsMaxLogSize_Changed(object sender,SelectionChangedEventArgs e)
    {
        if(!ready||logViewerPopulating||disposed||!settingsHubOpen)return;
        if(SettingsMaxLogSizeCombo?.SelectedItem is not ComboBoxItem item||!int.TryParse(item.Tag?.ToString(),out var maxMb))return;
        try
        {
            ViewerOptions.SaveMaxLogMb(maxMb);
            var res=await api.PostAsync("api/library/logs/config",new JsonObject{["max_log_mb"]=maxMb});
            UpdateLogOverviewUi(res);
            var pruned=res["pruned_files"]?.GetValue<int>()??0;
            if(SettingsLogStatusText is not null)
                SettingsLogStatusText.Text=pruned>0
                    ? AppText.L($"✓ ログ上限を {maxMb} MB に設定し、古いログ {pruned} 件を整理しました。",$"✓ Set log limit to {maxMb} MB and pruned {pruned} old file(s).")
                    : AppText.L($"✓ ログ上限を {maxMb} MB に保存しました。",$"✓ Saved log limit ({maxMb} MB).");
            var activeId=(SettingsLogFileCombo?.SelectedItem as ComboBoxItem)?.Tag as string??"";
            if(!string.IsNullOrEmpty(activeId))await ReadLogFileAsync(activeId);
        }
        catch(Exception ex){if(SettingsLogStatusText is not null)SettingsLogStatusText.Text=AppText.L("ログ設定を保存できません: ","Failed to save log limit: ")+AppText.TranslateBackend(ex.Message);}
    }
    private async void SettingsPruneLogs_Click(object sender,RoutedEventArgs e)
    {
        if(disposed)return;
        try
        {
            var res=await api.PostAsync("api/library/logs/prune",new JsonObject{["clear_old"]=true});
            UpdateLogOverviewUi(res);
            var pruned=res["pruned_files"]?.GetValue<int>()??0;
            if(SettingsLogStatusText is not null)
                SettingsLogStatusText.Text=AppText.L($"✓ 古いログを整理しました（削除 {pruned} 件）。",$"✓ Cleaned up old logs ({pruned} removed).");
            var activeId=(SettingsLogFileCombo?.SelectedItem as ComboBoxItem)?.Tag as string??SettingsLogFileCombo?.Items.OfType<ComboBoxItem>().FirstOrDefault()?.Tag as string??"";
            if(!string.IsNullOrEmpty(activeId))await ReadLogFileAsync(activeId);
        }
        catch(Exception ex){if(SettingsLogStatusText is not null)SettingsLogStatusText.Text=AppText.L("ログを整理できません: ","Could not clean up logs: ")+AppText.TranslateBackend(ex.Message);}
    }
    private async void SettingsLogFile_Changed(object sender,SelectionChangedEventArgs e)
    {
        if(logViewerPopulating||disposed||!settingsHubOpen)return;
        if(SettingsLogFileCombo?.SelectedItem is ComboBoxItem {Tag:string id}&&!string.IsNullOrEmpty(id))await ReadLogFileAsync(id);
    }
    private async void SettingsReloadLog_Click(object sender,RoutedEventArgs e)
    {
        var activeId=(SettingsLogFileCombo?.SelectedItem as ComboBoxItem)?.Tag as string;
        await LoadLogViewerAsync(activeId);
    }
    private void SettingsCopyLog_Click(object sender,RoutedEventArgs e)
    {
        if(SettingsLogContentBox is null||string.IsNullOrEmpty(SettingsLogContentBox.Text))return;
        var pkg=new Windows.ApplicationModel.DataTransfer.DataPackage();
        pkg.SetText(DiagnosticsReport.RedactText(SettingsLogContentBox.Text));
        Windows.ApplicationModel.DataTransfer.Clipboard.SetContent(pkg);
        if(SettingsLogStatusText is not null)SettingsLogStatusText.Text=AppText.L("✓ 表示中のログをクリップボードにコピーしました（ユーザー名・トークン等はマスク済み）","✓ Copied visible log to clipboard (user paths and tokens redacted)");
    }
    private void SettingsOpenLogFolder_Click(object sender,RoutedEventArgs e)
    {
        try
        {
            var dir=AppLog.DirectoryForSession();
            if(!string.IsNullOrEmpty(dir))
            {
                System.IO.Directory.CreateDirectory(dir);
                System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo{FileName=dir,UseShellExecute=true});
            }
        }
        catch(Exception ex){if(SettingsLogStatusText is not null)SettingsLogStatusText.Text=AppText.L("ログフォルダを開けません: ","Could not open log folder: ")+ex.Message;}
    }
    private async void SettingsAIDownloadTagger_Click(object sender,RoutedEventArgs e)
    {
        await OpenAIDownloadDialogAsync(preferRole:"tagger");
        if(!disposed&&settingsHubOpen)await LoadSettingsStatusAsync();
    }
    private async void SettingsAIEnvironment_Click(object sender,RoutedEventArgs e)
    {
        await OpenAIAutoEnvironmentDialogAsync(fromSettings:true);
        if(!disposed&&settingsHubOpen)await LoadSettingsStatusAsync();
    }
    private async void SettingsAISetupPlan_Click(object sender,RoutedEventArgs e)
    {
        await OpenAISetupPlanAsync();
        if(!disposed&&settingsHubOpen)await LoadSettingsStatusAsync();
    }
    private async void SettingsOpenFolders_Click(object sender,RoutedEventArgs e)=>await OpenFolderHubAsync();
    private async void SettingsOpenShelves_Click(object sender,RoutedEventArgs e)=>await OpenShelfHubAsync();
    private void SettingsRelatedTerms_Click(object sender,RoutedEventArgs e)=>RelatedTerms_Click(sender,e);
    private async void SettingsClearHistory_Click(object sender,RoutedEventArgs e)=>await DeleteHistoryAsync();
    private async void SettingsBackup_Click(object sender,RoutedEventArgs e)=>await OpenBackupDialogAsync(fromSettings:true);
    private async void SettingsDiagnostics_Click(object sender,RoutedEventArgs e)=>await OpenDiagnosticsDialogAsync(fromSettings:true);
    private async void SettingsRuntimeCache_Click(object sender,RoutedEventArgs e)=>await OpenRuntimeCacheDialogAsync(fromSettings:true);
    private async Task OpenRecoveryGuideDialogAsync(bool fromBackup=false,bool fromSettings=false)
    {
        if(!ready||disposed||dialogOpen||!await transitions.WaitAsync(0))return;
        dialogOpen=true;bool returnToBackup=false;
        try
        {
            var panel=new StackPanel{Spacing=12};
            panel.Children.Add(new TextBlock{Text=AppText.L("アプリが起動する場合","If the app launches"),Style=(Style)Application.Current.Resources["BodyStrongTextBlockStyle"]});
            panel.Children.Add(new TextBlock
            {
                Text=AppText.L(
                    "同じ画面の「バックアップから復元」から復元できます。新しい保存先で検証され、元のライブラリと元ファイルは残ります。自動再起動は対応した配布版の Aredoko.exe から起動した場合に利用できます。\n\n"+
                    "バックアップにはライブラリ情報と、選択した設定・履歴・読書位置・AI検索データが含まれます。元の画像・動画、モデル、Python環境、サムネイルキャッシュは含みません。",
                    "You can restore from \"Restore from backup\" on the same screen. The backup is verified in a new destination while keeping your original library and files intact. Automatic restart is supported when launched via Aredoko.exe.\n\n"+
                    "Backups contain library metadata and selected settings, history, reading positions, and AI search data. Original images/videos, models, Python environment, and thumbnail caches are not included."),
                TextWrapping=TextWrapping.Wrap
            });
            var offline=new Expander{Header=AppText.L("起動できない場合","If the app cannot launch"),HorizontalAlignment=HorizontalAlignment.Stretch,Content=new TextBlock
            {
                Text=AppText.L(
                    "アプリを終了してから、復旧ツールで新しい復元先を指定してください。既存のDBや元のメディアへ上書きしないでください。\n\n"+
                    "バックアップ例：\npython tools/backup_library.py backup --catalog <catalog.sqlite> --output <新バックアップ先>\n\n"+
                    "復元例：\npython tools/backup_library.py restore --bundle <バックアップ先> --output <新復元先>\n\n"+
                    "破損したAI検索データを除いて復元する場合は --without-ai を指定します。CLIを使用できる環境が必要です。",
                    "Close the app, then specify a new restore destination using the recovery tool. Do not overwrite an existing DB or original media.\n\n"+
                    "Backup example:\npython tools/backup_library.py backup --catalog <catalog.sqlite> --output <new_backup_dir>\n\n"+
                    "Restore example:\npython tools/backup_library.py restore --bundle <backup_dir> --output <new_restore_dir>\n\n"+
                    "Pass --without-ai to restore without damaged AI search data. Requires a Python CLI environment."),
                TextWrapping=TextWrapping.Wrap
            }};
            AutomationProperties.SetAutomationId(offline,"BackupRecoveryAdvanced");panel.Children.Add(offline);
            var dialog=new ContentDialog{XamlRoot=XamlRoot,RequestedTheme=ActualTheme,Title=AppText.L("復元の手順","Recovery instructions"),CloseButtonText=AppText.L("閉じる","Close"),Content=panel};
            if(fromBackup)
            {
                var backBtn=new Button{Content=AppText.L("バックアップと復元へ戻る","Back to Backup & Restore"),HorizontalAlignment=HorizontalAlignment.Left};
                AutomationProperties.SetAutomationId(backBtn,"BtnBackToBackup");
                backBtn.Click+=(_,_)=>{returnToBackup=true;dialog.Hide();};
                panel.Children.Add(backBtn);
            }
            AutomationProperties.SetAutomationId(dialog,"BackupGuideDialog");
            var closedTcs = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
            dialog.Closed += (_, _) => closedTcs.TrySetResult(true);
            await dialog.ShowAsync();
            await Task.WhenAny(closedTcs.Task, Task.Delay(500));
        }
        catch(Exception ex){Failure(ex);}
        finally{dialogOpen=false;transitions.Release();RestoreNavigation();}
        if(returnToBackup&&!disposed)await OpenBackupDialogAsync(fromSettings:fromSettings);
    }
    private async Task OpenDiagnosticsDialogAsync(bool fromSettings=false)
    {
        if(!ready||disposed||dialogOpen||!await transitions.WaitAsync(0))return;
        dialogOpen=true;bool returnToSettings=false;
        try
        {
            System.Text.Json.Nodes.JsonNode? aiStatus = null;
            try { aiStatus = await api.GetAsync("api/library/ai/status"); } catch { }
            int termCount = -1;
            try { termCount = RelatedTerms.ParseList(await api.GetAsync("api/library/terms")).Count; } catch { }
            var shelfCount = knownShelves is not null ? knownShelves.Count : -1;
            var build=AppBuildIdentity.FromAssembly(typeof(App).Assembly,AppContext.BaseDirectory);
            var report=DiagnosticsReport.Generate(aiStatus,aiScope,knownRoots,shelfCount,termCount,ActualTheme.ToString(),
                appVersion:build.Version,basicRuntime:api.BasicRuntime)
                +"\n"+build.ToDiagnosticText();

            var panel=new StackPanel{Spacing=12};
            var txt = new TextBox
            {
                IsReadOnly = true,
                AcceptsReturn = true,
                Text = report,
                TextWrapping = TextWrapping.Wrap,
                Height = 280,
                FontFamily = new Microsoft.UI.Xaml.Media.FontFamily("Consolas, Cascadia Code, monospace")
            };
            AutomationProperties.SetAutomationId(txt, "TxtDiagnostics");
            panel.Children.Add(txt);

            var copyStatus = new TextBlock { TextWrapping = TextWrapping.Wrap, Visibility = Visibility.Collapsed, Style = (Style)Resources["MediaMetadataStyle"] };
            AutomationProperties.SetAutomationId(copyStatus, "TxtDiagnosticsStatus");
            var copyBtn = new Button { Content = AppText.L("診断情報をコピー","Copy diagnostics"), HorizontalAlignment = HorizontalAlignment.Left, Style = (Style)Application.Current.Resources["AccentButtonStyle"] };
            AutomationProperties.SetAutomationId(copyBtn, "BtnCopyDiagnostics");
            copyBtn.Click += (_, _) =>
            {
                var package = new Windows.ApplicationModel.DataTransfer.DataPackage();
                package.SetText(report);
                Windows.ApplicationModel.DataTransfer.Clipboard.SetContent(package);
                copyStatus.Text = AppText.L("✓ 診断情報をクリップボードにコピーしました。外部への自動送信は行われません。","✓ Diagnostics copied to clipboard. Nothing is sent automatically.");
                copyStatus.Visibility = Visibility.Visible;
            };
            var actions=new Grid{ColumnSpacing=8};
            actions.ColumnDefinitions.Add(new ColumnDefinition{Width=new GridLength(1,GridUnitType.Star)});
            actions.ColumnDefinitions.Add(new ColumnDefinition{Width=GridLength.Auto});
            var copyRow=new StackPanel{Orientation=Orientation.Horizontal,Spacing=8};
            copyRow.Children.Add(copyBtn);
            copyRow.Children.Add(new TextBlock{Text=AppText.L("共有前に内容を確認","Review contents before sharing"),VerticalAlignment=VerticalAlignment.Center,TextWrapping=TextWrapping.Wrap,Style=(Style)Resources["MediaMetadataStyle"]});
            actions.Children.Add(copyRow);
            panel.Children.Add(actions);
            panel.Children.Add(copyStatus);

            var dialog=new ContentDialog{XamlRoot=XamlRoot,RequestedTheme=ActualTheme,Title=AppText.L("診断情報","Diagnostics"),CloseButtonText=AppText.L("閉じる","Close"),Content=panel};
            if(fromSettings)
            {
                var backBtn=new Button{Content=AppText.L("設定へ戻る","Back to Settings")};
                AutomationProperties.SetAutomationId(backBtn,"BtnBackToSettings");
                backBtn.Click+=(_,_)=>{returnToSettings=true;dialog.Hide();};
                Grid.SetColumn(backBtn,1);
                actions.Children.Add(backBtn);
            }
            AutomationProperties.SetAutomationId(dialog,"DiagnosticsDialog");
            var closedTcs = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
            dialog.Closed += (_, _) => closedTcs.TrySetResult(true);
            await dialog.ShowAsync();
            await Task.WhenAny(closedTcs.Task, Task.Delay(500));
        }
        catch(Exception ex){Failure(ex);}
        finally{dialogOpen=false;transitions.Release();RestoreNavigation();}
        if(returnToSettings&&!disposed)await OpenSettingsAsync();
    }
}
