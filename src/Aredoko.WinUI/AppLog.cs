using System.IO;
namespace Aredoko_WinUI;
internal static class AppLog {
    private static readonly object StartupLock = new();
    internal static string? DirectoryForSession() =>
        Environment.GetEnvironmentVariable("LOCALAPPDATA") is {} root && Path.IsPathFullyQualified(root)
            ? Path.Combine(root,"Aredoko","logs") : null;
    // Fixed stage labels only: no media paths, queries, session tokens or DB contents.
    internal static void Startup(string stage) {
        var nonce=Environment.GetEnvironmentVariable("AREDOKO_STARTUP_NONCE");
        if(nonce is null||!System.Text.RegularExpressions.Regex.IsMatch(nonce,"\\A[0-9a-f]{32}\\z"))return;
        try {
            var directory=DirectoryForSession();if(directory is null)return;
            lock(StartupLock) {
                Directory.CreateDirectory(directory);
                File.AppendAllText(Path.Combine(directory,"frontend-startup-"+nonce+".log"),$"{DateTimeOffset.Now:O} {stage}\n");
            }
        } catch(IOException) { } catch(UnauthorizedAccessException) { } catch(ArgumentException) { }
    }
    public static void Error(Exception error) {
        try { var directory=DirectoryForSession();if(directory is null)return;
            var logFile=Path.Combine(directory,"winui.log");
            lock(StartupLock) {
                Directory.CreateDirectory(directory);
                File.AppendAllText(logFile,$"{DateTimeOffset.Now:O} {error}\n");
                var maxBytes=Math.Max(1024L*1024L,ViewerOptions.Value.MaxLogMb*1024L*1024L/4);
                var info=new FileInfo(logFile);
                if(info.Exists&&info.Length>maxBytes) {
                    var keep=(int)Math.Max(4096L,maxBytes/2);
                    byte[] tail;
                    using(var fs=new FileStream(logFile,FileMode.Open,FileAccess.Read,FileShare.Read)) {
                        fs.Seek(Math.Max(0,info.Length-keep),SeekOrigin.Begin);
                        tail=new byte[(int)Math.Min(keep,info.Length)];
                        var read=fs.Read(tail,0,tail.Length);
                        if(read<tail.Length)Array.Resize(ref tail,read);
                    }
                    var nl=Array.IndexOf(tail,(byte)'\n');
                    var offset=nl>=0&&nl+1<tail.Length?nl+1:0;
                    var marker=System.Text.Encoding.UTF8.GetBytes("[... older log entries trimmed to respect max log size ...]\n");
                    using var ws=new FileStream(logFile,FileMode.Create,FileAccess.Write,FileShare.Read);
                    ws.Write(marker,0,marker.Length);
                    ws.Write(tail,offset,tail.Length-offset);
                }
            }
        } catch(IOException) { } catch(UnauthorizedAccessException) { } catch(ArgumentException) { }
    }
}
