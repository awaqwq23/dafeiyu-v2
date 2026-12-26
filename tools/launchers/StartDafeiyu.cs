using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Threading;
using System.Net;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Collections.Generic;

namespace DafeiyuLauncher
{
    internal static class StartProgram
    {
        private const string MutexName = @"Local\DafeiyuV2.Console.Worker";
        private const string StopName = @"Local\DafeiyuV2.Console.Stop";
        private const string Url = "http://127.0.0.1:18765";
        private const int AlreadyRunning = 3;
        private static readonly string Root = AppDomain.CurrentDomain.BaseDirectory;
        private static readonly string ErrorLog = Path.Combine(Root, "data", "console-session-error.log");

        private static bool TryOwn(Mutex gate)
        {
            try { return gate.WaitOne(0); }
            catch (AbandonedMutexException) { return true; }
        }

        private static int Script(string file, string options)
        {
            var start = new ProcessStartInfo("powershell.exe", "-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File \""
                + Path.Combine(Root, file) + "\" -Managed " + options);
            start.WorkingDirectory = Root;
            start.UseShellExecute = false;
            start.CreateNoWindow = true;
            start.RedirectStandardError = true;
            using (var process = Process.Start(start))
            {
                string detail = process.StandardError.ReadToEnd().Trim();
                process.WaitForExit();
                if (process.ExitCode != 0 && detail.Length > 0)
                    RecordError(file + ": " + detail.Substring(Math.Max(0, detail.Length - 3000)));
                return process.ExitCode;
            }
        }

        private static void RecordError(string message)
        {
            File.AppendAllText(ErrorLog, DateTime.Now.ToString("s") + " " + message + Environment.NewLine);
        }

        private static int Shutdown(bool explicitStop)
        {
            int code = Script("stop_docker.ps1", explicitStop ? "-ExplicitStop" : "");
            if (code != 0) RecordError("关闭失败，退出码 " + code + "。请运行一键关闭重试。");
            return code;
        }

        private static int Stop()
        {
            using (var stop = new EventWaitHandle(false, EventResetMode.ManualReset, StopName))
            using (var gate = new Mutex(false, MutexName))
            {
                if (TryOwn(gate))
                {
                    try { return Shutdown(true); }
                    finally { gate.ReleaseMutex(); }
                }
                stop.Set();
                // The watcher releases the mutex after its cleanup. Check the result
                // independently so an interrupted watcher cannot report success.
                try { gate.WaitOne(); }
                catch (AbandonedMutexException) { }
                try { return Shutdown(true); }
                finally { gate.ReleaseMutex(); }
            }
        }

        private static int Watch(int ownerId, long startTicks, string readyName, bool build)
        {
            using (var stop = new EventWaitHandle(false, EventResetMode.ManualReset, StopName))
            using (var gate = new Mutex(false, MutexName))
            {
                if (!TryOwn(gate)) return AlreadyRunning;
                try
                {
                    Process owner;
                    try { owner = Process.GetProcessById(ownerId); }
                    catch (ArgumentException) { return 0; }
                    using (owner)
                    using (var ready = EventWaitHandle.OpenExisting(readyName))
                    {
                        if (owner.StartTime.ToUniversalTime().Ticks != startTicks || owner.HasExited || stop.WaitOne(0))
                            return 0;
                        try
                        {
                            MonitorStack(owner, stop, ready, build);
                        }
                        finally
                        {
                            if (Shutdown(false) != 0) throw new IOException("关闭大肥鱼失败。");
                        }
                        return 0;
                    }
                }
                finally { gate.ReleaseMutex(); }
            }
        }

        private static TimeSpan NextCheck(TimeSpan elapsed)
        {
            if (elapsed < TimeSpan.FromMinutes(3))
                return TimeSpan.FromSeconds(10 * (1 + (int)elapsed.TotalSeconds / 10));
            return elapsed + TimeSpan.FromMinutes(10);
        }

        private static void MonitorStack(Process owner, EventWaitHandle stop, EventWaitHandle ready, bool build)
        {
            var clock = Stopwatch.StartNew();
            TimeSpan nextCheck = TimeSpan.Zero;
            Task<int> startup = null;
            bool initialized = false;
            string previousWeb = null, previousQq = null;
            try
            {
                while (!owner.HasExited && !stop.WaitOne(0))
                {
                    if (startup != null && startup.IsCompleted)
                    {
                        if (startup.Result == 0)
                        {
                            initialized = true;
                            ready.Set();
                        }
                        else RecordError("启动或恢复失败，退出码 " + startup.Result + "，将在下次检查时重试。");
                        startup = null;
                    }
                    if (clock.Elapsed >= nextCheck)
                    {
                        nextCheck = NextCheck(clock.Elapsed);
                        var status = ReadStatus();
                        if (status[0] != previousWeb) Console.WriteLine("网页控制台：" + status[0]);
                        if (status[1] != previousQq) Console.WriteLine("QQ：" + status[1]);
                        previousWeb = status[0];
                        previousQq = status[1];
                        if (startup == null && (!initialized || status[0] == "离线" || status[1] == "断开")
                            && !owner.HasExited && !stop.WaitOne(0))
                        {
                            string options = initialized ? "-Recover" : build ? "-Build" : "";
                            startup = Task.Factory.StartNew(() => Script("start_docker.ps1", options));
                        }
                    }
                    stop.WaitOne(200);
                }
            }
            finally
            {
                // Finish an in-flight start before shutdown so it cannot bring the stack back afterwards.
                if (startup != null) startup.Wait();
            }
        }

        private static void OpenConsole()
        {
            try { Process.Start(new ProcessStartInfo(Url) { UseShellExecute = true }); }
            catch { Console.WriteLine("请在浏览器中打开 " + Url); }
        }

        private static string[] ReadStatus()
        {
            try
            {
                var request = (HttpWebRequest)WebRequest.Create(Url + "/health");
                request.Proxy = null;
                request.Timeout = 1500;
                request.ReadWriteTimeout = 1500;
                using (var response = request.GetResponse())
                using (var reader = new StreamReader(response.GetResponseStream()))
                {
                    var health = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(reader.ReadToEnd());
                    if (!health.ContainsKey("ok") || !Object.Equals(health["ok"], true))
                        return new[] { "离线", "连接待确认（网页控制台离线）" };
                    object state;
                    health.TryGetValue("qq_state", out state);
                    string qq = state as string;
                    return new[] { "在线", qq == "connected" ? "已连接" :
                        qq == "waiting_login" ? "等待登录扫码" : qq == "connecting" ? "正在连接" :
                        qq == "disconnected" ? "断开" : "状态待确认" };
                }
            }
            catch { return new[] { "离线", "连接待确认（网页控制台离线）" }; }
        }

        private static int RunWindow(bool openBrowser, bool build)
        {
            Console.Title = "大肥鱼控制台";
            Console.WriteLine("大肥鱼控制台   " + Url);
            Console.WriteLine("关闭本窗口或按 Q 即可关机。按 O 打开网页控制台。");
            Console.WriteLine("正在连接 Docker 和大肥鱼……");
            string readyName = @"Local\DafeiyuV2.Ready." + Guid.NewGuid().ToString("N");
            using (var ready = new EventWaitHandle(false, EventResetMode.ManualReset, readyName))
            using (var owner = Process.GetCurrentProcess())
            {
                string args = "--watch " + owner.Id + " " + owner.StartTime.ToUniversalTime().Ticks
                    + " " + readyName + (build ? " --build" : "");
                var start = new ProcessStartInfo(owner.MainModule.FileName, args) {
                    WorkingDirectory = Root, UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true
                };
                using (var worker = Process.Start(start))
                {
                    bool online = false;
                    worker.OutputDataReceived += (sender, line) => {
                        if (line.Data != null) Console.WriteLine(line.Data);
                    };
                    worker.BeginOutputReadLine();
                    while (!worker.WaitForExit(200))
                    {
                        if (!online && ready.WaitOne(0))
                        {
                            online = true;
                            Console.WriteLine("服务已启动。此窗口控制大肥鱼的运行。");
                            if (openBrowser) OpenConsole();
                        }
                        if (!Console.IsInputRedirected && Console.KeyAvailable)
                        {
                            var key = Console.ReadKey(true).Key;
                            if (key == ConsoleKey.Q)
                            {
                                // Exiting the owner triggers the same path as closing X.
                                return 0;
                            }
                            if (online && key == ConsoleKey.O) OpenConsole();
                        }
                    }
                    int code = worker.ExitCode;
                    if (code == AlreadyRunning) Console.WriteLine("另一个大肥鱼窗口已在运行或正在关机。");
                    else if (code != 0) Console.WriteLine("操作失败，详见 " + ErrorLog);
                    return code;
                }
            }
        }

        private static int Main(string[] args)
        {
            try
            {
                bool build = Array.IndexOf(args, "--build") >= 0;
                if (args.Length >= 4 && args[0] == "--watch")
                    return Watch(int.Parse(args[1], CultureInfo.InvariantCulture),
                        long.Parse(args[2], CultureInfo.InvariantCulture), args[3], build);
                if (Array.IndexOf(args, "--stop") >= 0) return Stop();
                return RunWindow(Array.IndexOf(args, "--no-browser") < 0, build);
            }
            catch (Exception ex)
            {
                RecordError(ex.GetType().Name + ": " + ex.Message);
                return 1;
            }
        }
    }
}
