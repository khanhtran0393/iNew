using System;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using System.Collections.Generic;
using System.Windows.Forms;

internal static class InewLauncher
{
    private const string HomeUrl = "http://127.0.0.1:8000";
    private static readonly object LogLock = new object();
    private static string LogPath;

    [STAThread]
    private static int Main()
    {
        string installation = Path.GetFullPath(AppDomain.CurrentDomain.BaseDirectory);
        string mutexName;
        using (SHA256 hash = SHA256.Create())
        {
            byte[] digest = hash.ComputeHash(Encoding.UTF8.GetBytes(installation.ToUpperInvariant()));
            mutexName = "Local\\iNewLauncher_" + BitConverter.ToString(digest).Replace("-", "");
        }

        bool created;
        using (Mutex mutex = new Mutex(true, mutexName, out created))
        {
            if (!created)
            {
                if (IsInewHealthy())
                    OpenBrowser();
                else
                    ShowError("iNew đang khởi động. Vui lòng chờ cửa sổ trình duyệt xuất hiện.");
                return 0;
            }

            try
            {
                string logDirectory = Path.Combine(installation, "data", "logs");
                Directory.CreateDirectory(logDirectory);
                LogPath = Path.Combine(logDirectory, "launcher.log");
                Log("launcher", "Starting iNew source runtime.");

                if (IsInewHealthy())
                {
                    Log("launcher", "An existing healthy iNew server is available on port 8000.");
                    OpenBrowser();
                    return 0;
                }

                string python = Path.Combine(installation, ".venv", "Scripts", "python.exe");
                if (!File.Exists(python))
                {
                    Log("launcher", "Required .venv Python runtime was not found.");
                    ShowError("Thiếu bộ chạy Python của iNew tại:\n" + python +
                        "\nVui lòng khôi phục thư mục .venv của ứng dụng.");
                    return 2;
                }

                ProcessStartInfo start = new ProcessStartInfo();
                start.FileName = python;
                start.Arguments = "-B -m app.launcher";
                start.WorkingDirectory = installation;
                start.UseShellExecute = false;
                start.CreateNoWindow = true;
                start.RedirectStandardOutput = true;
                start.RedirectStandardError = true;
                start.StandardOutputEncoding = Encoding.UTF8;
                start.StandardErrorEncoding = Encoding.UTF8;
                start.EnvironmentVariables["PYTHONDONTWRITEBYTECODE"] = "1";
                start.EnvironmentVariables["PYTHONUTF8"] = "1";

                using (Process child = new Process())
                {
                    child.StartInfo = start;
                    child.OutputDataReceived += delegate(object sender, DataReceivedEventArgs e)
                    {
                        if (!String.IsNullOrEmpty(e.Data)) Log("stdout", Redact(e.Data));
                    };
                    child.ErrorDataReceived += delegate(object sender, DataReceivedEventArgs e)
                    {
                        if (!String.IsNullOrEmpty(e.Data)) Log("stderr", Redact(e.Data));
                    };
                    if (!child.Start())
                        throw new InvalidOperationException("Python process did not start.");
                    Log("launcher", "Child PID=" + child.Id);
                    child.BeginOutputReadLine();
                    child.BeginErrorReadLine();
                    child.WaitForExit();
                    Log("launcher", "Child exited with code=" + child.ExitCode);
                    if (child.ExitCode != 0)
                        ShowError("iNew đã dừng do lỗi khởi chạy. Xem nhật ký tại:\n" + LogPath);
                    return child.ExitCode;
                }
            }
            catch (Exception error)
            {
                Log("launcher", "Startup failed: " + error.GetType().Name);
                ShowError("Không khởi chạy được iNew. Kiểm tra bộ chạy .venv và quyền truy cập thư mục ứng dụng." +
                    (String.IsNullOrEmpty(LogPath) ? "" : "\nNhật ký: " + LogPath));
                return 1;
            }
            finally
            {
                mutex.ReleaseMutex();
            }
        }
    }

    private static bool IsInewHealthy()
    {
        try
        {
            HttpWebRequest request = (HttpWebRequest)WebRequest.Create(HomeUrl + "/health/info");
            request.Timeout = 2000;
            request.ReadWriteTimeout = 2000;
            request.AllowAutoRedirect = false;
            request.Proxy = null;
            using (HttpWebResponse response = (HttpWebResponse)request.GetResponse())
            {
                if (response.StatusCode != HttpStatusCode.OK) return false;
                using (StreamReader reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8))
                {
                    char[] buffer = new char[4097];
                    int length = reader.ReadBlock(buffer, 0, buffer.Length);
                    if (length > 4096) return false;
                    Dictionary<string, object> body = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(
                        new string(buffer, 0, length));
                    object app;
                    object status;
                    return body != null && body.TryGetValue("app", out app) &&
                        body.TryGetValue("status", out status) &&
                        String.Equals(Convert.ToString(status), "ok", StringComparison.OrdinalIgnoreCase) &&
                        Convert.ToString(app).StartsWith("iNew", StringComparison.OrdinalIgnoreCase);
                }
            }
        }
        catch
        {
            return false;
        }
    }

    private static void OpenBrowser()
    {
        try
        {
            Process.Start(new ProcessStartInfo(HomeUrl) { UseShellExecute = true });
        }
        catch
        {
            ShowError("iNew đang chạy. Mở trình duyệt tại " + HomeUrl);
        }
    }

    private static string Redact(string line)
    {
        if (Regex.IsMatch(line, @"(?i)(authorization|cookie|password|passwd|secret|api[ _-]?key|access[ _-]?token|refresh[ _-]?token|bearer\s)"))
            return "[Credential-bearing application log line withheld]";
        line = Regex.Replace(line, @"(?i)(https?://[^\s?\""']+)\?[^\s]+", "$1?[redacted]");
        line = Regex.Replace(line, @"(?i)https?://[^\s/@]+:[^\s/@]+@", "https://[redacted]@");
        return Regex.Replace(line, @"[A-Za-z0-9_+/.=-]{32,}", "[redacted token]");
    }

    private static void Log(string channel, string message)
    {
        if (String.IsNullOrEmpty(LogPath)) return;
        lock (LogLock)
        {
            try
            {
                File.AppendAllText(LogPath, DateTimeOffset.Now.ToString("o") + " [" + channel + "] " + message +
                    Environment.NewLine, Encoding.UTF8);
            }
            catch
            {
                // A logging error must not interrupt the running application.
            }
        }
    }

    private static void ShowError(string message)
    {
        MessageBox.Show(message, "iNew", MessageBoxButtons.OK, MessageBoxIcon.Information);
    }
}
