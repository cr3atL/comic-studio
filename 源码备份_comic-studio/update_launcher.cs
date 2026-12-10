// Windows .NET Framework launcher. The same executable runs outside the
// installation during replacement. Its verification key is a build resource.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

internal static class UpdateLauncher {
    const string App = "ComicStudioApp.exe";
    const string Repo = "cr3atL/comic-studio-v10";
    static readonly JavaScriptSerializer Json = new JavaScriptSerializer { MaxJsonLength = 8388608 };
    static string Root, State, Transaction;

    public class Blob { public long size {get;set;} public string sha256 {get;set;} }
    public class Manifest {
        public int schema {get;set;} public string repo {get;set;} public string platform {get;set;}
        public string version {get;set;} public string notes {get;set;}
        public Dictionary<string, Blob> files {get;set;}
    }
    public class Record {
        public string id {get;set;} public string version {get;set;}
        public string notes {get;set;} public string reason {get;set;}
    }
    public class Journal {
        public string pending {get;set;} public string dataDir {get;set;}
        public Dictionary<string,string> original {get;set;}
        public Record installed {get;set;} public Record failed {get;set;}
    }

    static string Checked(string path) {
        path = Path.GetFullPath(path);
        for (string p = path; p != null; p = Path.GetDirectoryName(p)) {
            try {
                if ((File.GetAttributes(p) & FileAttributes.ReparsePoint) != 0)
                    throw new IOException("更新路径包含链接或目录联接。");
            } catch (FileNotFoundException) {} catch (DirectoryNotFoundException) {}
        }
        return path;
    }
    static bool Within(string path, string dir) {
        return String.Equals(path, dir, StringComparison.OrdinalIgnoreCase)
            || path.StartsWith(dir.TrimEnd('\\') + "\\", StringComparison.OrdinalIgnoreCase);
    }
    static void GuardData(string path, string dataDir) {
        if (!String.IsNullOrEmpty(dataDir) && Within(path, Path.GetFullPath(dataDir)))
            throw new IOException("更新文件与自定义数据目录重叠。");
    }
    static string Target(string name, string dataDir) {
        if (name != App && name != "assets/commercial_assets.json" && name != "assets/jianying_templates.json"
                && !name.StartsWith("_internal/", StringComparison.Ordinal))
            throw new IOException("文件不在程序管理目录内。");
        foreach (string part in name.Split('/')) {
            if (!Regex.IsMatch(part, @"\A[a-zA-Z0-9_.+() -]+\z") || part.EndsWith(".") || part.EndsWith(" ")
                    || Regex.IsMatch(part, @"^(CON|AUX|PRN|NUL|COM[0-9]|LPT[0-9])(\.|$)", RegexOptions.IgnoreCase))
                throw new IOException("无效的更新文件名。");
        }
        string dest = Checked(Path.Combine(Root, name));
        GuardData(dest, dataDir);
        return dest;
    }
    static void SetRoot(string root) {
        Root = Checked(root);
        State = Checked(Path.Combine(Root, ".comicstudio-update"));
    }
    static void SetTransaction(string id) {
        if (!Regex.IsMatch(id, @"\A[a-f0-9]{32}\z")) throw new IOException("无效的更新记录。");
        Transaction = Checked(Path.Combine(State, id));
    }
    static string Tx(string path) { return Checked(Path.Combine(Transaction, path)); }
    static string Hash(string path) {
        using (var file = File.OpenRead(Checked(path)))
        using (var sha = SHA256.Create())
            return BitConverter.ToString(sha.ComputeHash(file)).Replace("-", "").ToLowerInvariant();
    }
    static byte[] Verify(string manifest, string signature) {
        byte[] bytes = File.ReadAllBytes(Checked(manifest));
        using (var key = new RSACryptoServiceProvider(new CspParameters(24) { Flags = CspProviderFlags.CreateEphemeralKey }))
        using (var pem = new StreamReader(Assembly.GetExecutingAssembly().GetManifestResourceStream("ReleasePublicKey"))) {
            key.FromXmlString(pem.ReadToEnd());
            if (!key.VerifyData(bytes, "SHA256", File.ReadAllBytes(Checked(signature))))
                throw new IOException("更新清单签名不符。");
        }
        return bytes;
    }
    static Manifest ReadManifest() {
        var bytes = Verify(Tx("manifest.json"), Tx("manifest.sig"));
        var m = Json.Deserialize<Manifest>(Encoding.UTF8.GetString(bytes));
        if (m.schema != 1 || m.repo != Repo || m.platform != "windows-x64" || m.files == null
                || !m.files.ContainsKey(App) || m.files.Keys.Distinct(StringComparer.OrdinalIgnoreCase).Count() != m.files.Count)
            throw new IOException("更新清单不适用。");
        return m;
    }
    static Journal ReadJournal() {
        var path = Checked(Path.Combine(State, "state.json"));
        return File.Exists(path) ? Json.Deserialize<Journal>(File.ReadAllText(path)) : new Journal();
    }
    static void WriteAtomic(string path, Action<FileStream> write) {
        Checked(path);
        var tmp = Checked(path + "." + Guid.NewGuid().ToString("N") + ".tmp");
        try {
            using (var stream = new FileStream(tmp, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                write(stream);
                stream.Flush(true);
            }
            if (File.Exists(path)) File.Replace(tmp, path, null);
            else File.Move(tmp, path);
        } finally { File.Delete(tmp); }
    }
    static void WriteText(string path, string text) {
        byte[] bytes = Encoding.UTF8.GetBytes(text);
        WriteAtomic(path, file => file.Write(bytes, 0, bytes.Length));
    }
    static void Save(Journal j) { WriteText(Path.Combine(State, "state.json"), Json.Serialize(j)); }
    static void Copy(string src, string dest) {
        Directory.CreateDirectory(Path.GetDirectoryName(Checked(dest)));
        WriteAtomic(dest, output => { using (var input = File.OpenRead(Checked(src))) input.CopyTo(output); });
    }
    static void Clean(string path) {
        foreach (var file in Directory.GetFiles(Checked(path))) File.Delete(Checked(file));
        foreach (var dir in Directory.GetDirectories(path)) Clean(Checked(dir));
        Directory.Delete(path);
    }
    static void CleanTransaction() {
        try { Clean(Transaction); } catch (IOException) {} catch (UnauthorizedAccessException) {}
    }
    static FileStream Gate() {
        Directory.CreateDirectory(State);
        return new FileStream(Checked(Path.Combine(State, "install.lock")), FileMode.OpenOrCreate,
                              FileAccess.ReadWrite, FileShare.None);
    }
    static FileStream LaunchGate() {
        try { return Gate(); }
        catch (UnauthorizedAccessException) {
            // A read-only installation can still open a writable external workspace.
            string path = Checked(Path.Combine(State, "install.lock"));
            return File.Exists(path) ? File.OpenRead(path) : null;
        }
    }
    static string Quote(string arg) {
        return "\"" + Regex.Replace(Regex.Replace(arg, "(\\\\*)\"", "$1$1\\\""), "(\\\\+)$", "$1$1") + "\"";
    }
    static Process Start(string[] args, string trial) {
        var start = new ProcessStartInfo(Checked(Path.Combine(Root, App)), String.Join(" ", args.Select(Quote))) {
            WorkingDirectory = Root, UseShellExecute = false
        };
        start.EnvironmentVariables.Remove("COMICSTUDIO_UPDATE_TRIAL");
        if (trial != null) start.EnvironmentVariables["COMICSTUDIO_UPDATE_TRIAL"] = trial;
        return Process.Start(start);
    }
    static bool OtherApp(int allowed) {
        string path = Checked(Path.Combine(Root, App));
        foreach (var p in Process.GetProcessesByName(Path.GetFileNameWithoutExtension(App))) {
            using (p) {
                if (p.Id == allowed) continue;
                try { if (String.Equals(p.MainModule.FileName, path, StringComparison.OrdinalIgnoreCase)) return true; }
                catch (InvalidOperationException) {}
                catch (System.ComponentModel.Win32Exception) { if (!p.HasExited) throw; }
            }
        }
        return false;
    }
    static void EnsureIdle() {
        if (OtherApp(-1)) throw new IOException("另一实例仍在使用便携目录，请关闭后重试。");
    }
    static void Recover(Journal j, string reason) {
        SetTransaction(j.pending);
        var m = ReadManifest();
        if (j.original == null || !j.original.Keys.OrderBy(x=>x).SequenceEqual(m.files.Keys.OrderBy(x=>x)))
            throw new IOException("恢复记录不完整，备份已保留。");
        EnsureIdle();
        foreach (var item in j.original) {
            string dest = Target(item.Key, j.dataDir);
            if (item.Value != null) {
                var backup = Tx("backup/" + item.Key);
                if (Hash(backup) != item.Value) throw new IOException("恢复备份校验失败。");
                if (!File.Exists(dest) || Hash(dest) != item.Value) Copy(backup, dest);
            } else if (File.Exists(dest)) {
                if (Hash(dest) != m.files[item.Key].sha256) throw new IOException("恢复目标已被其他程序修改。");
                File.Delete(dest);
            }
        }
        j.failed = new Record { id = j.pending, version = m.version, reason = reason };
        j.pending = null; j.original = null; j.dataDir = null;
        Save(j);
        CleanTransaction();
    }
    static void ReplaceFiles(Journal j, Manifest m, string id, string dataDir) {
        var backups = new Dictionary<string,string>();
        foreach (var item in m.files) {
            var dest = Target(item.Key, dataDir);
            var src = Tx("files/" + item.Key);
            if (new FileInfo(src).Length != item.Value.size || Hash(src) != item.Value.sha256)
                throw new IOException("更新文件校验失败。");
            string hash = null;
            if (File.Exists(dest)) {
                var backup = Tx("backup/" + item.Key);
                Copy(dest, backup);
                hash = Hash(backup);
            }
            backups.Add(item.Key, hash);
        }
        j.pending = id; j.original = backups; j.dataDir = dataDir;
        Save(j); // Write-ahead intent and durable backups precede the first replacement.
        foreach (var item in m.files) {
            var dest = Target(item.Key, dataDir);
            Directory.CreateDirectory(Path.GetDirectoryName(dest));
            // Keep the staged file locked through verification and replacement.
            using (var src = File.OpenRead(Tx("files/" + item.Key)))
            using (var sha = SHA256.Create()) {
                if (BitConverter.ToString(sha.ComputeHash(src)).Replace("-", "").ToLowerInvariant() != item.Value.sha256)
                    throw new IOException("更新文件在安装前被修改。");
                src.Position = 0;
                WriteAtomic(dest, outFile => src.CopyTo(outFile));
            }
            using (var log = new FileStream(Tx("applied.log"), FileMode.Append, FileAccess.Write, FileShare.Read)) {
                byte[] row = Encoding.UTF8.GetBytes(item.Key + "\n");
                log.Write(row, 0, row.Length);
                log.Flush(true);
            }
        }
    }
    static void Trial(Journal j, Manifest m, string id) {
        using (var candidate = Start(new string[0], id)) {
            try {
                var deadline = Stopwatch.StartNew();
                while (deadline.Elapsed.TotalSeconds < 90 && !candidate.HasExited) {
                    if (File.Exists(Tx("confirmed")) && File.ReadAllText(Tx("confirmed")) == m.version) {
                        var completed = new Journal { installed = new Record { id = id, version = m.version, notes = m.notes } };
                        Save(completed); // The notes and the commit are a single atomic record.
                        return;
                    }
                    Thread.Sleep(125);
                }
                throw new IOException("新版启动或主窗口自检失败。");
            } catch {
                if (!candidate.HasExited) { candidate.Kill(); candidate.WaitForExit(); }
                throw;
            }
        }
    }
    static int Install(string[] args) {
        SetRoot(args[1]);
        string id = args[2], version = args[3], dataDir = args[4];
        SetTransaction(id);
        GuardData(State, dataDir);
        using (Gate()) {
            var j = ReadJournal();
            if (j.pending != null) throw new IOException("上次安装待恢复，请从原入口重新启动。");
            var m = ReadManifest();
            if (m.version != version) throw new IOException("目标版本不符。");
            var processes = new List<Process>();
            try {
                int parent = Int32.Parse(args[5]);
                if (OtherApp(parent)) throw new IOException("另一实例正在使用便携目录。");
                foreach (int pid in args.Skip(5).Select(Int32.Parse).Distinct()) {
                    try {
                        var p = Process.GetProcessById(pid);
                        var handle = p.Handle; // Pin identity before PID reuse.
                        processes.Add(p);
                    } catch (ArgumentException) {}
                }
                WriteText(Tx("ready"), id);
                foreach (var p in processes)
                    if (!p.WaitForExit(120000)) throw new IOException("原程序或浏览器尚未退出。");
                EnsureIdle();
                ReplaceFiles(j, m, id, dataDir);
                Trial(j, m, id);
                CleanTransaction();
                return 0;
            } catch (Exception e) {
                // Read durable state, including failures during an atomic journal update.
                j = ReadJournal();
                if (j.pending != null) Recover(j, e.Message);
                else {
                    j.failed = new Record { id = id, version = version, reason = e.Message };
                    Save(j);
                }
                if (!OtherApp(-1) && File.Exists(Tx("ready"))) Start(new string[0], null);
                else if (!OtherApp(-1) && !Directory.Exists(Transaction)) Start(new string[0], null);
                return 2;
            } finally { foreach (var p in processes) p.Dispose(); }
        }
    }
    [STAThread]
    public static int Main(string[] args) {
        bool verify = args.Length == 3 && args[0] == "--verify";
        bool install = args.Length >= 6 && args[0] == "--install";
        try {
            if (verify) { Verify(args[1], args[2]); return 0; }
            if (install) return Install(args);
            SetRoot(AppDomain.CurrentDomain.BaseDirectory);
            Process child;
            using (LaunchGate()) {
                var state = ReadJournal();
                if (state.pending != null) Recover(state, "安装中断，已恢复原版本。");
                child = Start(args, null);
            }
            using (child) {
                if (args.Length == 0) return 0;
                child.WaitForExit();
                return child.ExitCode;
            }
        } catch (Exception ex) {
            if (install && Transaction != null) {
                try { WriteText(Tx("error"), ex.Message); } catch (IOException) {}
            } else if (!verify) MessageBox.Show(ex.Message, "漫创工坊", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            return 1;
        }
    }
}
