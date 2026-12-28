using System.Net;
using Aredoko.Core;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Media.Imaging;
using Windows.Media.Core;
using Windows.Media.Playback;
using Windows.Storage.Streams;
using Windows.System;

namespace Aredoko_WinUI;

// Bounded read-only native video player. Uses the authenticated loopback API
// and bounded range streams; never opens, locks or mutates source paths directly.
internal sealed class VideoPlayerView : Grid, IDisposable, IViewerWindowTitle
{
    [System.Runtime.InteropServices.DllImport("user32.dll")] private static extern uint GetDoubleClickTime();
    private readonly LibraryApi api;
    private readonly int itemId;
    private readonly string itemTitle;
    private readonly int? initialPositionMs;
    private readonly bool isAudio;
    private readonly bool autoPlayOnOpen;
    private readonly int doubleClickMs;
    private readonly ViewerFavoriteAction favorite;
    public event Action<int,bool,bool>? FavoriteChanged;
    public Task FlushFavoriteAsync()=>favorite.FlushAsync();
    private readonly CancellationTokenSource lifetime = new();
    private readonly ViewerChromeController hideTimer;
    private readonly Microsoft.UI.Dispatching.DispatcherQueueTimer positionTimer;
    private readonly Microsoft.UI.Dispatching.DispatcherQueueTimer previewTimer;
    private readonly Microsoft.UI.Dispatching.DispatcherQueueTimer singleTapTimer;
    private readonly Slider seekBar = new() { Minimum=0, Maximum=1, SmallChange=1, LargeChange=10, StepFrequency=0.1, IsThumbToolTipEnabled=false, HorizontalAlignment=HorizontalAlignment.Stretch };
    private readonly Image seekImage = new() { Width=256, Height=144, Stretch=Stretch.Uniform };
    private readonly TextBlock seekHint = new() { Text=AppText.L("読み込み中…", "Loading..."), HorizontalAlignment=HorizontalAlignment.Center, VerticalAlignment=VerticalAlignment.Center };
    private readonly TextBlock seekTime = new() { HorizontalAlignment=HorizontalAlignment.Center };
    private readonly Border seekPreview = new() { Width=272, HorizontalAlignment=HorizontalAlignment.Left, VerticalAlignment=VerticalAlignment.Bottom, Visibility=Visibility.Collapsed, IsHitTestVisible=false, RequestedTheme=ElementTheme.Dark };
    private CancellationTokenSource? previewRequest;
    private bool updatingSeek, seekHover, seekDragging, previewBusy, updatingVolume, compatAttempted, preTapPlaying;
    private long lastSingleTapTick, lastDoubleTapTick, lastMaximizeTick;
    private readonly Slider volumeSlider=new(){Minimum=0,Maximum=100,StepFrequency=1,SmallChange=5,LargeChange=20,Width=88,VerticalAlignment=VerticalAlignment.Center};
    private readonly Dictionary<int,BitmapImage> previewFrames=[];
    private readonly Queue<int> previewFrameOrder=[];
    private int previewWanted=-1, previewDisplayed=-1;
    private readonly Grid viewport = new() { IsTabStop = true, RequestedTheme = ElementTheme.Dark };
    private readonly MediaPlayerElement playerElement = new()
    {
        AreTransportControlsEnabled = false,
        Stretch = Stretch.Uniform,
        HorizontalAlignment = HorizontalAlignment.Stretch,
        VerticalAlignment = VerticalAlignment.Stretch
    };
    private readonly Border toolbar = new() { VerticalAlignment = VerticalAlignment.Bottom, HorizontalAlignment = HorizontalAlignment.Center, RequestedTheme = ElementTheme.Dark };
    private readonly Button playPause = IconButton(Symbol.Play);
    private readonly Button seekBack = IconButton(Symbol.Back);
    private readonly Button seekForward = IconButton(Symbol.Forward);
    private readonly Button mute = IconButton(Symbol.Volume);
    private readonly Button volumeDown = TextButton("−");
    private readonly Button volumeUp = TextButton("＋");
    private readonly Button retry = IconButton(Symbol.Refresh);
    private readonly Button openExternal = new() { Content = AppText.L("外部アプリで開く", "Open in External App"), Visibility = Visibility.Collapsed, IsEnabled = false, Padding = new Thickness(10, 4, 10, 4), CornerRadius = new CornerRadius(14) };
    private readonly Button editDetails = IconButton(Symbol.Edit);
    private readonly Button settings = IconButton(Symbol.More);
    private readonly Microsoft.UI.Xaml.Controls.Primitives.ToggleButton pinButton;
    private readonly Action syncPin;
    private readonly MenuFlyout menu = new();
    private readonly MenuFlyoutItem? findSimilarFrame;
    private readonly ToggleMenuFlyoutItem alwaysControlsMenuItem = new() { Text = AppText.L("操作バーを常時表示", "Always show controls") };
    private int menuTargetMs;
    private bool menuOpen;
    private readonly TextBlock positionText = new() { Text = "—", VerticalAlignment = VerticalAlignment.Center };
    private readonly TextBlock volumeText = new() { Text = "80%", VerticalAlignment = VerticalAlignment.Center };
    private readonly TextBlock status = new() { Visibility = Visibility.Collapsed, TextWrapping = TextWrapping.Wrap, HorizontalAlignment = HorizontalAlignment.Center };
    private CancellationTokenSource? request;
    private MediaPlayer? mediaPlayer;
    private MediaSource? mediaSource;
    private IRandomAccessStream? mediaStream;
    private VideoRangeSource? mediaRange;
    private TimeSpan duration = TimeSpan.Zero;
    private TimeSpan position = TimeSpan.Zero;
    private TimeSpan lastTickPosition = TimeSpan.Zero;
    private int volume = 80;
    private int version, stalledAtEndTicks;
    private bool busy, disposed, failed, loaded, playing, ended, observedPlaying, muted, keyboardChrome;
    public event Action<int>? ContentOpened;
    public event EventHandler? CloseRequested;
    public event Action? EditDetailsRequested;
    public event Action? OpenExternalRequested;
    public event Action? ToggleMaximizeRequested;
    public event Action<int,int>? FindSimilarFrameRequested;
    public string WindowTitle => $"{itemTitle} — Aredoko";
    public event Action<string>? TitleChanged;

    public VideoPlayerView(LibraryApi api, int itemId, string titleText, int? initialPositionMs = null, bool isAudio = false,ResultSession? favoriteSession=null,int favoriteOrdinal=0,bool autoPlay=false)
    {
        this.api = api;
        this.itemId = itemId;
        itemTitle = titleText;
        this.initialPositionMs = initialPositionMs;
        this.isAudio = isAudio;
        autoPlayOnOpen = autoPlay;
        doubleClickMs = Math.Clamp((int)GetDoubleClickTime(), 250, 500);
        favorite=new(favoriteSession,message=>ViewerNotice.Set(status,message));favorite.Attach();
        favorite.Changed+=(id,value,kept)=>FavoriteChanged?.Invoke(id,value,kept);
        favorite.ReturnRequested+=()=>CloseRequested?.Invoke(this,EventArgs.Empty);
        favorite.StateChanged+=()=>{if(favorite.IsSaving)ShowChrome();UpdateControls();};
        positionTimer = DispatcherQueue.CreateTimer(); positionTimer.Interval = TimeSpan.FromMilliseconds(50);
        positionTimer.Tick += (_, _) => SyncPosition();
        previewTimer=DispatcherQueue.CreateTimer();previewTimer.Interval=TimeSpan.FromMilliseconds(320);previewTimer.IsRepeating=false;
        previewTimer.Tick+=async(_,_)=>await LoadSeekPreviewAsync();
        singleTapTimer=DispatcherQueue.CreateTimer();singleTapTimer.Interval=TimeSpan.FromMilliseconds(Math.Min(doubleClickMs,260));singleTapTimer.IsRepeating=false;
        singleTapTimer.Tick+=(_,_)=>{if(!disposed&&!busy&&loaded&&!failed)TogglePlayPause(revealChrome:false);};
        viewport.Background = (Brush)Application.Current.Resources["SolidBackgroundFillColorBaseBrush"];
        viewport.Children.Add(playerElement);
        Children.Add(viewport);
        ViewerChromeController.StyleFloatingPill(toolbar, cornerRadius: 20, padding: new Thickness(14, 8, 14, 8));
        toolbar.MinWidth = 540;
        toolbar.MaxWidth = 760;
        SizeChanged += (_, _) => { toolbar.Width = ActualWidth > 0 ? Math.Clamp(ActualWidth - 48, 320, 740) : 700; };
        positionText.Style = volumeText.Style = status.Style = (Style)Application.Current.Resources["CaptionTextBlockStyle"];
        positionText.HorizontalAlignment = HorizontalAlignment.Center;
        positionText.TextWrapping = TextWrapping.NoWrap;
        positionText.TextAlignment = TextAlignment.Center;
        positionText.MinWidth = 96;
        Microsoft.UI.Xaml.Documents.Typography.SetNumeralAlignment(positionText, FontNumeralAlignment.Tabular);
        Microsoft.UI.Xaml.Documents.Typography.SetNumeralAlignment(seekTime, FontNumeralAlignment.Tabular);
        ViewerChromeController.FixNumericSlot(volumeText, 40, TextAlignment.Right);
        var actions = new Grid { ColumnSpacing = 8 };
        actions.ColumnDefinitions.Add(new() { Width = GridLength.Auto });
        actions.ColumnDefinitions.Add(new() { Width = new GridLength(1, GridUnitType.Star) });
        actions.ColumnDefinitions.Add(new() { Width = GridLength.Auto });
        ViewerChromeController.StylePillButton(favorite.Button);
        (pinButton, syncPin) = ViewerChromeController.CreatePinButton("VideoPinToolbar", () => { alwaysControlsMenuItem.IsChecked = ViewerOptions.Value.AlwaysShowControls; hideTimer?.SyncPinState(); hideTimer?.RefreshHoverHint(); }, ex => { ViewerNotice.Set(status, AppText.L("設定を保存できませんでした。", "Could not save settings.")); AppLog.Error(ex); });
        var playback=new StackPanel{Orientation=Orientation.Horizontal,Spacing=4};
        foreach(var control in new UIElement[]{playPause,seekBack,seekForward,favorite.Button,editDetails,retry,openExternal})playback.Children.Add(control);
        Identify(favorite.Button,isAudio?"AudioFavorite":"VideoFavorite",AppText.L("お気に入りを読み込み中", "Loading favorite state"));
        Identify(editDetails,"PlayerEditDetails",AppText.L("詳細で編集", "Edit in details"));
        editDetails.Click += (_, _) => EditDetailsRequested?.Invoke();
        var audio=new StackPanel{Orientation=Orientation.Horizontal,Spacing=4,HorizontalAlignment=HorizontalAlignment.Right};
        foreach(var control in new UIElement[]{mute,volumeDown,volumeSlider,volumeUp,volumeText,ViewerChromeController.Divider(),settings,pinButton})audio.Children.Add(control);
        ViewerChromeController.ApplySliderTheme(volumeSlider);
        actions.Children.Add(playback); SetColumn(positionText,1); actions.Children.Add(positionText); SetColumn(audio,2); actions.Children.Add(audio);
        Identify(volumeSlider,"VideoVolume",AppText.L("音量（0〜100）", "Volume (0-100)"));
        volumeSlider.ValueChanged+=(_,_)=>{if(updatingVolume)return;volume=VideoPlayerPolicy.ClampVolume((int)Math.Round(volumeSlider.Value));if(mediaPlayer is not null)mediaPlayer.Volume=volume/100.0;UpdateControls();ShowChrome();};
        viewport.Tapped+=(_,args)=>
        {
            if(Environment.TickCount64-lastDoubleTapTick<=doubleClickMs+80)return;
            if(!busy&&loaded&&!failed&&!ViewerInputGestures.IsInteractiveControl(args.OriginalSource,viewport))
            {
                args.Handled=true;
                preTapPlaying=playing;
                lastSingleTapTick=Environment.TickCount64;
                singleTapTimer.Stop();
                singleTapTimer.Start();
            }
        };
        viewport.DoubleTapped+=(_,args)=>
        {
            if(ViewerInputGestures.IsInteractiveControl(args.OriginalSource,viewport))return;
            args.Handled=true;
            singleTapTimer.Stop();
            var now=Environment.TickCount64;
            lastDoubleTapTick=now;
            lastMaximizeTick=now;
            var shouldPlay=playing;
            ToggleMaximizeRequested?.Invoke();
            if(shouldPlay)
                DispatcherQueue.TryEnqueue(Microsoft.UI.Dispatching.DispatcherQueuePriority.Low,()=>
                {
                    if(!disposed&&loaded&&!failed&&playing&&mediaPlayer is not null
                        &&mediaPlayer.PlaybackSession.PlaybackState is not (MediaPlaybackState.Playing or MediaPlaybackState.Buffering))
                        mediaPlayer.Play();
                });
        };
        seekBar.HorizontalAlignment = HorizontalAlignment.Stretch;
        var seekHost = ViewerChromeController.WrapScrubber(seekBar, double.NaN);
        var bottom = new StackPanel { Spacing = 6, HorizontalAlignment=HorizontalAlignment.Stretch }; bottom.Children.Add(seekHost);bottom.Children.Add(actions);
        toolbar.Child = bottom; Children.Add(toolbar);
        ViewerChromeController.AttachNotices(this,104,status);
        hideTimer = new(this,toolbar,viewport,()=>keyboardChrome||menuOpen||seekHover||seekDragging||busy||failed||favorite.IsSaving);
        AutomationProperties.SetAutomationId(alwaysControlsMenuItem,"VideoAlwaysControls");
        alwaysControlsMenuItem.IsChecked=ViewerOptions.Value.AlwaysShowControls;
        alwaysControlsMenuItem.Click+=(_,_)=>
        {
            try
            {
                ViewerOptions.SavePresentation(ViewerOptions.Value.EnlargeSmallImages,alwaysControlsMenuItem.IsChecked,ViewerOptions.Value.LoopBookPages);
                syncPin();hideTimer.SyncPinState();
            }
            catch(Exception ex){alwaysControlsMenuItem.IsChecked=ViewerOptions.Value.AlwaysShowControls;ViewerNotice.Set(status,AppText.L("設定を保存できませんでした。", "Could not save settings."));AppLog.Error(ex);}
        };
        if(!isAudio)
        {
            findSimilarFrame=new MenuFlyoutItem{Text=AppText.L("≈ この場面に似た画像・動画を探す", "≈ Find similar to this scene")};
            Identify(findSimilarFrame,"VideoFindSimilarFrame",AppText.L("この場面に似た画像・動画を探す", "Find similar to this scene"));
            findSimilarFrame.Click+=(_,_)=>
            {
                if(busy||disposed||!loaded||failed)return;
                var targetMs=menuTargetMs;
                if(playing)TogglePlayPause();
                FindSimilarFrameRequested?.Invoke(itemId,targetMs);
            };
            menu.Items.Add(findSimilarFrame);
            menu.Items.Add(new MenuFlyoutSeparator());
        }
        menu.Items.Add(alwaysControlsMenuItem);
        menu.Opened+=(_,_)=>
        {
            alwaysControlsMenuItem.IsChecked=ViewerOptions.Value.AlwaysShowControls;
            if(findSimilarFrame is not null)
            {
                var pos=loaded&&mediaPlayer is not null?VideoPlayerPolicy.ClampSeek(mediaPlayer.PlaybackSession.Position,duration):position;
                if(pos>position)position=pos;
                menuTargetMs=(int)Math.Clamp(Math.Round(position.TotalMilliseconds),0,86_400_000);
                var label=VideoPlayerPolicy.FormatTime(TimeSpan.FromMilliseconds(menuTargetMs));
                findSimilarFrame.Text=playing?AppText.L($"≈ 一時停止してこの場面（{label}）に似た画像・動画を探す", $"≈ Pause & find similar to this scene ({label})"):AppText.L($"≈ この場面（{label}）に似た画像・動画を探す", $"≈ Find similar to this scene ({label})");
                AutomationProperties.SetName(findSimilarFrame,findSimilarFrame.Text);
                findSimilarFrame.IsEnabled=!busy&&!disposed&&loaded&&!failed;
            }
            menuOpen=true;hideTimer.HideHoverHint();ShowChrome();
        };
        menu.Closed+=(_,_)=>{menuOpen=false;hideTimer.Start();};
        viewport.ContextFlyout=menu;settings.Flyout=menu;
        seekPreview.Style=(Style)Application.Current.Resources["ImageViewerOverlayStyle"];
        seekTime.Style=(Style)Application.Current.Resources["CaptionTextBlockStyle"];
        seekHint.Style=(Style)Application.Current.Resources["CaptionTextBlockStyle"];
        var frameHost=new Grid();frameHost.Children.Add(seekImage);frameHost.Children.Add(seekHint);
        var previewContent=new StackPanel { Spacing=4 };previewContent.Children.Add(seekTime);previewContent.Children.Add(frameHost);seekPreview.Child=previewContent;Children.Add(seekPreview);
        Identify(seekBar,"VideoSeek",AppText.L("再生位置（秒）。左右キーで移動", "Seek position (seconds). Use Left/Right keys"));
        Identify(seekImage,"VideoSeekImage",AppText.L("シーク先のサムネイル", "Seek thumbnail"));Identify(seekTime,"VideoSeekTime",AppText.L("シーク先の時刻", "Seek timestamp"));Identify(seekPreview,"VideoSeekPreview",AppText.L("シーク先のプレビュー", "Seek preview"));
        seekBar.AddHandler(PointerPressedEvent,new PointerEventHandler((_,_)=>{seekDragging=true;hideTimer.Show();}),true);
        seekBar.AddHandler(PointerReleasedEvent,new PointerEventHandler((_,_)=>FinishSeekDrag()),true);
        seekBar.PointerCaptureLost+=(_,_)=>FinishSeekDrag();
        seekBar.PointerCanceled+=(_,_)=>FinishSeekDrag();
        seekBar.ValueChanged+=(_,_)=>
        {
            if(updatingSeek)return;
            SeekTo(TimeSpan.FromSeconds(seekBar.Value),revealChrome:!seekDragging);
        };
        seekBar.AddHandler(PointerMovedEvent,new PointerEventHandler((_,args)=>
        {
            if(!loaded||busy||failed||seekBar.ActualWidth<=0)return;
            seekHover=true;hideTimer.Stop();var point=args.GetCurrentPoint(seekBar).Position;
            var rootX=args.GetCurrentPoint(this).Position.X;
            var seconds=Math.Clamp(point.X/seekBar.ActualWidth,0,1)*duration.TotalSeconds;
            var millis=(int)Math.Min(86_400_000,Math.Max(0,Math.Min(seconds,duration.TotalSeconds-0.05))*1000);
            previewWanted=(int)Math.Clamp(Math.Round(millis/1000.0)*1000,0,Math.Max(0,Math.Floor((duration.TotalMilliseconds-50)/1000)*1000));
            seekTime.Text=VideoPlayerPolicy.FormatPosition(TimeSpan.FromMilliseconds(previewWanted),duration).Split(" / ")[0];
            seekPreview.Margin=new Thickness(Math.Clamp(rootX-136,8,Math.Max(8,ActualWidth-280)),0,0,toolbar.ActualHeight+24);
            if(isAudio)
            {
                seekHint.Visibility=Visibility.Collapsed;
                seekImage.Visibility=Visibility.Collapsed;
            }
            else if(previewFrames.TryGetValue(previewWanted,out var cached))
            {seekImage.Visibility=Visibility.Visible;seekImage.Source=cached;previewDisplayed=previewWanted;seekHint.Visibility=Visibility.Collapsed;AutomationProperties.SetName(seekImage,AppText.L(seekTime.Text+"のサムネイル", $"Thumbnail at {seekTime.Text}"));}
            else if(previewDisplayed!=previewWanted)
            {
                seekImage.Visibility=Visibility.Visible;
                seekHint.Text=AppText.L("読み込み中…", "Loading...");
                seekHint.Visibility=Visibility.Visible;
                if(!previewBusy){previewTimer.Stop();previewTimer.Start();}
            }
            seekPreview.Visibility=Visibility.Visible;
        }),true);
        seekBar.PointerExited+=(_,_)=>{if(!seekDragging){HideSeekPreview();ShowChrome();}};
        Identify(viewport, "VideoViewport", isAudio ? AppText.L("音声再生。スペースで再生・一時停止、左右キーで移動", "Audio player. Space to play/pause, Left/Right keys to seek") : AppText.L("動画表示。スペースで再生・一時停止、左右キーで移動", "Video player. Space to play/pause, Left/Right keys to seek"));
        Identify(playerElement, "VideoElement", AppText.L(itemTitle + (isAudio ? "の音声" : "の動画"), (isAudio ? "Audio: " : "Video: ") + itemTitle));
        Identify(toolbar, "VideoToolbar", isAudio ? AppText.L("音声の操作", "Audio controls") : AppText.L("動画の操作", "Video controls"));
        Identify(settings, "VideoSettings", isAudio ? AppText.L("音声のメニュー", "Audio menu") : AppText.L("動画のメニュー（この場面に似た作品を探す・操作バー設定）", "Video menu (find similar scene, control bar settings)"));
        Identify(playPause, "VideoPlayPause", AppText.L("再生", "Play"));
        Identify(seekBack, "VideoSeekBack", AppText.L("5秒戻る", "Back 5s")); Identify(seekForward, "VideoSeekForward", AppText.L("5秒進む", "Forward 5s"));
        Identify(mute, "VideoMute", AppText.L("消音", "Mute"));
        Identify(volumeDown, "VideoVolumeDown", AppText.L("音量を下げる", "Volume down")); Identify(volumeUp, "VideoVolumeUp", AppText.L("音量を上げる", "Volume up"));
        Identify(retry, "VideoRetry", isAudio ? AppText.L("音声を再試行", "Retry audio") : AppText.L("動画を再試行", "Retry video"));
        Identify(openExternal, "VideoOpenExternal", AppText.L("既定のアプリで開く", "Open in default app"));
        openExternal.Click += (_, _) => OpenExternalRequested?.Invoke();
        AutomationProperties.SetAutomationId(positionText, "VideoPosition");
        AutomationProperties.SetAutomationId(volumeText, "VideoVolumeStatus");
        AutomationProperties.SetAutomationId(status, "VideoStatus");
        AutomationProperties.SetLiveSetting(status, Microsoft.UI.Xaml.Automation.Peers.AutomationLiveSetting.Polite);
        hideTimer.AttachHoverHint(playPause, () => playing ? AppText.L("一時停止（Space）", "Pause (Space)") : AppText.L("再生（Space）", "Play (Space)"));
        hideTimer.AttachHoverHint(seekBack, AppText.L("5秒戻る（← / Shift+←で1秒）", "Back 5s (← / Shift+← for 1s)"));
        hideTimer.AttachHoverHint(seekForward, AppText.L("5秒進む（→ / Shift+→で1秒）", "Forward 5s (→ / Shift+→ for 1s)"));
        hideTimer.AttachHoverHint(favorite.Button, () => AutomationProperties.GetName(favorite.Button));
        hideTimer.AttachHoverHint(editDetails, AppText.L("詳細でタグ・棚を編集（プレーヤーを閉じる）", "Edit tags & shelves in details (closes player)"));
        hideTimer.AttachHoverHint(retry, isAudio ? AppText.L("音声の読み込みを再試行", "Retry loading audio") : AppText.L("動画の読み込みを再試行", "Retry loading video"));
        hideTimer.AttachHoverHint(openExternal, AppText.L("既定の外部アプリで再生します", "Play in default external app"));
        hideTimer.AttachHoverHint(mute, () => muted ? AppText.L("消音解除（M）", "Unmute (M)") : AppText.L("消音（M）", "Mute (M)"));
        hideTimer.AttachHoverHint(volumeDown, AppText.L("音量を下げる", "Volume down"));
        hideTimer.AttachHoverHint(volumeUp, AppText.L("音量を上げる", "Volume up"));
        hideTimer.AttachHoverHint(settings, isAudio ? AppText.L("再生メニュー", "Playback menu") : AppText.L("メニュー（この場面に似た作品を探す・操作バー設定）", "Menu (find similar scene, control bar settings)"));
        hideTimer.AttachHoverHint(pinButton, () => ViewerOptions.Value.AlwaysShowControls ? AppText.L("操作バーの固定を解除", "Unpin control bar") : AppText.L("操作バーを常に表示（ピン留め）", "Always show control bar (Pin)"));
        playPause.Click += (_, _) => TogglePlayPause();
        seekBack.Click += (_, _) => Seek(-5); seekForward.Click += (_, _) => Seek(5);
        mute.Click += (_, _) => ToggleMute();
        volumeDown.Click += (_, _) => AdjustVolume(-20); volumeUp.Click += (_, _) => AdjustVolume(20);
        retry.Click += async (_, _) => await OpenCoreAsync(allowAutoPlay: false);
        favorite.Refresh(itemId,favoriteOrdinal);UpdateControls(); ShowChrome();
    }

    private static Button IconButton(Symbol symbol) => ViewerChromeController.PillButton(symbol);
    private static Button TextButton(string label) => ViewerChromeController.PillTextButton(label);
    private static void Identify(DependencyObject control, string id, string name)
    { AutomationProperties.SetAutomationId(control, id); AutomationProperties.SetName(control, name); }

    private void ShowChrome() { if (!disposed) hideTimer.Show(); }

    public void AttachNavigation(UIElement dialog)
    {
        dialog.AddHandler(PointerMovedEvent, new PointerEventHandler((_, _) => { keyboardChrome = false; }), true);
        dialog.PreviewKeyDown += (_, args) =>
        {
            if (args.Key == VirtualKey.Escape) { args.Handled = true; CloseRequested?.Invoke(this, EventArgs.Empty); return; }
            if (args.Key == VirtualKey.Tab) { keyboardChrome = true; ShowChrome(); return; }
            foreach (var modifier in new[] { VirtualKey.Control, VirtualKey.Menu, VirtualKey.LeftWindows, VirtualKey.RightWindows })
                if ((Microsoft.UI.Input.InputKeyboardSource.GetKeyStateForCurrentThread(modifier) & Windows.UI.Core.CoreVirtualKeyStates.Down) != 0) return;
            var shiftDown = (Microsoft.UI.Input.InputKeyboardSource.GetKeyStateForCurrentThread(VirtualKey.Shift) & Windows.UI.Core.CoreVirtualKeyStates.Down) != 0;
            if (!shiftDown && args.Key == VirtualKey.F10) { keyboardChrome = true; ShowChrome(); args.Handled = true; return; }
            if (ViewerInputGestures.IsNativeControlKey(args.OriginalSource,args.Key)) return;
            if (!shiftDown && args.Key == VirtualKey.Space) { args.Handled = true; TogglePlayPause(); return; }
            if (!shiftDown && args.Key == VirtualKey.M) { args.Handled = true; ToggleMute(); return; }
            var step = shiftDown ? 1 : 5;
            if (args.Key == VirtualKey.Left) { args.Handled = true; Seek(-step); return; }
            if (args.Key == VirtualKey.Right) { args.Handled = true; Seek(step); }
        };
    }

    public Task OpenAsync() => OpenCoreAsync(autoPlayOnOpen);

    private async Task OpenRangeStreamAsync(Func<Task<VideoRangeSource>> opener, int timeoutSeconds, bool isCompat, int current, CancellationToken cancellation)
    {
        IRandomAccessStream? stream = null;
        VideoRangeSource? rangeSource = null;
        MediaSource? source = null;
        MediaPlayer? nextPlayer = null;
        var openSettled = false;
        try
        {
            rangeSource = await opener();
            var localRange = rangeSource;
            stream = new VideoRandomAccessStream(rangeSource);
            var mime = rangeSource.Manifest.Mime;
            cancellation.ThrowIfCancellationRequested();
            source = MediaSource.CreateFromStream(stream, mime);
            await source.OpenAsync().AsTask(cancellation);
            if (source.State != MediaSourceState.Opened) throw new InvalidDataException(isAudio ? AppText.L("音声を開けません。", "Cannot open audio.") : AppText.L("動画を開けません。", "Cannot open video."));
            var opened = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
            nextPlayer = new MediaPlayer { AutoPlay = false, Volume = volume / 100.0, IsMuted = muted };
            var player = nextPlayer;
            player.MediaOpened += (_, _) => opened.TrySetResult(true);
            player.PlaybackSession.PlaybackStateChanged += (session, _) =>
            {
                var state = session.PlaybackState;
                var sessionPos = session.Position;
                DispatcherQueue.TryEnqueue(() =>
                {
                    if (disposed || current != version || !loaded || !playing || !ReferenceEquals(mediaPlayer, player)) return;
                    if (state == MediaPlaybackState.Playing) { observedPlaying = true; return; }
                    if (state == MediaPlaybackState.Paused && Environment.TickCount64 - lastMaximizeTick <= 1500 && !IsNearEnd(sessionPos, duration))
                    {
                        mediaPlayer.Play();
                        return;
                    }
                    if (state is MediaPlaybackState.Paused or MediaPlaybackState.None && !seekDragging)
                    {
                        if (IsNearEnd(sessionPos, duration)) HandlePlaybackEnded();
                        else if (observedPlaying) HandlePlaybackPaused(sessionPos);
                    }
                });
            };
            player.MediaFailed += (sender, args) =>
            {
                var failure = localRange?.Failure ?? mediaRange?.Failure ?? new InvalidDataException(args.ErrorMessage);
                opened.TrySetException(failure);
                if (openSettled)
                    DispatcherQueue.TryEnqueue(() =>
                    {
                        if (disposed || current != version || !loaded || !ReferenceEquals(mediaPlayer, player)) return;
                        if (!isAudio && !isCompat && !compatAttempted && localRange?.Failure is not ArchiveReadException { Status: HttpStatusCode.Forbidden or HttpStatusCode.NotFound or HttpStatusCode.Conflict or HttpStatusCode.ServiceUnavailable })
                            _ = TryCompatFallbackAsync(current, resumePlay: playing);
                        else
                            ReportFailure(failure);
                    });
            };
            player.MediaEnded += (_, _) => DispatcherQueue.TryEnqueue(() =>
            {
                if (!disposed && current == version && loaded && ReferenceEquals(mediaPlayer, player))
                    HandlePlaybackEnded();
            });
            playerElement.SetMediaPlayer(player);
            player.Source = source;
            await opened.Task.WaitAsync(TimeSpan.FromSeconds(timeoutSeconds), cancellation);
            openSettled = true;
            if (disposed || current != version)
            {
                rangeSource?.Dispose(); nextPlayer.Source = null; if (ReferenceEquals(playerElement.MediaPlayer, nextPlayer)) playerElement.SetMediaPlayer(null); nextPlayer.Dispose(); source.Dispose(); stream.Dispose();
                rangeSource = null; nextPlayer = null; source = null; stream = null;
                return;
            }
            mediaStream = stream; mediaRange = rangeSource; mediaSource = source; mediaPlayer = nextPlayer;
            stream = null; rangeSource = null; source = null; nextPlayer = null;
            var natural = mediaPlayer.PlaybackSession.NaturalDuration;
            duration = natural > TimeSpan.Zero && natural != TimeSpan.MaxValue
                ? natural
                : mediaSource.Duration is TimeSpan d && d > TimeSpan.Zero ? d : TimeSpan.FromSeconds(1);
            position = TimeSpan.Zero;
            if (initialPositionMs is int startMs && startMs > 0 && duration > TimeSpan.Zero)
            {
                var maxStart = duration.TotalMilliseconds > 300 ? duration.TotalMilliseconds - 250 : 0;
                var target = TimeSpan.FromMilliseconds(Math.Min(startMs, maxStart));
                try { mediaPlayer.PlaybackSession.Position = target; position = target; } catch { }
            }
            positionText.Text = VideoPlayerPolicy.FormatPosition(position, duration);
            loaded = true;
            ContentOpened?.Invoke(itemId);
            ViewerNotice.Set(status);
        }
        catch (Exception ex) when (rangeSource?.Failure is { } sourceFailure && !ReferenceEquals(ex, sourceFailure))
        {
            throw sourceFailure;
        }
        finally
        {
            rangeSource?.Dispose();
            if (nextPlayer is not null) { try { nextPlayer.Source = null; if (ReferenceEquals(playerElement.MediaPlayer, nextPlayer)) playerElement.SetMediaPlayer(null); nextPlayer.Dispose(); } catch { } }
            source?.Dispose();
            stream?.Dispose();
        }
    }

    private async Task TryCompatFallbackAsync(int expectedVersion, bool resumePlay)
    {
        if (disposed || compatAttempted || isAudio || expectedVersion != version || lifetime.IsCancellationRequested) return;
        compatAttempted = true;
        request?.Cancel(); request?.Dispose();
        request = CancellationTokenSource.CreateLinkedTokenSource(lifetime.Token);
        var ct = request.Token;
        busy = true; failed = loaded = playing = false;
        ClearMedia();
        positionText.Text = "—";
        ViewerNotice.Set(status, AppText.L("互換形式で再生を準備しています…", "Preparing playback in compatible format..."));
        hideTimer.Stop(); UpdateControls();
        try
        {
            await OpenRangeStreamAsync(() => api.OpenVideoCompatRangeAsync(itemId, ct), 15, isCompat: true, expectedVersion, ct);
        }
        catch (OperationCanceledException) when (!lifetime.IsCancellationRequested && expectedVersion != version) { }
        catch (Exception compatEx) { if (!disposed && expectedVersion == version) ReportFailure(compatEx); }
        finally
        {
            if (!disposed && expectedVersion == version)
            {
                busy = false;
                UpdateControls();
                TitleChanged?.Invoke(WindowTitle);
                if (resumePlay && loaded && !failed && !playing) StartPlayback();
                if (!keyboardChrome && !failed) hideTimer.Start();
            }
        }
    }

    private async Task OpenCoreAsync(bool allowAutoPlay)
    {
        if (disposed||favorite.IsSaving) return;
        var current = ++version;
        compatAttempted = false;
        request?.Cancel(); request?.Dispose();
        request = CancellationTokenSource.CreateLinkedTokenSource(lifetime.Token);
        var cancellation = request.Token;
        busy = true; failed = loaded = playing = false;
        ClearMedia();
        positionText.Text = "—";
        ViewerNotice.Set(status,isAudio ? AppText.L("音声を読み込んでいます…", "Loading audio...") : AppText.L("動画を読み込んでいます…", "Loading video..."));
        hideTimer.Stop(); UpdateControls();
        try
        {
            await OpenRangeStreamAsync(isAudio ? () => api.OpenAudioRangeAsync(itemId, cancellation) : () => api.OpenVideoRangeAsync(itemId, cancellation), 8, isCompat: false, current, cancellation);
        }
        catch (OperationCanceledException) when (!lifetime.IsCancellationRequested && current != version) { }
        catch (Exception ex) when (!isAudio && !disposed && current == version && !cancellation.IsCancellationRequested
            && ex is not OperationCanceledException
            && ex is not HttpRequestException
            && ex is not ArchiveReadException { Status: HttpStatusCode.Forbidden or HttpStatusCode.NotFound or HttpStatusCode.Conflict or HttpStatusCode.ServiceUnavailable })
        {
            AppLog.Error(ex);
            compatAttempted = true;
            ClearMedia();
            ViewerNotice.Set(status, AppText.L("互換形式で再生を準備しています…", "Preparing playback in compatible format..."));
            try
            {
                await OpenRangeStreamAsync(() => api.OpenVideoCompatRangeAsync(itemId, cancellation), 15, isCompat: true, current, cancellation);
            }
            catch (OperationCanceledException) when (!lifetime.IsCancellationRequested && current != version) { }
            catch (Exception compatEx) { if (current == version) ReportFailure(compatEx); }
        }
        catch (Exception ex) { if (current == version) ReportFailure(ex); }
        finally
        {
            if (!disposed && current == version)
            {
                busy = false;
                UpdateControls();
                TitleChanged?.Invoke(WindowTitle);
                if (allowAutoPlay && loaded && !failed && !playing) StartPlayback();
                if (!keyboardChrome && !failed) hideTimer.Start();
            }
        }
    }

    private static bool IsNearEnd(TimeSpan pos, TimeSpan dur)
        => dur > TimeSpan.Zero && pos >= dur - TimeSpan.FromMilliseconds(Math.Min(350, dur.TotalMilliseconds * 0.25));

    private void HandlePlaybackEnded()
    {
        if (disposed || !loaded) return;
        var wasPlaying = playing;
        playing = false;
        ended = true;
        observedPlaying = false;
        stalledAtEndTicks = 0;
        positionTimer.Stop();
        position = duration;
        positionText.Text = VideoPlayerPolicy.FormatPosition(position, duration);
        ViewerNotice.Set(status);
        UpdateControls();
        if (wasPlaying) ShowChrome();
    }

    private void HandlePlaybackPaused(TimeSpan sessionPos)
    {
        if (disposed || !loaded || !playing) return;
        playing = false;
        observedPlaying = false;
        stalledAtEndTicks = 0;
        positionTimer.Stop();
        position = VideoPlayerPolicy.ClampSeek(sessionPos, duration);
        positionText.Text = VideoPlayerPolicy.FormatPosition(position, duration);
        ViewerNotice.Set(status);
        UpdateControls();
        ShowChrome();
    }

    private long seekGuardUntilTick;

    private void SyncPosition()
    {
        if (disposed || !loaded || !playing || mediaPlayer is null) return;
        var session = mediaPlayer.PlaybackSession;
        var state = session.PlaybackState;
        var sessionPos = session.Position;
        if (seekGuardUntilTick != 0)
        {
            if (Math.Abs((sessionPos - position).TotalMilliseconds) < 400 || Environment.TickCount64 >= seekGuardUntilTick)
            {
                seekGuardUntilTick = 0;
                if (sessionPos > position) position = VideoPlayerPolicy.ClampSeek(sessionPos, duration);
            }
        }
        else if (sessionPos > position)
        {
            position = VideoPlayerPolicy.ClampSeek(sessionPos, duration);
        }
        if (state == MediaPlaybackState.Playing) observedPlaying = true;
        if (!seekDragging && duration > TimeSpan.Zero)
        {
            if (state is MediaPlaybackState.Paused or MediaPlaybackState.None)
            {
                if (IsNearEnd(sessionPos, duration) || IsNearEnd(position, duration)) { HandlePlaybackEnded(); return; }
                if (observedPlaying && Environment.TickCount64 - lastMaximizeTick > 1500) { HandlePlaybackPaused(sessionPos); return; }
            }
            else if (state == MediaPlaybackState.Playing && observedPlaying && sessionPos >= duration - TimeSpan.FromMilliseconds(60))
            {
                if (Math.Abs((sessionPos - lastTickPosition).TotalMilliseconds) < 5)
                {
                    if (++stalledAtEndTicks >= 8) { mediaPlayer.Pause(); HandlePlaybackEnded(); return; }
                }
                else
                {
                    stalledAtEndTicks = 0;
                }
            }
            else
            {
                stalledAtEndTicks = 0;
            }
        }
        lastTickPosition = sessionPos;
        var formatted = VideoPlayerPolicy.FormatPosition(position, duration);
        if (positionText.Text != formatted) positionText.Text = formatted;
        SyncSeekBar();
    }

    private void StartPlayback(bool revealChrome = true)
    {
        if (!loaded || busy || failed || mediaPlayer is null || playing) return;
        if (ended || IsNearEnd(position, duration))
        {
            position = TimeSpan.Zero;
            mediaPlayer.PlaybackSession.Position = TimeSpan.Zero;
        }
        ended = false;
        observedPlaying = false;
        stalledAtEndTicks = 0;
        lastTickPosition = position;
        playing = true;
        mediaPlayer.Play();
        positionTimer.Start();
        ViewerNotice.Set(status);
        UpdateControls();
        if (revealChrome) ShowChrome();
    }

    private void TogglePlayPause(bool revealChrome = true)
    {
        if (!loaded || busy || failed || mediaPlayer is null) return;
        if (!playing) { StartPlayback(revealChrome); return; }
        var session = mediaPlayer.PlaybackSession;
        if (observedPlaying && session.PlaybackState is MediaPlaybackState.Paused or MediaPlaybackState.None && IsNearEnd(session.Position, duration))
        {
            playing = false;
            ended = true;
            StartPlayback(revealChrome);
            return;
        }
        playing = false;
        observedPlaying = false;
        stalledAtEndTicks = 0;
        positionTimer.Stop();
        mediaPlayer.Pause();
        var sessionPos = session.Position;
        if (sessionPos > position) position = VideoPlayerPolicy.ClampSeek(sessionPos, duration);
        positionText.Text = VideoPlayerPolicy.FormatPosition(position, duration);
        ViewerNotice.Set(status);
        UpdateControls();
        if (revealChrome) ShowChrome();
    }

    private void FinishSeekDrag()
    {
        if (!seekDragging) return;
        seekDragging = false;
        SeekTo(TimeSpan.FromSeconds(seekBar.Value), revealChrome: false);
        hideTimer.Start();
    }

    private void Seek(double deltaSeconds)=>SeekTo(position+TimeSpan.FromSeconds(deltaSeconds));

    private void SeekTo(TimeSpan target, bool revealChrome = true)
    {
        if(!loaded||busy||failed||mediaPlayer is null)return;
        ended = false;
        stalledAtEndTicks = 0;
        position=VideoPlayerPolicy.ClampSeek(target,duration);
        seekGuardUntilTick=Environment.TickCount64+350;
        mediaPlayer.PlaybackSession.Position=position;
        lastTickPosition = position;
        positionText.Text=VideoPlayerPolicy.FormatPosition(position,duration);
        ViewerNotice.Set(status);UpdateControls();
        if(revealChrome)ShowChrome();
    }
    private void SyncSeekBar()
    {
        if(seekDragging)return;
        updatingSeek=true;
        try{seekBar.Maximum=Math.Max(0.1,duration.TotalSeconds);seekBar.Value=Math.Clamp(position.TotalSeconds,0,seekBar.Maximum);}
        finally{updatingSeek=false;}
    }
    private void HideSeekPreview()
    {seekHover=false;previewWanted=-1;previewDisplayed=-1;previewTimer.Stop();seekPreview.Visibility=Visibility.Collapsed;seekImage.Source=null;}

    private async Task LoadSeekPreviewAsync()
    {
        if(disposed||previewBusy||!seekHover||previewWanted<0||previewWanted==previewDisplayed||mediaRange is null)return;
        var wanted=previewWanted;var current=version;var manifest=mediaRange.Manifest;
        previewBusy=true;previewRequest=CancellationTokenSource.CreateLinkedTokenSource(lifetime.Token,request!.Token);var token=previewRequest.Token;
        try
        {
            var bytes=await api.VideoFrameAsync(manifest,wanted,token);
            using var stream=new InMemoryRandomAccessStream();using(var writer=new DataWriter(stream)){writer.WriteBytes(bytes);await writer.StoreAsync().AsTask(token);writer.DetachStream();}stream.Seek(0);
            var bitmap=new BitmapImage();await bitmap.SetSourceAsync(stream).AsTask(token);
            if(!disposed&&current==version)
            {
                if(!previewFrames.ContainsKey(wanted)){previewFrameOrder.Enqueue(wanted);previewFrames[wanted]=bitmap;}
                while(previewFrameOrder.Count>8)previewFrames.Remove(previewFrameOrder.Dequeue());
                if(seekHover&&previewWanted==wanted)
                {seekImage.Source=bitmap;seekHint.Visibility=Visibility.Collapsed;previewDisplayed=wanted;seekTime.Text=VideoPlayerPolicy.FormatPosition(TimeSpan.FromMilliseconds(wanted),duration).Split(" / ")[0];AutomationProperties.SetName(seekImage,AppText.L(seekTime.Text+"のサムネイル", $"Thumbnail at {seekTime.Text}"));}
            }
        }
        catch(OperationCanceledException) { }
        catch(Exception)
        {
            if(!disposed&&current==version&&seekHover&&previewWanted==wanted)
            {previewDisplayed=wanted;seekHint.Text=AppText.L("サムネイルなし", "No thumbnail");seekHint.Visibility=Visibility.Visible;seekImage.Source=null;AutomationProperties.SetName(seekImage,AppText.L("サムネイルを取得できません。シークは利用できます", "Cannot load thumbnail. Seeking is still available"));}
        }
        finally
        {
            previewRequest?.Dispose();previewRequest=null;previewBusy=false;
            if(!disposed&&seekHover&&previewWanted>=0&&previewWanted!=previewDisplayed){previewTimer.Stop();previewTimer.Start();}
        }
    }

    private void AdjustVolume(int delta)
    {
        volume = VideoPlayerPolicy.ClampVolume(volume + delta);
        if (mediaPlayer is not null) mediaPlayer.Volume = volume / 100.0;
        UpdateControls(); ShowChrome();
    }

    private void ToggleMute()
    {
        muted = !muted;
        if (mediaPlayer is not null) mediaPlayer.IsMuted = muted;
        UpdateControls(); ShowChrome();
    }

    private void ClearMedia()
    {
        singleTapTimer.Stop();HideSeekPreview();previewRequest?.Cancel();previewFrames.Clear();previewFrameOrder.Clear();
        mediaRange?.Dispose();mediaRange=null;
        positionTimer.Stop();
        playing = false;
        ended = false;
        observedPlaying = false;
        stalledAtEndTicks = 0;
        duration = position = lastTickPosition = TimeSpan.Zero;
        if (mediaPlayer is not null)
        {
            try { mediaPlayer.Pause(); mediaPlayer.Source = null; playerElement.SetMediaPlayer(null); mediaPlayer.Dispose(); } catch { }
            mediaPlayer = null;
        }
        mediaSource?.Dispose(); mediaSource = null;
        mediaStream?.Dispose(); mediaStream = null;mediaRange?.Dispose();mediaRange=null;
    }

    private void ReportFailure(Exception ex)
    {
        if (disposed || lifetime.IsCancellationRequested) return;
        ClearMedia();
        failed = true; loaded = false;
        positionText.Text = "—";
        ViewerNotice.Set(status,ex switch
        {
            ArchiveReadException { Status: HttpStatusCode.Conflict } => ex.Message,
            ArchiveReadException { Status: HttpStatusCode.ServiceUnavailable } => AppText.L("ほかのメディアを読み込み中です。少し待って再試行してください。", "Another media file is loading. Wait a moment and retry."),
            ArchiveReadException { Status: HttpStatusCode.Forbidden } => ex.Message,
            OperationCanceledException => AppText.L("読み込みがタイムアウトしました。再試行してください。", "Loading timed out. Please retry."),
            HttpRequestException => AppText.L("接続できません。閉じてライブラリから再接続してください。", "Cannot connect. Close and reconnect from the library."),
            _ => AppText.L("この動画は再生できません（未対応の形式・コーデック）", "Cannot play this media (unsupported format or codec)")
        });
        ShowChrome();
    }

    private void UpdateControls()
    {
        favorite.UpdateAvailability(!disposed&&!busy&&loaded&&!failed);
        seekBar.IsEnabled=!busy&&loaded&&!failed;SyncSeekBar();
        playPause.IsEnabled = !busy && loaded;
        playPause.Content = new SymbolIcon(playing ? Symbol.Pause : Symbol.Play);
        AutomationProperties.SetName(playPause, playing ? AppText.L("一時停止", "Pause") : AppText.L("再生", "Play"));
        seekBack.IsEnabled = !busy && loaded && position > TimeSpan.Zero;
        seekForward.IsEnabled = !busy && loaded && position < duration;
        mute.IsEnabled = !busy;
        mute.Content = new SymbolIcon(muted ? Symbol.Mute : Symbol.Volume);
        AutomationProperties.SetName(mute, muted ? AppText.L("消音解除", "Unmute") : AppText.L("消音", "Mute"));
        volumeDown.IsEnabled = !busy && volume > 0;
        volumeUp.IsEnabled = !busy && volume < 100;
        updatingVolume=true;try{volumeSlider.Value=volume;volumeSlider.IsEnabled=!busy;}finally{updatingVolume=false;}
        volumeText.Text = muted ? AppText.L("消音", "Muted") : $"{volume}%";
        retry.Visibility = failed ? Visibility.Visible : Visibility.Collapsed;
        retry.IsEnabled = !busy && failed&&!favorite.IsSaving;
        openExternal.Visibility = !isAudio && failed && !busy ? Visibility.Visible : Visibility.Collapsed;
        openExternal.IsEnabled = !isAudio && failed && !busy && !favorite.IsSaving;
        hideTimer?.RefreshHoverHint();
    }

    public void Dispose()
    {
        if (disposed) return;
        disposed = true;
        favorite.Dispose();
        hideTimer.Dispose();menu.Hide();previewTimer.Stop();singleTapTimer.Stop();
        lifetime.Cancel();
        request?.Cancel();
        ClearMedia();
        request?.Dispose();
        lifetime.Dispose();
    }
}
