using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Windows.Forms;

// The distribution root is deliberately separate from immutable application code.
internal static class PortableLauncher
{
    private static readonly object LogLock = new object();
    [STAThread]
    private static int Main()
    {
        string root = AppDomain.CurrentDomain.BaseDirectory.TrimEnd(Path.DirectorySeparatorChar);
        string core = Path.Combine(root, "Software Core");
        string logs = Path.Combine(root, "User Data", "Logs");
        string log = Path.Combine(logs, "launcher.log");
        try
        {
            AssertOrdinaryPath(core);
            AssertOrdinaryPath(logs);
            Directory.CreateDirectory(logs);
            AssertOrdinaryPath(log);
            string script = Path.Combine(core, "Application", "App", "rnaseq_gui.ps1");
            if (!File.Exists(script)) throw new FileNotFoundException("Software Core is missing. Keep it beside Bacterial RNA Analysis.exe.", script);
            string shell = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
            if (!Environment.Is64BitProcess && Environment.Is64BitOperatingSystem)
                shell = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "Sysnative", "WindowsPowerShell", "v1.0", "powershell.exe");
            using (var output = new StreamWriter(log, false, new UTF8Encoding(false)))
            using (var process = new Process())
            {
                output.AutoFlush = true;
                output.WriteLine(DateTime.UtcNow.ToString("o") + " Starting Portable");
                process.StartInfo = new ProcessStartInfo(shell, "-NoLogo -NoProfile -ExecutionPolicy Bypass -STA -File \"" + script + "\"") {
                    WorkingDirectory = core, UseShellExecute = false, CreateNoWindow = true,
                    RedirectStandardOutput = true, RedirectStandardError = true
                };
                // Windows PowerShell must discover its own inbox modules, even when
                // launched from PowerShell 7, Codex, or another custom environment.
                process.StartInfo.EnvironmentVariables.Remove("PSModulePath");
                DataReceivedEventHandler receive = delegate(object sender, DataReceivedEventArgs e) {
                    if (e.Data != null) lock (LogLock) output.WriteLine(e.Data);
                };
                process.OutputDataReceived += receive;
                process.ErrorDataReceived += receive;
                if (!process.Start()) throw new InvalidOperationException("PowerShell could not start.");
                process.BeginOutputReadLine(); process.BeginErrorReadLine();
                process.WaitForExit();
                if (process.ExitCode != 0) throw new InvalidOperationException("The application exited with status " + process.ExitCode + ". See " + log + " for details.");
            }
            return 0;
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, "Bacterial RNA Analysis", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    private static void AssertOrdinaryPath(string value)
    {
        for (string current = Path.GetFullPath(value); current != null; current = Path.GetDirectoryName(current))
        {
            try { if ((File.GetAttributes(current) & FileAttributes.ReparsePoint) != 0) throw new IOException("Linked application or data paths are not supported: " + current); }
            catch (FileNotFoundException) { }
            catch (DirectoryNotFoundException) { }
        }
    }
}
