using System.ComponentModel;
using System.Runtime.InteropServices;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;

namespace Aredoko_WinUI;

// One owned native window. The OS title bar remains; content has no dialog bezel.
internal sealed class ViewerWindow : Window
{
    [DllImport("user32.dll", SetLastError=true)] private static extern IntPtr SetWindowLongPtrW(IntPtr hwnd,int index,IntPtr value);
    [DllImport("user32.dll")] private static extern bool EnableWindow(IntPtr hwnd,bool enabled);
    [DllImport("user32.dll")] private static extern bool IsWindowEnabled(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern IntPtr SendMessageW(IntPtr hwnd,uint msg,IntPtr wParam,IntPtr lParam);
    private readonly TaskCompletionSource closed=new(TaskCreationOptions.RunContinuationsAsynchronously);
    private readonly IntPtr owner;
    private readonly UIElement? ownerContent;
    private readonly bool ownerWasEnabled;
    private bool ownerWasHitTestVisible=true;
    private bool ownerSuspended;
    private Microsoft.UI.Dispatching.DispatcherQueueTimer? ownerToolTipSweepTimer;
    private int ownerToolTipSweepCount;
    private IViewerWindowTitle? titleSource;
    private bool preparingClose,closePrepared;
    public Func<Task>? BeforeCloseAsync {get;set;}
    public ViewerWindow(Grid content,string title,string id)
    {
        Title="Aredoko — "+title;
        titleSource=content as IViewerWindowTitle;
        if(titleSource is not null){Title=titleSource.WindowTitle;titleSource.TitleChanged+=UpdateTitle;}
        owner=WinRT.Interop.WindowNative.GetWindowHandle(MainWindow.Current);
        ownerContent=MainWindow.Current.Content;
        var handle=WinRT.Interop.WindowNative.GetWindowHandle(this);
        Marshal.SetLastPInvokeError(0);
        var previous=SetWindowLongPtrW(handle,-8,owner);
        if(previous==IntPtr.Zero && Marshal.GetLastPInvokeError()!=0)
        {var error=Marshal.GetLastPInvokeError();Close();throw new Win32Exception(error);}
        AutomationProperties.SetAutomationId(content,id);AutomationProperties.SetName(content,title);
        Content=content;AppWindow.SetIcon(System.IO.Path.Combine(AppContext.BaseDirectory,"Assets","AppIcon.ico"));
        var main=MainWindow.Current.AppWindow;
        AppWindow.MoveAndResize(new Windows.Graphics.RectInt32(main.Position.X,main.Position.Y,main.Size.Width,main.Size.Height));
        ownerWasEnabled=IsWindowEnabled(owner);
        AppWindow.Closing+=async(_,args)=>
        {
            if(BeforeCloseAsync is null||closePrepared)return;
            args.Cancel=true;await RequestCloseAsync();
        };
        Closed+=(_,_)=>
        {
            if(titleSource is not null)titleSource.TitleChanged-=UpdateTitle;
            titleSource=null;
            RestoreOwner();
            closed.TrySetResult();
            Content=null;
        };
    }
    private void DismissOwnerToolTips()
    {
        if(ownerContent?.XamlRoot is not { } root)return;
        foreach(var popup in VisualTreeHelper.GetOpenPopupsForXamlRoot(root))
            if(popup.Child is ToolTip tip){tip.IsOpen=false;popup.IsOpen=false;}
    }
    private void StartOwnerToolTipSweep()
    {
        ownerToolTipSweepCount=0;
        if(ownerToolTipSweepTimer is null)
        {
            ownerToolTipSweepTimer=DispatcherQueue.CreateTimer();
            ownerToolTipSweepTimer.Interval=TimeSpan.FromMilliseconds(100);
            ownerToolTipSweepTimer.Tick+=(_,_)=>
            {
                DismissOwnerToolTips();
                if(++ownerToolTipSweepCount>=6)ownerToolTipSweepTimer?.Stop();
            };
        }
        ownerToolTipSweepTimer.Stop();
        ownerToolTipSweepTimer.Start();
    }
    private void SuspendOwner()
    {
        if(ownerSuspended)return;
        ownerSuspended=true;
        SendMessageW(owner,0x001F,IntPtr.Zero,IntPtr.Zero);
        SendMessageW(owner,0x02A3,IntPtr.Zero,IntPtr.Zero);
        ownerWasHitTestVisible=ownerContent?.IsHitTestVisible??true;
        if(ownerContent is not null)ownerContent.IsHitTestVisible=false;
        DismissOwnerToolTips();
        if(ownerWasEnabled)EnableWindow(owner,false);
    }
    private void RestoreOwner()
    {
        ownerToolTipSweepTimer?.Stop();
        if(!ownerSuspended)return;
        ownerSuspended=false;
        if(ownerContent is not null)ownerContent.IsHitTestVisible=ownerWasHitTestVisible;
        if(ownerWasEnabled)EnableWindow(owner,true);
    }
    private void UpdateTitle(string value)=>Title=value;
    public void ToggleMaximize()
    {
        if(AppWindow.Presenter is Microsoft.UI.Windowing.OverlappedPresenter presenter)
        {
            if(presenter.State==Microsoft.UI.Windowing.OverlappedPresenterState.Maximized)presenter.Restore();
            else presenter.Maximize();
        }
    }
    public void SwapContent(Grid nextContent,string title,string id)
    {
        if(titleSource is not null)titleSource.TitleChanged-=UpdateTitle;
        titleSource=nextContent as IViewerWindowTitle;
        Title=titleSource?.WindowTitle??("Aredoko — "+title);
        if(titleSource is not null)titleSource.TitleChanged+=UpdateTitle;
        AutomationProperties.SetAutomationId(nextContent,id);
        AutomationProperties.SetName(nextContent,title);
        Content=nextContent;
    }
    public async Task ShowAsync(Func<Task> load)
    {
        SuspendOwner();
        try
        {
            Activate();
            DismissOwnerToolTips();
            StartOwnerToolTipSweep();
            _ = load();
            await closed.Task;
        }
        finally { RestoreOwner(); }
    }
    // AppWindow.Closing covers system close affordances. Buttons/Escape and
    // owner shutdown also use this explicit path before Window.Close().
    public new void Close()=>_=RequestCloseAsync();
    internal void ForceCloseFromOwner()
    {
        if(closePrepared)return;
        BeforeCloseAsync=null;
        closePrepared=true;
        try{base.Close();}
        catch(Exception ex)
        {
            RestoreOwner();
            closed.TrySetResult();
            AppLog.Error(ex);
        }
    }
    public async Task RequestCloseAsync()
    {
        if(preparingClose||closePrepared)return;preparingClose=true;
        try
        {
            if(BeforeCloseAsync is not null)
            {
                try{await BeforeCloseAsync().WaitAsync(TimeSpan.FromSeconds(3));}
                catch(TimeoutException){AppLog.Error(new TimeoutException("Timed out waiting for viewer state flush before close."));}
                catch(Exception flushEx){AppLog.Error(flushEx);}
            }
            closePrepared=true;base.Close();
        }
        catch(Exception ex)
        {
            closePrepared=false;
            RestoreOwner();
            closed.TrySetResult();
            AppLog.Error(ex);
        }
        finally{preparingClose=false;}
    }
}
