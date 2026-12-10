// Studio-only handoff using Microsoft's official same-session WebView2 API.
// No navigation, JavaScript, database decryption, injection or Studio patches.
// Stdout is a PRIVATE parent pipe, never a log, MCP output or command argument.
using System;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;

internal static class StudioWebViewAuth
{
    [DllImport("user32.dll")]
    private static extern bool SetProcessDpiAwarenessContext(IntPtr context);
    private static readonly Regex Cookie = new Regex(@"\A[A-Za-z0-9._~-]{16,512}\z");
    private static CoreWebView2Controller controller;
    private static bool expired;

    private static void CloseController()
    {
        if (controller == null) return;
        try { controller.Close(); } catch { }
        controller = null;
    }

    [STAThread]
    private static int Main(string[] args)
    {
        uint expectedBrowser;
        if (args.Length != 2 || !uint.TryParse(args[0], out expectedBrowser) || expectedBrowser == 0
            || !Regex.IsMatch(args[1], @"\A[A-Za-z0-9-]{1,35}\z")) return 2;
        // Tauri uses per-monitor-v2; mismatched DPI blocks session sharing.
        if (!SetProcessDpiAwarenessContext(new IntPtr(-4))) return 9;
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        SynchronizationContext.SetSynchronizationContext(new WindowsFormsSynchronizationContext());
        using (var host = new Form())
        using (var timer = new System.Windows.Forms.Timer())
        {
            host.ShowInTaskbar = false;
            host.FormBorderStyle = FormBorderStyle.None;
            host.Size = new System.Drawing.Size(1, 1);
            IntPtr handle = host.Handle; // Never Show(): preserve the old UI.
            int exitCode = 3;
            timer.Interval = 12000;
            timer.Tick += (sender, e) => {
                expired = true;
                exitCode = 4;
                CloseController(); // close on the owning STA before its pump ends
                Application.ExitThread();
            };
            timer.Start();
            RunAsync(handle, expectedBrowser, args[1]).ContinueWith(task => {
                if (!expired) exitCode = task.Status == TaskStatus.RanToCompletion ? task.Result : 5;
                // Never print SDK exceptions: they may contain sensitive data.
                CloseController();
                Application.ExitThread();
            }, TaskScheduler.FromCurrentSynchronizationContext());
            Application.Run();
            expired = true;
            CloseController();
            return exitCode;
        }
    }

    private static async Task<int> RunAsync(IntPtr handle, uint expectedBrowser, string language)
    {
        string app = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "com.kohaku.terrarium");
        string root = Path.Combine(app, "EBWebView");
        foreach (string dir in new [] { app, root, Path.Combine(root, "Default") })
        {
            if (!Directory.Exists(dir) || (File.GetAttributes(dir) & FileAttributes.ReparsePoint) != 0) return 6;
        }
        var options = new CoreWebView2EnvironmentOptions();
        options.AdditionalBrowserArguments = "--disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection --autoplay-policy=no-user-gesture-required";
        options.Language = language;
        options.AreBrowserExtensionsEnabled = false;
        // The WebView2 API appends EBWebView: Tauri passes its app-data ROOT.
        var environment = await CoreWebView2Environment.CreateAsync(null, app, options);
        if (expired) return 4;
        controller = await environment.CreateCoreWebView2ControllerAsync(handle);
        if (expired) { CloseController(); return 4; }
        try
        {
            controller.IsVisible = false;
            var view = controller.CoreWebView2;
            // Refuse a separate process/profile BEFORE requesting any cookies.
            if (view.BrowserProcessId != expectedBrowser) return 7;
            if (Path.GetFullPath(view.Profile.ProfilePath).TrimEnd(Path.DirectorySeparatorChar)
                != Path.GetFullPath(Path.Combine(root, "Default")).TrimEnd(Path.DirectorySeparatorChar)
                || view.Profile.IsInPrivateModeEnabled) return 10;
            view.Settings.IsScriptEnabled = false;
            view.Settings.IsWebMessageEnabled = false;
            view.Settings.AreDevToolsEnabled = false;
            view.NavigationStarting += (sender, e) => { e.Cancel = true; };
            var cookies = await view.CookieManager.GetCookiesAsync("http://127.0.0.1:8001/");
            if (expired) return 4;
            var launch = cookies.Where(c => c.Name == "kt_launch" && c.Domain == "127.0.0.1" && c.Path == "/").ToList();
            if (launch.Count != 1 || !Cookie.IsMatch(launch[0].Value)) return 8;
            Console.Out.Write(launch[0].Value);
            return 0;
        }
        finally { CloseController(); }
    }
}
