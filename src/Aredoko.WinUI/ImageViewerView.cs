using Aredoko.Core;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Media.Imaging;
using Windows.System;
using System.Runtime.InteropServices.WindowsRuntime;

namespace Aredoko_WinUI;

// Hallmark · pre-emit critique: P4 H4 E4 S4 R5 V3 (native component scope).
// Existing Fluent tokens/states; image first, compact chrome, no page macrostructure.
// One bounded display image and one loading pipeline; never opens a source path.
internal sealed class ImageViewerView : Grid, IDisposable, IViewerWindowTitle
{
    private bool actualPixels;
    private readonly LibraryApi api;
    private readonly ImageViewerSequence sequence;
    private readonly Func<int, int, CancellationToken, Task<ResultNeighbor?>>? visualNeighbor;
    private readonly Func<int, CancellationToken, Task<ResultNeighbor?>>? visualAtOrdinal;
    private readonly ViewerFavoriteAction favorite;
    private bool visualPrevExhausted, visualNextExhausted;
    public event Action<int,bool,bool>? FavoriteChanged;
    public Task FlushFavoriteAsync()=>favorite.FlushAsync();
    private readonly CancellationTokenSource lifetime = new();
    private readonly ViewerChromeController hideTimer;
    private readonly Microsoft.UI.Dispatching.DispatcherQueueTimer animTimer;
    private readonly Microsoft.UI.Dispatching.DispatcherQueueTimer scrubTimer;
    private readonly Border toolbarHost = new() { VerticalAlignment = VerticalAlignment.Bottom, HorizontalAlignment = HorizontalAlignment.Center, RequestedTheme = ElementTheme.Dark };
    private readonly Button settings = IconButton(Symbol.Setting);
    private bool menuOpen, updatingScrubber, scrubberDragging;
    private int scrubTargetOrdinal;
    private int? pendingScrubOrdinal;
    public string WindowTitle=>$"{sequence.Current.Title}（{sequence.Position+1}/{sequence.Count}）— Aredoko";
    public event Action<string>? TitleChanged;
    private bool keyboardChrome, failed;
    public event Action<int>? ContentOpened;
    public event Action<int,int>? CurrentItemChanged;
    public event EventHandler? CloseRequested;
    public event Action? EditDetailsRequested;
    public event Action? ToggleMaximizeRequested;
    public event Action<int>? FindSimilarRequested;
    public event Func<ResultNeighbor, int, Task>? NavigateToItemRequested;
    private CancellationTokenSource? request;
    private CancellationTokenSource? preloadCts;
    private ViewerImageCodec.NativeAnimation? nativeAnimation;
    private readonly ViewerPageCache<int,BitmapImage> staticCache=new(3,96*1024*1024);
    private AnimationStream? animationStream;
    private CancellationTokenSource? animationRequest;
    private readonly Queue<AnimationFrame> animationFrames = new();
    private WriteableBitmap? animationBitmap;
    private bool animationFetching, animationWaiting, animationDone;
    private readonly AnimationPlaybackClock animationClock=new();
    private int animationWidth, animationHeight;
    private readonly Grid canvas = new();
    private readonly Image image = new() { Stretch = Stretch.Uniform, HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center };
    private double imageWidth = 1, imageHeight = 1;
    private readonly ScrollViewer viewport = new()
    {
        ZoomMode = ZoomMode.Enabled, MinZoomFactor = 1, MaxZoomFactor = 4, IsTabStop = true,
        HorizontalScrollBarVisibility = ScrollBarVisibility.Auto, VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
        HorizontalContentAlignment = HorizontalAlignment.Center, VerticalContentAlignment = VerticalAlignment.Center,
        RequestedTheme = ElementTheme.Dark
    };
    private readonly Button previous = IconButton(Symbol.Back);
    private readonly Button next = IconButton(Symbol.Forward);
    private readonly Button zoomOut = IconButton(Symbol.ZoomOut);
    private readonly Button zoomIn = IconButton(Symbol.ZoomIn);
    private readonly Button fit = IconButton(Symbol.FullScreen);
    private readonly Button actualSize=ViewerChromeController.PillTextButton("1:1");
    private readonly Button retry = IconButton(Symbol.Refresh);
    private readonly Button editDetails = IconButton(Symbol.Edit);
    private readonly Microsoft.UI.Xaml.Controls.Primitives.ToggleButton pinButton;
    private readonly Action syncPin;
    private readonly Slider sequenceScrubber = new() { Minimum = 1, Maximum = 1, Value = 1, SmallChange = 1, LargeChange = 5, StepFrequency = 1, IsThumbToolTipEnabled = false };
    private readonly Border scrubberHost;
    private readonly TextBlock title = new() { TextTrimming = TextTrimming.CharacterEllipsis, VerticalAlignment = VerticalAlignment.Center };
    private readonly TextBlock count = new() { VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(4, 0, 4, 0) };
    private readonly TextBlock zoom = new() { Text = "100%", VerticalAlignment = VerticalAlignment.Center };
    private readonly TextBlock status = new() { Visibility = Visibility.Collapsed, TextWrapping = TextWrapping.Wrap, HorizontalAlignment = HorizontalAlignment.Center };
    private bool busy, disposed, loaded, navigating;
    private int version;

    public ImageViewerView(LibraryApi api, ImageViewerSequence sequence,ResultSession? favoriteSession=null, Func<int, int, CancellationToken, Task<ResultNeighbor?>>? visualNeighbor = null, Func<int, CancellationToken, Task<ResultNeighbor?>>? visualAtOrdinal = null)
    {
        this.api = api; this.sequence = sequence; this.visualNeighbor = visualNeighbor; this.visualAtOrdinal = visualAtOrdinal;
        favorite=new(favoriteSession,message=>ViewerNotice.Set(status,message));
        favorite.Attach();favorite.Changed+=(id,value,kept)=>FavoriteChanged?.Invoke(id,value,kept);
        favorite.ReturnRequested+=()=>CloseRequested?.Invoke(this,EventArgs.Empty);
        favorite.StateChanged+=()=>
        {
            if(favorite.IsSaving)ShowChrome();
            UpdateControls();
            hideTimer?.RefreshHoverHint();
            if(!disposed&&!favorite.IsSaving&&!navigating&&pendingScrubOrdinal is int queued)
            {
                pendingScrubOrdinal=null;
                if(queued!=sequence.Position)_=JumpToOrdinalAsync(queued);
            }
        };
        hideTimer = new(this,toolbarHost,viewport,()=>keyboardChrome||menuOpen||scrubberDragging||favorite.IsSaving);
        animTimer = DispatcherQueue.CreateTimer(); animTimer.IsRepeating = false;
        animTimer.Tick += (_, _) => AdvanceAnimationFrame();
        scrubTimer = DispatcherQueue.CreateTimer(); scrubTimer.Interval = TimeSpan.FromMilliseconds(80); scrubTimer.IsRepeating = false;
        scrubTimer.Tick += async (_, _) =>
        {
            if (scrubberDragging) return;
            await JumpToOrdinalAsync(scrubTargetOrdinal);
        };
        scrubberHost = ViewerChromeController.WrapScrubber(sequenceScrubber, 160);
        scrubberHost.Visibility = sequence.Count > 1 && (!sequence.IsSession || visualAtOrdinal is not null) ? Visibility.Visible : Visibility.Collapsed;
        (pinButton, syncPin) = ViewerChromeController.CreatePinButton("ImagePinToolbar", () => { hideTimer.SyncPinState(); hideTimer.RefreshHoverHint(); }, ex => { ViewerNotice.Set(status, AppText.L("設定を保存できませんでした。", "Could not save settings.")); AppLog.Error(ex); });
        ViewerChromeController.StyleFloatingPill(toolbarHost);
        viewport.Style = (Style)Application.Current.Resources["ImageViewerCanvasStyle"];
        canvas.Children.Add(image); viewport.Content = canvas; Children.Add(viewport);
        ViewerInputGestures.AttachPan(viewport);
        viewport.SizeChanged += (_, _) => { FitImage(); UpdateControls(); };
        viewport.ViewChanged += (_, _) => UpdateControls();
        ViewerChromeController.StylePillButton(favorite.Button);
        var actions = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 4, HorizontalAlignment = HorizontalAlignment.Center };
        foreach (var control in new UIElement[] { fit, actualSize, zoomOut, zoomIn, zoom, ViewerChromeController.Divider(), previous, count, next, scrubberHost, ViewerChromeController.Divider(), favorite.Button, editDetails, retry, settings, pinButton }) actions.Children.Add(control);
        Identify(sequenceScrubber, "ImageSequenceSeek", AppText.L("作品位置の移動", "Go to item"));
        sequenceScrubber.AddHandler(PointerPressedEvent, new PointerEventHandler((_, _) => { scrubberDragging = true; scrubTimer.Stop(); hideTimer.Show(); }), true);
        sequenceScrubber.AddHandler(PointerReleasedEvent, new PointerEventHandler((_, _) => FinishScrubDrag()), true);
        sequenceScrubber.PointerCaptureLost += (_, _) => FinishScrubDrag();
        sequenceScrubber.PointerCanceled += (_, _) => FinishScrubDrag();
        sequenceScrubber.ValueChanged += (_, _) =>
        {
            if (updatingScrubber || disposed || sequence.Count <= 1) return;
            scrubTargetOrdinal = Math.Clamp((int)Math.Round(sequenceScrubber.Value) - 1, 0, sequence.Count - 1);
            if (scrubberDragging) { count.Text = $"{scrubTargetOrdinal + 1} / {sequence.Count}"; return; }
            scrubTimer.Stop(); scrubTimer.Start();
        };
        Identify(favorite.Button,"ImageFavorite",AppText.L("お気に入りを読み込み中", "Loading favorite state"));
        Identify(editDetails,"ImageEditDetails",AppText.L("詳細で編集", "Edit in details"));
        editDetails.Click+=(_,_)=>EditDetailsRequested?.Invoke();
        toolbarHost.Child=actions;Children.Add(toolbarHost);ViewerChromeController.AttachNotices(this,76,status);
        title.Style = count.Style = zoom.Style = status.Style = (Style)Application.Current.Resources["CaptionTextBlockStyle"];
        ViewerChromeController.FixNumericSlot(zoom, 44);
        ViewerChromeController.FixNumericSlot(count, ViewerChromeController.CountSlotWidth(sequence.Count, spread: false));
        Identify(viewport, "ImageViewport", AppText.L("画像表示。左右キーで画像送り、拡大してスクロールできます", "Image viewer. Left/Right keys to navigate, zoom to scroll"));
        Identify(image, "ViewerImage", AppText.L(sequence.Current.Title + "の画像", "Image: " + sequence.Current.Title));
        Identify(toolbarHost, "ImageToolbar", AppText.L("画像の操作", "Image controls"));
        Identify(previous, "ImagePrevious", AppText.L("前の画像", "Previous image")); Identify(next, "ImageNext", AppText.L("次の画像", "Next image"));
        Identify(zoomOut, "ImageZoomOut", AppText.L("画像を縮小", "Zoom out image")); Identify(zoomIn, "ImageZoomIn", AppText.L("画像を拡大", "Zoom in image"));
        Identify(actualSize,"ImageActualSize",AppText.L("画像を原寸で表示", "View image at original size"));
        Identify(fit, "ImageFit", AppText.L("画像の表示をリセット", "Reset image zoom")); Identify(retry, "ImageRetry", AppText.L("画像を再試行", "Retry image"));
        AutomationProperties.SetAutomationId(title, "ImageTitle"); AutomationProperties.SetAutomationId(count, "ImagePosition");
        AutomationProperties.SetAutomationId(zoom, "ImageZoomStatus"); AutomationProperties.SetAutomationId(status, "ImageStatus");
        AutomationProperties.SetLiveSetting(status, Microsoft.UI.Xaml.Automation.Peers.AutomationLiveSetting.Polite);
        Identify(settings,"ImageSettings",AppText.L("画像ビューアの設定", "Image viewer settings"));
        foreach (var (button, hint) in new (FrameworkElement, string)[] {
            (fit, AppText.L("画面に合わせる", "Fit to screen")),
            (actualSize, AppText.L("原寸表示（画像の1pxを画面の1pxで表示）", "Actual size (1:1 pixels)")),
            (zoomOut, AppText.L("縮小", "Zoom out")),
            (zoomIn, AppText.L("拡大", "Zoom in")),
            (previous, AppText.L("前の画像（←）", "Previous image (←)")),
            (next, AppText.L("次の画像（→）", "Next image (→)")),
            (editDetails, AppText.L("詳細でタグ・棚を編集（ビューアを閉じる）", "Edit tags & shelves in details (closes viewer)")),
            (retry, AppText.L("再試行", "Retry")),
            (settings, AppText.L("表示設定・似た画像を探す", "Display settings / Find similar"))
        })
            hideTimer.AttachHoverHint(button, hint);
        hideTimer.AttachHoverHint(favorite.Button, () => AutomationProperties.GetName(favorite.Button));
        hideTimer.AttachHoverHint(zoom, () => loaded ? AppText.L($"表示倍率（原寸 {imageWidth:0} × {imageHeight:0} px）", $"Zoom (original {imageWidth:0} × {imageHeight:0} px)") : AppText.L("表示倍率", "Zoom"));
        hideTimer.AttachHoverHint(count, () => sequence.IsSession ? AppText.L("検索結果内の位置（左右キーまたはバーで移動）", "Position in search results (Left/Right keys or slider)") : AppText.L("現在のページ内の画像位置", "Image position on current page"));
        hideTimer.AttachHoverHint(pinButton, () => ViewerOptions.Value.AlwaysShowControls ? AppText.L("操作バーの固定を解除", "Unpin control bar") : AppText.L("操作バーを常に表示（ピン留め）", "Always show control bar (Pin)"));
        var menu=ViewerChromeController.Settings(false,()=>{syncPin();hideTimer.SyncPinState();hideTimer.RefreshHoverHint();FitImage();UpdateControls();},ex=>{ViewerNotice.Set(status,AppText.L("設定を保存できませんでした。", "Could not save settings."));AppLog.Error(ex);});
        var findSimilar=new MenuFlyoutItem{Text=AppText.L("≈ この画像に似た画像・動画を探す", "≈ Find similar images/videos")};
        Identify(findSimilar,"ImageFindSimilar",AppText.L("この画像に似た画像・動画を探す", "Find similar images/videos"));
        findSimilar.Click+=(_,_)=>{if(!busy&&!navigating&&loaded)FindSimilarRequested?.Invoke(sequence.Current.Id);};
        menu.Items.Insert(0,findSimilar);
        menu.Items.Insert(1,new MenuFlyoutSeparator());
        settings.Flyout=menu;viewport.ContextFlyout=menu;
        menu.Opened+=(_,_)=>{findSimilar.IsEnabled=!busy&&!navigating&&loaded;menuOpen=true;hideTimer.HideHoverHint();ShowChrome();};menu.Closed+=(_,_)=>{menuOpen=false;hideTimer.Start();};
        viewport.DoubleTapped+=(_,args)=>{if(ViewerInputGestures.IsInteractiveControl(args.OriginalSource,viewport))return;args.Handled=true;ToggleMaximizeRequested?.Invoke();};
        previous.Click += async (_, _) => await MoveAsync(-1); next.Click += async (_, _) => await MoveAsync(1);
        zoomOut.Click += (_, _) => ViewerInputGestures.ZoomCentered(viewport,Math.Max(viewport.MinZoomFactor, viewport.ZoomFactor - .5f));
        zoomIn.Click += (_, _) => ViewerInputGestures.ZoomCentered(viewport,Math.Min(viewport.MaxZoomFactor, viewport.ZoomFactor + .5f));
        fit.Click += (_, _) => {actualPixels=false;FitImage();viewport.ChangeView(0,0,1,true);};
        actualSize.Click+=(_,_)=>{if(OriginalZoom()<1){actualPixels=true;FitImage();viewport.ChangeView(0,0,1,true);}else ViewerInputGestures.ZoomCentered(viewport,(float)OriginalZoom());};
        retry.Click += async (_, _) => await OpenAsync();
        UpdateIdentity(); UpdateControls();
    }
    private void FinishScrubDrag()
    {
        if (!scrubberDragging) return;
        scrubberDragging = false; hideTimer.Start();
        if (disposed || menuOpen || sequence.Count <= 1) return;
        if (scrubTargetOrdinal == sequence.Position) { UpdateIdentity(); UpdateControls(); return; }
        if (navigating || favorite.IsSaving) { pendingScrubOrdinal = scrubTargetOrdinal; return; }
        _ = JumpToOrdinalAsync(scrubTargetOrdinal);
    }
    public void FocusViewport()=>viewport.Focus(FocusState.Programmatic);
    private void ShowChrome()=>hideTimer.Show();
    private static Button IconButton(Symbol symbol) => ViewerChromeController.PillButton(symbol);
    private static void Identify(DependencyObject control, string id, string name)
    { AutomationProperties.SetAutomationId(control, id); AutomationProperties.SetName(control, name); }
    private void FitImage()
    {
        canvas.Width = Math.Max(1, viewport.ActualWidth); canvas.Height = Math.Max(1, viewport.ActualHeight);
        var scale = actualPixels?1/(XamlRoot?.RasterizationScale??1):Math.Min(ViewerOptions.Value.EnlargeSmallImages?double.PositiveInfinity:1/(XamlRoot?.RasterizationScale??1),Math.Min(canvas.Width / imageWidth, canvas.Height / imageHeight));
        image.Width = imageWidth * scale; image.Height = imageHeight * scale;
        viewport.MaxZoomFactor=(float)Math.Max(4,OriginalZoom());
        AutomationProperties.SetHelpText(image,$"{imageWidth:0} x {imageHeight:0} pixels");
    }
    private double OriginalZoom()=>double.IsFinite(image.Width)&&image.Width>0?Math.Max(.001,imageWidth/image.Width/(XamlRoot?.RasterizationScale??1)):1;
    private void UpdateIdentity()
    {
        TitleChanged?.Invoke(WindowTitle);
        CurrentItemChanged?.Invoke(sequence.Current.Id, sequence.Position);
        title.Text = sequence.Current.Title;
        count.Text = $"{sequence.Position + 1} / {sequence.Count}";
        AutomationProperties.SetName(image, AppText.L(title.Text + "の画像", "Image: " + title.Text));
        favorite.Refresh(sequence.Current.Id,sequence.Position);
    }
    private void UpdateControls()
    {
        previous.IsEnabled = !disposed && !navigating && !favorite.IsSaving && sequence.HasPrevious && !visualPrevExhausted; next.IsEnabled = !disposed && !navigating && !favorite.IsSaving && sequence.HasNext && !visualNextExhausted;
        favorite.UpdateAvailability(!disposed&&!navigating&&loaded);
        editDetails.IsEnabled=!disposed&&!navigating&&loaded;
        retry.Visibility = failed ? Visibility.Visible : Visibility.Collapsed;
        retry.IsEnabled = failed && !busy && !navigating && !disposed;
        zoom.Text = loaded?$"{viewport.ZoomFactor/OriginalZoom() * 100:0}%":"—";
        zoomOut.IsEnabled = loaded && !busy && viewport.ZoomFactor > viewport.MinZoomFactor;
        zoomIn.IsEnabled = loaded && !busy && viewport.ZoomFactor < viewport.MaxZoomFactor; actualSize.IsEnabled=loaded&&!busy; fit.IsEnabled = loaded && !busy;
        var hasScrubber = sequence.Count > 1 && (!sequence.IsSession || visualAtOrdinal is not null);
        scrubberHost.Visibility = hasScrubber ? Visibility.Visible : Visibility.Collapsed;
        sequenceScrubber.IsEnabled = !disposed && !favorite.IsSaving && hasScrubber;
        if (!scrubberDragging && pendingScrubOrdinal is null)
        {
            updatingScrubber = true;
            try
            {
                sequenceScrubber.Maximum = Math.Max(1, sequence.Count);
                sequenceScrubber.Value = Math.Clamp(sequence.Position + 1, 1, Math.Max(1, sequence.Count));
            }
            finally { updatingScrubber = false; }
        }
    }
    // Tunnel before ScrollViewer consumes arrow keys; scope is this modal only.
    public void AttachNavigation(UIElement dialog)
    {
        ViewerInputGestures.Attach(dialog,viewport,MoveAsync);
        dialog.AddHandler(PointerMovedEvent, new PointerEventHandler((_, _) => { keyboardChrome = false; }), true);
        dialog.PreviewKeyDown += async (_, args) =>
        {
            if (menuOpen) return;
            if (args.Key == VirtualKey.Escape) { args.Handled = true; CloseRequested?.Invoke(this, EventArgs.Empty); return; }
            if (args.Key is VirtualKey.Tab or VirtualKey.F10)
            { keyboardChrome = true; ShowChrome(); if (args.Key == VirtualKey.F10) args.Handled = true; return; }
            if (args.Key is not (VirtualKey.Left or VirtualKey.Right)) return;
            foreach (var modifier in new[] { VirtualKey.Control, VirtualKey.Shift, VirtualKey.Menu, VirtualKey.LeftWindows, VirtualKey.RightWindows })
                if ((Microsoft.UI.Input.InputKeyboardSource.GetKeyStateForCurrentThread(modifier) & Windows.UI.Core.CoreVirtualKeyStates.Down) != 0) return;
            if (ViewerInputGestures.IsNativeControlKey(args.OriginalSource, args.Key)) return;
            if (viewport.ZoomFactor > 1.01f && viewport.ScrollableWidth > 1) return;
            args.Handled = true; await MoveAsync(args.Key == VirtualKey.Left ? -1 : 1);
        };
    }
    private void StopAnimation(bool preserveCurrent=false)
    {
        animTimer.Stop();
        if(nativeAnimation is not null)
        {
            if(preserveCurrent){if(nativeAnimation.Bitmap.IsAnimatedBitmap)nativeAnimation.Bitmap.Stop();}
            else{image.Source=null;nativeAnimation.Dispose();nativeAnimation=null;}
        }
        animationRequest?.Cancel(); animationRequest?.Dispose(); animationRequest = null;
        var oldStream = animationStream; animationStream = null;
        if (oldStream is not null) _ = CloseAnimationAsync(oldStream);
        animationFrames.Clear(); animationBitmap = null;
        animationClock.Reset();
        animationFetching = animationWaiting = animationDone = false;
    }

    private static async Task CloseAnimationAsync(AnimationStream stream)
    {
        try { await stream.DisposeAsync(); }
        catch (Exception ex) { AppLog.Error(ex); }
    }

    private void DisplayAnimationFrame(AnimationFrame frame)
    {
        animationBitmap ??= new WriteableBitmap(animationWidth, animationHeight);
        using (var pixels = animationBitmap.PixelBuffer.AsStream()) pixels.Write(frame.Pixels);
        animationBitmap.Invalidate();
        if(!ReferenceEquals(image.Source,animationBitmap))image.Source = animationBitmap;
        AutomationProperties.SetName(image, AppText.L($"{sequence.Current.Title}の画像（アニメーション {frame.Index + 1}）", $"Image: {sequence.Current.Title} (animation frame {frame.Index + 1})"));
        var now=System.Diagnostics.Stopwatch.GetTimestamp()*1000d/System.Diagnostics.Stopwatch.Frequency;
        animTimer.Interval = TimeSpan.FromMilliseconds(animationClock.NextDelay(now,frame.DurationMs));
        animTimer.Start();
    }

    private void AdvanceAnimationFrame()
    {
        if (disposed || animationStream is null) return;
        if (animationFrames.TryDequeue(out var frame))
        {
            if(animationWaiting)animationClock.Reset();
            animationWaiting = false; DisplayAnimationFrame(frame);
            _ = FillAnimationAsync();
        }
        else if (animationDone)
        {
            var finished = animationStream; animationStream = null;
            _ = CloseAnimationAsync(finished); // Retain the last successfully displayed frame.
        }
        else
        {
            animationWaiting = true; _ = FillAnimationAsync();
        }
    }

    private async Task FillAnimationAsync()
    {
        if (disposed || animationFetching || animationDone || animationStream is null || animationRequest is null) return;
        var capacity=AnimationStreamClient.BufferCapacity(animationWidth,animationHeight);
        if(animationFrames.Count>=capacity)return;
        var stream = animationStream; var stamp = version; var ct = animationRequest.Token;
        animationFetching = true;
        try
        {
            // Queued + in-flight raw pixels stay within four frames/128MiB.
            // Larger original frames reduce the count instead of the resolution.
            // Each frame owns its bytes; consumed batches retain no old arrays.
            var batch = await stream.ReadAsync(capacity - animationFrames.Count, ct);
            if (disposed || stamp != version || stream != animationStream || ct.IsCancellationRequested) return;
            if (batch.Width != animationWidth || batch.Height != animationHeight) throw new InvalidDataException("Animation dimensions changed");
            foreach (var frame in batch.Frames) animationFrames.Enqueue(frame);
            animationDone = batch.Done;
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { }
        catch (Exception ex)
        {
            if (!disposed && stamp == version && stream == animationStream)
            {
                StopAnimation(true); failed = true; UpdateControls();
                ViewerNotice.Set(status, AppText.L("アニメーションを読み取れません。開き直してください。", "Could not read animation. Please reopen.")); ShowChrome(); AppLog.Error(ex);
            }
        }
        finally
        {
            if (!disposed && stamp == version && stream == animationStream)
            {
                animationFetching = false;
                if (animationWaiting) AdvanceAnimationFrame();
            }
        }
    }

    public async Task MoveAsync(int direction)
    {
        if (disposed || navigating || menuOpen || favorite.IsSaving) return;
        if (direction < 0 ? (!sequence.HasPrevious || visualPrevExhausted) : (!sequence.HasNext || visualNextExhausted)) return;
        var moved = false; ResultNeighbor? handoffTarget = null;
        navigating = true; UpdateControls();
        try
        {
            if (visualNeighbor is not null)
            {
                var target = await visualNeighbor(sequence.Current.Id, direction, lifetime.Token);
                if (disposed) return;
                if (target is null)
                {
                    if (direction < 0) visualPrevExhausted = true; else visualNextExhausted = true;
                    ViewerNotice.Set(status, direction < 0 ? AppText.L("前の作品はありません", "No previous item") : AppText.L("次の作品はありません", "No next item"));
                    ShowChrome();
                }
                else if (ImageViewerPolicy.CanOpen(target.Item))
                {
                    sequence.MoveTo(target);
                    visualPrevExhausted = visualNextExhausted = false;
                    moved = true;
                }
                else if (ArchiveManifest.CanOpen(target.Item))
                {
                    handoffTarget = target;
                }
            }
            else
            {
                moved = await sequence.TryMoveAsync(direction, lifetime.Token);
            }
        }
        catch (OperationCanceledException) when (disposed || lifetime.IsCancellationRequested) { }
        catch (Exception ex)
        {
            if (disposed) return;
            failed = true; ShowChrome();
            ViewerNotice.Set(status, ex is ResultSessionException
                ? AppText.L("結果の有効期限が切れました。閉じて再検索してください", "Results expired. Close and search again.")
                : AppText.L("次の作品を取得できません。接続を確認して再試行してください", "Could not load next item. Check connection and retry."));
            AppLog.Error(ex);
        }
        finally { navigating = false; if (!disposed && handoffTarget is null) UpdateControls(); }
        if (handoffTarget is not null && !disposed)
        {
            await favorite.FlushAsync();
            if (!disposed && NavigateToItemRequested is not null)
                await NavigateToItemRequested(handoffTarget, direction);
            return;
        }
        if (!disposed && pendingScrubOrdinal is int queued)
        {
            pendingScrubOrdinal = null;
            if (queued != sequence.Position) { await JumpToOrdinalAsync(queued); return; }
        }
        if (!moved || disposed) return;
        actualPixels=false;version++; loaded = false; StopAnimation(true); retry.IsEnabled = false;
        UpdateIdentity(); ViewerNotice.Set(status,AppText.L("画像を読み込んでいます…", "Loading image...")); UpdateControls();
        // New navigation may cancel a slow foreground image while the old
        // pipeline drains; only neighbor lookup itself is single-flight.
        if (busy) { request?.Cancel(); return; }
        await OpenAsync();
    }
    private async Task JumpToOrdinalAsync(int targetOrdinal)
    {
        if (disposed || menuOpen || sequence.Count <= 1) return;
        if (navigating || favorite.IsSaving) { pendingScrubOrdinal = targetOrdinal; return; }
        if (targetOrdinal == sequence.Position) return;
        var direction = targetOrdinal >= sequence.Position ? 1 : -1;
        var moved = false; ResultNeighbor? handoffTarget = null;
        navigating = true; UpdateControls();
        try
        {
            if (!sequence.IsSession)
            {
                moved = sequence.TryJumpTo(targetOrdinal);
            }
            else if (visualAtOrdinal is not null)
            {
                var target = await visualAtOrdinal(targetOrdinal, lifetime.Token);
                if (disposed) return;
                if (target is null)
                {
                    ViewerNotice.Set(status, AppText.L("移動先に画像・本がありません", "No image or book at target position"));
                    ShowChrome();
                }
                else if (target.Item.Id == sequence.Current.Id)
                {
                    return;
                }
                else if (ImageViewerPolicy.CanOpen(target.Item))
                {
                    sequence.MoveTo(target);
                    visualPrevExhausted = visualNextExhausted = false;
                    moved = true;
                }
                else if (ArchiveManifest.CanOpen(target.Item))
                {
                    handoffTarget = target;
                }
            }
        }
        catch (OperationCanceledException) when (disposed || lifetime.IsCancellationRequested) { }
        catch (Exception ex)
        {
            if (disposed) return;
            failed = true; ShowChrome();
            ViewerNotice.Set(status, ex is ResultSessionException
                ? AppText.L("結果の有効期限が切れました。閉じて再検索してください", "Results expired. Close and search again.")
                : AppText.L("指定位置の作品を取得できません。接続を確認して再試行してください", "Could not load item at target position. Check connection and retry."));
            AppLog.Error(ex);
        }
        finally { navigating = false; if (!disposed && handoffTarget is null) UpdateControls(); }
        if (handoffTarget is not null && !disposed)
        {
            await favorite.FlushAsync();
            if (!disposed && NavigateToItemRequested is not null)
                await NavigateToItemRequested(handoffTarget, direction);
            return;
        }
        if (!disposed && pendingScrubOrdinal is int queued)
        {
            pendingScrubOrdinal = null;
            if (queued != sequence.Position) { await JumpToOrdinalAsync(queued); return; }
        }
        if (!moved || disposed) return;
        actualPixels=false;version++; loaded = false; StopAnimation(true); retry.IsEnabled = false;
        UpdateIdentity(); ViewerNotice.Set(status,AppText.L("画像を読み込んでいます…", "Loading image...")); UpdateControls();
        if (busy) { request?.Cancel(); return; }
        await OpenAsync();
    }
    public async Task OpenAsync()
    {
        if (busy || disposed) return;
        busy = true; hideTimer.Stop();
        try
        {
            int requestedVersion;
            do
            {
                requestedVersion = version;
                loaded = false; failed = false; retry.IsEnabled = false;
                preloadCts?.Cancel(); preloadCts?.Dispose(); preloadCts = null;
                StopAnimation(true);
                ViewerNotice.Set(status,AppText.L("画像を読み込んでいます…", "Loading image...")); UpdateControls();
                using var loading = CancellationTokenSource.CreateLinkedTokenSource(lifetime.Token);
                request = loading; var cancellation = loading.Token; var item = sequence.Current;
                var trace=new ViewerLoadTrace("image");
                try
                {
                    // Routing follows the guarded source header, including renamed
                    // WebP/GIF/PNG files. This probe does not enumerate all frames.
                    var sourceInfo=await api.ImageInfoAsync(item.Id,cancellation);
                    if(disposed||requestedVersion!=version)continue;
                    if(sourceInfo.IsNativeGif)
                    {
                        var source=await api.OriginalImageAsync(item.Id,cancellation);
                        trace.Mark("source-body");
                        ViewerImageCodec.NativeAnimation? decoded=null;
                        try {decoded=await ViewerImageCodec.DecodeGifAsync(source,cancellation);}
                        catch(Exception ex) when(ex is System.Runtime.InteropServices.COMException or InvalidDataException or ArgumentException)
                        {AppLog.Error(ex);} // Try the owned streaming decoder below.
                        if(decoded is not null)
                        {
                            trace.Mark("decode-ready");
                            if(disposed||requestedVersion!=version){decoded.Dispose();continue;}
                            StopAnimation();nativeAnimation=decoded;var bitmap=decoded.Bitmap;
                            imageWidth=Math.Max(1,bitmap.PixelWidth);imageHeight=Math.Max(1,bitmap.PixelHeight);
                            FitImage();image.Source=bitmap;loaded=true;viewport.ChangeView(0,0,1,true);
                            AutomationProperties.SetName(image,AppText.L(item.Title+"の画像", "Image: " + item.Title));
                            trace.Mark("assigned");
                            ContentOpened?.Invoke(item.Id);ViewerNotice.Set(status);
                            continue;
                        }
                    }
                    if (sourceInfo.AnimationCandidate)
                    {
                        var opened = await api.Animations.OpenFirstAsync(sourceInfo, cancellation);
                        var stream = opened.Stream;
                        try
                        {
                            var first = opened.First;
                            if (first.Frames.Count != 1) throw new InvalidDataException("Animation has no first frame");
                            if (disposed || requestedVersion != version) { await stream.DisposeAsync(); continue; }
                            StopAnimation(); animationStream = stream;
                            animationRequest = CancellationTokenSource.CreateLinkedTokenSource(lifetime.Token);
                            animationWidth = first.Width; animationHeight = first.Height; animationDone = first.Done;
                            imageWidth = first.Width; imageHeight = first.Height; FitImage();
                            DisplayAnimationFrame(first.Frames[0]);
                            trace.Mark("first-frame-assigned");
                            loaded = true; viewport.ChangeView(0, 0, 1, true);
                            ContentOpened?.Invoke(item.Id); ViewerNotice.Set(status);
                            _ = FillAnimationAsync();
                        }
                        catch { await stream.DisposeAsync(); throw; }
                    }
                    else
                    {
                        var bitmap=await staticCache.ReadAsync(item.Id,async(etag,ct)=>
                        {
                            var result=await api.OriginalImageSourceAsync(item.Id,etag,ct);
                            trace.Mark(result.NotModified?"source-revalidated":"source-body");return result;
                        },async(data,speculative,ct)=>
                        {
                            var result=await ViewerImageCodec.DecodeCachedAsync(data,speculative,ct);trace.Mark("decode-ready");return result;
                        },cancellation);
                        if (disposed || requestedVersion != version) continue;
                        StopAnimation();
                        imageWidth = Math.Max(1, bitmap.PixelWidth); imageHeight = Math.Max(1, bitmap.PixelHeight);
                        FitImage(); image.Source = bitmap; loaded = true; viewport.ChangeView(0, 0, 1, true);
                        AutomationProperties.SetName(image,AppText.L(item.Title+"の画像", "Image: " + item.Title));
                        trace.Mark("assigned");
                        ContentOpened?.Invoke(sequence.Current.Id);
                        ViewerNotice.Set(status);
                        preloadCts?.Cancel(); preloadCts?.Dispose();
                        preloadCts = CancellationTokenSource.CreateLinkedTokenSource(lifetime.Token);
                        _ = PreloadNextImageAsync(item.Id, requestedVersion, preloadCts.Token);
                    }
                }
                catch (Exception ex)
                {
                    if (disposed || requestedVersion != version) continue;
                    StopAnimation(true);
                    ViewerNotice.Set(status,ex switch
                    {
                        ArchiveReadException { Status: System.Net.HttpStatusCode.NotFound } => AppText.L("画像を読み込めません（未接続・破損の可能性）", "Cannot load image (folder may be offline or file damaged)"),
                        ArchiveReadException => ex.Message,
                        OperationCanceledException => AppText.L("読み込みがタイムアウトしました。再試行してください", "Loading timed out. Please retry."),
                        HttpRequestException => AppText.L("接続できません。閉じて再接続してください", "Cannot connect. Close and reconnect."),
                        _ => AppText.L("表示できません（未対応形式または破損）", "Cannot display (unsupported format or corrupted)")
                    });
                    failed = true; retry.IsEnabled = true; ShowChrome();
                }
                finally { request = null; }
            } while (!disposed && requestedVersion != version);
        }
        finally { busy = false; if (!disposed) { UpdateControls(); if (!keyboardChrome && !failed) hideTimer.Start(); } }
    }
    private async Task PreloadNextImageAsync(int currentId, int stamp, CancellationToken token)
    {
        if (disposed || stamp != version || token.IsCancellationRequested) return;
        int? nextId = null;
        if (!sequence.IsSession)
        {
            nextId = sequence.PeekItemId(1);
        }
        else if (visualNeighbor is not null && sequence.HasNext && !visualNextExhausted)
        {
            try
            {
                var neighbor = await visualNeighbor(currentId, 1, token);
                if (neighbor is not null && ImageViewerPolicy.CanOpen(neighbor.Item))
                    nextId = neighbor.Item.Id;
            }
            catch (OperationCanceledException) { return; }
            catch (Exception ex) when (ex is not OutOfMemoryException) { AppLog.Error(ex); return; }
        }
        if (nextId is not int targetId || disposed || stamp != version || token.IsCancellationRequested) return;
        await staticCache.PreloadAsync(targetId, (etag, ct) => api.OriginalImageSourceAsync(targetId, etag, ct), ViewerImageCodec.DecodeCachedAsync, token);
    }

    public void Dispose()
    { if (disposed) return; disposed = true; scrubTimer.Stop(); preloadCts?.Cancel(); preloadCts?.Dispose(); preloadCts = null; favorite.Dispose();hideTimer.Dispose(); StopAnimation(); lifetime.Cancel(); staticCache.Dispose();image.Source = null; lifetime.Dispose(); }
}
