using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

namespace DafeiyuLauncher
{
    internal static class StopProgram
    {
        [STAThread]
        private static int Main(string[] args)
        {
            bool quiet = false;
            foreach (var a in args)
            {
                if (string.Equals(a, "--quiet", StringComparison.OrdinalIgnoreCase)) quiet = true;
            }

            string root = AppDomain.CurrentDomain.BaseDirectory;
            string script = Path.Combine(root, "stop_docker.ps1");
            if (!File.Exists(script))
            {
                if (!quiet)
                {
                    MessageBox.Show("未找到关闭脚本：\n" + script, "大肥鱼 v2 关闭失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
                }
                return 1;
            }

            try
            {
                var psi = new ProcessStartInfo
                {
                    FileName = "powershell.exe",
                    Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"" + script + "\"",
                    WorkingDirectory = root,
                    UseShellExecute = false,
                    CreateNoWindow = true
                };

                using (var proc = Process.Start(psi))
                {
                    proc.WaitForExit();
                    if (proc.ExitCode == 0)
                    {
                        if (!quiet)
                        {
                            MessageBox.Show("大肥鱼 v2 的 Docker 服务已安全停止。", "大肥鱼 v2", MessageBoxButtons.OK, MessageBoxIcon.Information);
                        }
                        return 0;
                    }

                    if (!quiet)
                    {
                        MessageBox.Show("关闭返回异常，请检查后台进程状态。", "大肥鱼 v2 关闭异常", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                    }
                    return 1;
                }
            }
            catch (Exception ex)
            {
                if (!quiet)
                {
                    MessageBox.Show("关闭异常：\n" + ex.Message, "大肥鱼 v2 关闭失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
                }
                return 1;
            }
        }
    }
}
