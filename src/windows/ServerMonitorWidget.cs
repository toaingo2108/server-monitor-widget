// Server Monitor Widget for Windows (WPF, .NET Framework 4.x - built into Windows 10/11).
// Watches several Linux servers over SSH (no agent on the server): CPU, RAM, disks, uptime,
// network, systemd services and Docker containers. One `ssh ... sh -s` call per server per check,
// the collection script goes on stdin. Problems raise a tray balloon notification.
using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Documents;
using System.Windows.Input;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Threading;
using Microsoft.Win32;
using IOPath = System.IO.Path;
using WPath = System.Windows.Shapes.Path;
using WEllipse = System.Windows.Shapes.Ellipse;
using Dict = System.Collections.Generic.Dictionary<string, object>;

[assembly: AssemblyTitle("Server Monitor Widget")]
[assembly: AssemblyProduct("Server Monitor Widget")]
[assembly: AssemblyDescription("Desktop widget showing the status of Linux servers over SSH")]
// AssemblyVersion / AssemblyFileVersion and AppInfo come from out\Version.g.cs (build.ps1, version.json)

namespace ServerMonitorWidget
{
    static class Paths
    {
        // SERVER_MONITOR_WIDGET_HOME points the whole widget at a fake home folder (testing only).
        public static readonly string TestHome = Environment.GetEnvironmentVariable("SERVER_MONITOR_WIDGET_HOME");
        public static bool TestMode { get { return !string.IsNullOrEmpty(TestHome); } }
        public static readonly string Home = TestMode ? TestHome : Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        public static readonly string DataDir = TestMode ? IOPath.Combine(TestHome, "widget-data")
            : IOPath.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "ServerMonitorWidget");
        // SERVER_MONITOR_FAKE_OUTPUT: folder with <server-id>.txt used instead of running ssh (testing only).
        public static readonly string FakeOutput = Environment.GetEnvironmentVariable("SERVER_MONITOR_FAKE_OUTPUT");
    }

    class Disk { public string Mount; public double TotalKB, UsedKB; public double Pct { get { return TotalKB > 0 ? UsedKB * 100 / TotalKB : 0; } } }
    class Svc { public string Name, State; public bool Ok { get { return State == "active"; } } }
    class Ctr { public string Name, State, Status; public bool Running { get { return State == "running"; } } }

    class Stat
    {
        public string Host, Os, Load = "";
        public int Cpus;
        public double Uptime, MemTotal, MemUsed, SwapTotal, SwapUsed;   // seconds, kB
        public double Cpu = -1, Rx = -1, Tx = -1;                       // %, bytes/s
        public List<Disk> Disks = new List<Disk>();
        public List<Svc> Services = new List<Svc>();
        public string Docker;                                           // null (not asked), "none", "noperm", "ok"
        public List<Ctr> Containers = new List<Ctr>();
        public double RamPct { get { return MemTotal > 0 ? MemUsed * 100 / MemTotal : 0; } }
        public double WorstDisk { get { return Disks.Count == 0 ? 0 : Disks.Max(d => d.Pct); } }
        public double Value { get { return Math.Max(Math.Max(Cpu, 0), Math.Max(RamPct, WorstDisk)); } }
    }

    class Server
    {
        public string Id, Name, Host, User, Key, Services;
        public int Port = 22;
        public bool Docker = true;

        // runtime state (UI thread only)
        public Stat Stat;
        public string ErrKind, ErrText;
        public DateTime LastOk = DateTime.MinValue, FastUntil = DateTime.MinValue, ActionUntil = DateTime.MinValue;
        public List<double[]> Hist = new List<double[]>();             // [unix t, cpu %, ram %, rx B/s, tx B/s], last 60 min
        public string HistFor = "";                                     // host the history belongs to
        public bool Checking, Tried;
        public int Gen, Fails, CpuHigh;
        public HashSet<string> WasRunning = new HashSet<string>();
        public HashSet<string> Stopped = new HashSet<string>();
        public Dictionary<string, string> Active = new Dictionary<string, string>();

        public string Display { get { return !string.IsNullOrEmpty(Name) ? Name : !string.IsNullOrEmpty(Host) ? Host : "Server mới"; } }
        public string Target { get { return string.IsNullOrEmpty(User) ? Host : User + "@" + Host; } }
        public bool HasProblem
        {
            get
            {
                if (ErrKind != null) return true;
                if (Stat == null) return false;
                return Stat.Services.Any(x => !x.Ok) || Stopped.Count > 0;
            }
        }
        public void ResetState()
        {
            Gen++; Stat = null; ErrKind = ErrText = null; LastOk = DateTime.MinValue; Tried = false;
            Fails = CpuHigh = 0; WasRunning.Clear(); Stopped.Clear();   // Active kept: editing must not re-send alerts
        }
    }

    // ======================================================================================
    // SSH collection
    // ======================================================================================
    class Job { public string Id, Host, User, Key, Services; public int Port; public bool Docker; public int Gen; }
    class Result { public Stat Stat; public string Kind, Error; public int Gen; }

    static class Collector
    {
        const string Script = @"LC_ALL=C; export LC_ALL
s() { head -n1 /proc/stat; grep ':' /proc/net/dev; }
echo ""@host""; hostname
echo ""@os""; ( . /etc/os-release 2>/dev/null; echo ""${PRETTY_NAME:-Linux}"" )
echo ""@cpus""; nproc 2>/dev/null || grep -c ^processor /proc/cpuinfo
echo ""@uptime""; cut -d' ' -f1 /proc/uptime
echo ""@load""; cut -d' ' -f1-3 /proc/loadavg
echo ""@mem""; grep -E '^(MemTotal|MemAvailable|SwapTotal|SwapFree):' /proc/meminfo
echo ""@s1""; s
sleep 1
echo ""@s2""; s
echo ""@disk""; timeout 5 df -P -k -T 2>/dev/null </dev/null | awk 'NR>1 && $2 !~ /^(tmpfs|devtmpfs|squashfs|overlay|efivarfs|ramfs|nsfs|autofs)$/ && $2 !~ /^fuse/ {m=$7; for(i=8;i<=NF;i++) m=m"" ""$i; print m""|""$3""|""$4}'
echo ""@services""
for x in __SERVICES__; do printf '%s|%s\n' ""$x"" ""$(systemctl is-active ""$x"" 2>/dev/null </dev/null)""; done
echo ""@docker""
if [ ""__DOCKER__"" = 1 ]; then
  if command -v docker >/dev/null 2>&1; then
    f='{{.Names}}|{{.State}}|{{.Status}}'
    docker ps -a --format ""$f"" 2>/dev/null </dev/null || sudo -n docker ps -a --format ""$f"" 2>/dev/null </dev/null || echo '!noperm'
  else echo '!none'; fi
fi
echo ""@end""
";
        static readonly CultureInfo Inv = CultureInfo.InvariantCulture;
        static readonly Regex RxHost = new Regex(@"^[A-Za-z0-9._:%\[\]-]+$");
        static readonly Regex RxUser = new Regex(@"^[A-Za-z0-9._][A-Za-z0-9._@-]*$");
        public const string NoSsh = "Máy chưa có OpenSSH Client (Cài đặt Windows → Ứng dụng → Tính năng tùy chọn → OpenSSH Client)";

        public static string ServiceList(string services)
        {
            if (string.IsNullOrEmpty(services)) return "";
            var names = services.Split(new[] { ' ', ',', ';', '\t' }, StringSplitOptions.RemoveEmptyEntries)
                .Select(x => Regex.Replace(x, "[^A-Za-z0-9@._:-]", "")).Where(x => x.Length > 0 && !x.StartsWith("-"));
            return string.Join(" ", names.Distinct().ToArray());
        }

        // null when OK, else an error text for the user
        public static string Validate(string host, string user, string key)
        {
            if (string.IsNullOrWhiteSpace(host)) return "Chưa nhập địa chỉ máy chủ (Host) trong Cài đặt";
            if (host.StartsWith("-") || !RxHost.IsMatch(host)) return "Địa chỉ máy chủ không hợp lệ: " + host;
            if (!string.IsNullOrEmpty(user) && !RxUser.IsMatch(user)) return "Tên user không hợp lệ: " + user;
            if (!string.IsNullOrEmpty(key) && key.IndexOf('"') >= 0) return "Đường dẫn SSH key không hợp lệ";
            return null;
        }

        public static string SshPath()
        {
            string win = Environment.GetFolderPath(Environment.SpecialFolder.Windows);
            foreach (var p in new[] { IOPath.Combine(win, @"System32\OpenSSH\ssh.exe"), IOPath.Combine(win, @"Sysnative\OpenSSH\ssh.exe") })
                if (File.Exists(p)) return p;
            string path = Environment.GetEnvironmentVariable("PATH") ?? "";
            foreach (var dir in path.Split(';'))
            {
                try
                {
                    if (dir.Trim().Length == 0) continue;
                    string p = IOPath.Combine(dir.Trim().Trim('"'), "ssh.exe");
                    if (File.Exists(p)) return p;
                }
                catch { }
            }
            return null;
        }

        public static Result Run(Job j)
        {
            var r = new Result { Gen = j.Gen };
            try
            {
                string bad = Validate(j.Host, j.User, j.Key);
                if (bad != null) { r.Kind = "error"; r.Error = bad; return r; }
                string stdout, stderr; bool timedOut; int exit;
                if (!string.IsNullOrEmpty(Paths.FakeOutput)) RunFake(j, out stdout, out stderr, out exit, out timedOut);
                else
                {
                    string ssh = SshPath();
                    if (ssh == null) { r.Kind = "error"; r.Error = NoSsh; return r; }
                    RunSsh(ssh, j, out stdout, out stderr, out exit, out timedOut);
                }
                if (stdout != null && stdout.Contains("@end"))
                {
                    r.Stat = Parse(stdout, j.Docker);
                    if (r.Stat == null) { r.Kind = "error"; r.Error = "Kết quả không đầy đủ"; }
                    return r;
                }
                Classify(stderr ?? "", timedOut, exit, stdout, r);
            }
            catch (Exception ex) { r.Kind = "error"; r.Error = ex.Message; }
            return r;
        }

        static void RunFake(Job j, out string stdout, out string stderr, out int exit, out bool timedOut)
        {
            Thread.Sleep(300);
            stdout = null; stderr = ""; exit = 255; timedOut = false;
            string f = IOPath.Combine(Paths.FakeOutput, j.Id + ".txt");
            if (!File.Exists(f)) { stderr = "ssh: connect to host " + j.Host + " port " + j.Port + ": Connection timed out"; return; }
            string text = File.ReadAllText(f, Encoding.UTF8);
            if (text.StartsWith("!stderr")) { stderr = text.Substring(7).Trim(); return; }   // simulated ssh failure
            stdout = text; exit = 0;
        }

        static void RunSsh(string ssh, Job j, out string stdout, out string stderr, out int exit, out bool timedOut)
        {
            var args = new StringBuilder("-o BatchMode=yes -o ConnectTimeout=8 -o ServerAliveInterval=5 -o ServerAliveCountMax=2 -o StrictHostKeyChecking=accept-new -o ControlMaster=no -o ControlPath=none -o RemoteCommand=none -o RequestTTY=no -o ClearAllForwardings=yes");
            args.Append(" -p " + j.Port.ToString(Inv));
            if (!string.IsNullOrEmpty(j.Key)) args.Append(" -i \"" + j.Key + "\"");
            args.Append(" " + (string.IsNullOrEmpty(j.User) ? j.Host : j.User + "@" + j.Host) + " sh -s");
            var psi = new System.Diagnostics.ProcessStartInfo(ssh, args.ToString())
            {
                UseShellExecute = false, CreateNoWindow = true, RedirectStandardInput = true,
                RedirectStandardOutput = true, RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
            };
            string script = Script.Replace("\r\n", "\n").Replace("__SERVICES__", ServiceList(j.Services)).Replace("__DOCKER__", j.Docker ? "1" : "0");
            using (var p = System.Diagnostics.Process.Start(psi))
            {
                string o = null, e = null;
                var to = new Thread(delegate () { try { o = p.StandardOutput.ReadToEnd(); } catch { } }) { IsBackground = true };
                var te = new Thread(delegate () { try { e = p.StandardError.ReadToEnd(); } catch { } }) { IsBackground = true };
                to.Start(); te.Start();
                try { p.StandardInput.Write(script); p.StandardInput.Close(); } catch { }
                timedOut = !p.WaitForExit(25000);
                if (timedOut) { try { p.Kill(); } catch { } p.WaitForExit(3000); }
                to.Join(3000); te.Join(3000);
                stdout = o; stderr = e ?? "";
                exit = timedOut ? -1 : p.ExitCode;
            }
        }

        static void Classify(string err, bool timedOut, int exit, string stdout, Result r)
        {
            var lines = err.Replace("\r", "").Split('\n').Select(x => x.Trim()).Where(x => x.Length > 0 && !x.StartsWith("Warning: Permanently added")).ToList();
            Func<string, bool> has = s => err.IndexOf(s, StringComparison.OrdinalIgnoreCase) >= 0;
            if (has("REMOTE HOST IDENTIFICATION HAS CHANGED") || has("Host key verification failed"))
            { r.Kind = "hostkey"; r.Error = "Khoá máy chủ đã thay đổi — kiểm tra rồi xoá dòng cũ trong known_hosts"; return; }
            if (has("Permission denied")) { r.Kind = "auth"; r.Error = "Chưa đăng nhập bằng SSH key"; return; }
            string reason = null;
            if (timedOut) reason = "quá 25 giây không phản hồi";
            else if (has("Could not resolve hostname")) reason = "không tìm thấy tên máy";
            else if (has("Connection refused")) reason = "bị từ chối kết nối (sai cổng hoặc SSH chưa chạy)";
            else if (has("timed out")) reason = "hết thời gian chờ";
            else if (has("No route to host")) reason = "không có đường tới máy";
            else if (has("Network is unreachable")) reason = "mạng không truy cập được";
            if (reason != null) { r.Kind = "offline"; r.Error = "Không kết nối được: " + reason; return; }
            r.Kind = "error";
            if (lines.Count > 0) r.Error = lines[lines.Count - 1];
            else if (!string.IsNullOrEmpty(stdout)) r.Error = "Kết quả không đầy đủ";
            else r.Error = "ssh lỗi (mã " + exit + ")";
        }

        // ---------- parsing ----------
        static double Num(string s) { double d; return double.TryParse(s, NumberStyles.Float, Inv, out d) ? d : 0; }

        public static Stat Parse(string text, bool dockerAsked)
        {
            var sec = new Dictionary<string, List<string>>();
            string cur = null;
            foreach (var raw in text.Replace("\r", "").Split('\n'))
            {
                string line = raw.TrimEnd();
                if (line.Length > 1 && line[0] == '@' && line.IndexOf(' ') < 0 && line.IndexOf('|') < 0) { cur = line.Substring(1); sec[cur] = new List<string>(); continue; }
                if (cur != null && line.Length > 0) sec[cur].Add(line);
            }
            if (!sec.ContainsKey("end")) return null;
            Func<string, List<string>> S = k => sec.ContainsKey(k) ? sec[k] : new List<string>();
            Func<string, string> First = k => S(k).Count > 0 ? S(k)[0].Trim() : "";

            var st = new Stat { Host = First("host"), Os = First("os") };
            int cpus; int.TryParse(First("cpus"), out cpus); st.Cpus = cpus;
            st.Uptime = Num(First("uptime"));
            st.Load = First("load");
            var mem = new Dictionary<string, double>();
            foreach (var l in S("mem"))
            {
                int c = l.IndexOf(':'); if (c < 0) continue;
                var parts = l.Substring(c + 1).Trim().Split(' ');
                mem[l.Substring(0, c)] = Num(parts[0]);
            }
            Func<string, double> M = k => mem.ContainsKey(k) ? mem[k] : 0;
            st.MemTotal = M("MemTotal"); st.MemUsed = Math.Max(0, M("MemTotal") - M("MemAvailable"));
            st.SwapTotal = M("SwapTotal"); st.SwapUsed = Math.Max(0, M("SwapTotal") - M("SwapFree"));

            double[] c1 = CpuLine(S("s1")), c2 = CpuLine(S("s2"));
            if (c1 != null && c2 != null)
            {
                double tot = c2.Sum() - c1.Sum(), idle = (c2[3] + c2[4]) - (c1[3] + c1[4]);
                if (tot > 0) st.Cpu = Math.Max(0, Math.Min(100, 100 * (1 - idle / tot)));
            }
            double rx1, tx1, rx2, tx2;
            if (Net(S("s1"), out rx1, out tx1) && Net(S("s2"), out rx2, out tx2))
            { st.Rx = Math.Max(0, rx2 - rx1); st.Tx = Math.Max(0, tx2 - tx1); }

            var seen = new HashSet<string>();
            foreach (var l in S("disk"))
            {
                var f = l.Split('|'); if (f.Length < 3) continue;
                double tot = Num(f[1]), used = Num(f[2]);
                if (tot < 1024 * 1024 || !seen.Add(f[0])) continue;
                st.Disks.Add(new Disk { Mount = f[0], TotalKB = tot, UsedKB = used });
            }
            st.Disks = st.Disks.OrderBy(d => d.Mount == "/" ? 0 : 1).ThenByDescending(d => d.Pct).Take(4).ToList();

            foreach (var l in S("services"))
            {
                int b = l.IndexOf('|'); if (b <= 0) continue;
                st.Services.Add(new Svc { Name = l.Substring(0, b), State = l.Substring(b + 1).Trim() });
            }

            if (dockerAsked)
            {
                var d = S("docker");
                if (d.Any(x => x.Trim() == "!none")) st.Docker = "none";
                else if (d.Any(x => x.Trim() == "!noperm")) st.Docker = "noperm";
                else
                {
                    st.Docker = "ok";
                    foreach (var l in d)
                    {
                        var f = l.Split('|'); if (f.Length < 2) continue;
                        st.Containers.Add(new Ctr { Name = f[0], State = f[1].Trim().ToLowerInvariant(), Status = f.Length > 2 ? f[2] : "" });
                    }
                }
            }
            return st;
        }

        static double[] CpuLine(List<string> l)
        {
            var line = l.FirstOrDefault(x => x.StartsWith("cpu"));
            if (line == null) return null;
            var f = line.Split(new[] { ' ', '\t' }, StringSplitOptions.RemoveEmptyEntries);
            if (f.Length < 6) return null;
            var v = new double[8];
            for (int i = 0; i < 8 && i + 1 < f.Length; i++) v[i] = Num(f[i + 1]);
            return v;
        }

        static bool Net(List<string> l, out double rx, out double tx)
        {
            rx = tx = 0; bool any = false;
            foreach (var line in l)
            {
                if (line.StartsWith("cpu")) continue;
                int c = line.IndexOf(':'); if (c < 0) continue;
                string name = line.Substring(0, c).Trim();
                if (name == "lo") continue;
                var f = line.Substring(c + 1).Split(new[] { ' ', '\t' }, StringSplitOptions.RemoveEmptyEntries);
                if (f.Length < 9) continue;
                rx += Num(f[0]); tx += Num(f[8]); any = true;
            }
            return any;
        }
    }

    // dark colours for the tray menu, matching the widget
    class DarkMenuColors : System.Windows.Forms.ProfessionalColorTable
    {
        static readonly System.Drawing.Color Bg = System.Drawing.Color.FromArgb(38, 38, 36);
        static readonly System.Drawing.Color Hover = System.Drawing.Color.FromArgb(62, 62, 60);
        static readonly System.Drawing.Color Line = System.Drawing.Color.FromArgb(70, 70, 68);
        public override System.Drawing.Color ToolStripDropDownBackground { get { return Bg; } }
        public override System.Drawing.Color MenuBorder { get { return Line; } }
        public override System.Drawing.Color MenuItemBorder { get { return Hover; } }
        public override System.Drawing.Color MenuItemSelected { get { return Hover; } }
        public override System.Drawing.Color MenuItemSelectedGradientBegin { get { return Hover; } }
        public override System.Drawing.Color MenuItemSelectedGradientEnd { get { return Hover; } }
        public override System.Drawing.Color MenuItemPressedGradientBegin { get { return Hover; } }
        public override System.Drawing.Color MenuItemPressedGradientEnd { get { return Hover; } }
        public override System.Drawing.Color ImageMarginGradientBegin { get { return Bg; } }
        public override System.Drawing.Color ImageMarginGradientMiddle { get { return Bg; } }
        public override System.Drawing.Color ImageMarginGradientEnd { get { return Bg; } }
        public override System.Drawing.Color SeparatorDark { get { return Line; } }
        public override System.Drawing.Color SeparatorLight { get { return Bg; } }
    }

    static class Program
    {
        [STAThread]
        static void Main()
        {
            WidgetUpdate.Updater.Startup();   // after a self-update: wait for the old process, remove the .old exe
            bool created;
            string mutexName = @"Local\ServerMonitorWidget" + (Paths.TestMode ? "-test" : "");
            string showName = mutexName + "-show";
            using (var m = new Mutex(true, mutexName, out created))
            {
                if (!created)
                {
                    // already running (maybe hidden in the tray): ask it to show its window
                    try { using (var ev = EventWaitHandle.OpenExisting(showName)) ev.Set(); } catch { }
                    return;
                }
                var app = new Application();
                app.ShutdownMode = ShutdownMode.OnMainWindowClose;
                var w = new Widget();
                var show = new EventWaitHandle(false, EventResetMode.AutoReset, showName);
                var th = new Thread(delegate ()
                {
                    while (show.WaitOne()) w.Win.Dispatcher.BeginInvoke(new Action(w.ShowWidget));
                }) { IsBackground = true };
                th.Start();
                app.Run(w.Win);
            }
        }
    }

    // ======================================================================================
    // Widget window
    // ======================================================================================
    class Widget
    {
        const double ExpandedWidth = 340;
        const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
        const string RunName = "ServerMonitorWidget";
        const string AppName = "Server Monitor Widget";
        const string Red = "#FFE5484D", Yellow = "#FFF2B84B", Blue = "#FF4A8FE7", Green = "#FF3FB950", Grey = "#FF8B8B88";

        static readonly CultureInfo Inv = CultureInfo.InvariantCulture;
        static readonly string SettingsFile = IOPath.Combine(Paths.DataDir, "settings.json");
        static readonly string ExePath = Assembly.GetExecutingAssembly().Location;
        static readonly int[] Intervals = { 15, 30, 60 };
        static readonly double[] Scales = { 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75 };

        const string Xaml = @"
<Window xmlns='http://schemas.microsoft.com/winfx/2006/xaml/presentation'
        xmlns:x='http://schemas.microsoft.com/winfx/2006/xaml'
        Title='Server Monitor' Width='340' SizeToContent='Height'
        WindowStyle='None' AllowsTransparency='True' Background='Transparent'
        ShowInTaskbar='False' ResizeMode='NoResize' Topmost='True'>
  <Border x:Name='Card' CornerRadius='12' Background='#F0262624' BorderBrush='#30FFFFFF' BorderThickness='1' Padding='16,12,16,12'>
    <StackPanel>
      <DockPanel x:Name='HeaderRow' Margin='0,0,0,10'>
        <Border DockPanel.Dock='Right' x:Name='CloseBtn' Width='20' Height='20' CornerRadius='4' Margin='6,0,-6,0'
                Background='Transparent' Cursor='Hand' ToolTip='Ẩn widget (vẫn chạy ở khay hệ thống, góc phải thanh tác vụ)'>
          <TextBlock Text='&#x2715;' Foreground='#B3FFFFFF' FontSize='11' HorizontalAlignment='Center' VerticalAlignment='Center'/>
        </Border>
        <Border DockPanel.Dock='Right' x:Name='MinBtn' Width='20' Height='20' CornerRadius='4' Margin='4,0,0,0'
                Background='Transparent' Cursor='Hand' ToolTip='Thu nhỏ / mở rộng'>
          <TextBlock x:Name='MinIcon' Text='&#x2014;' Foreground='#B3FFFFFF' FontSize='11' HorizontalAlignment='Center' VerticalAlignment='Center'/>
        </Border>
        <Border DockPanel.Dock='Right' x:Name='ReloadBtn' Width='20' Height='20' CornerRadius='4' Margin='4,0,0,0'
                Background='Transparent' Cursor='Hand' ToolTip='Kiểm tra lại ngay'>
          <TextBlock x:Name='ReloadIcon' Text='&#x27F3;' Foreground='#B3FFFFFF' FontSize='13' HorizontalAlignment='Center' VerticalAlignment='Center'/>
        </Border>
        <Border DockPanel.Dock='Right' x:Name='SettingsBtn' Width='20' Height='20' CornerRadius='4' Margin='6,0,0,0'
                Background='Transparent' Cursor='Hand' ToolTip='Cài đặt: server đang theo dõi'>
          <TextBlock Text='&#x2699;' FontFamily='Segoe UI Symbol' Foreground='#B3FFFFFF' FontSize='13' HorizontalAlignment='Center' VerticalAlignment='Center'/>
        </Border>
        <StackPanel DockPanel.Dock='Right' x:Name='Rings' Orientation='Horizontal' Margin='10,0,4,0' Visibility='Collapsed'/>
        <TextBlock x:Name='Header' Text='Server status' Foreground='#A6FFFFFF' FontSize='12.5' VerticalAlignment='Center'/>
      </DockPanel>
      <StackPanel x:Name='Body'/>
    </StackPanel>
  </Border>
</Window>";

        public Window Win;
        Border card, closeBtn, minBtn, reloadBtn, settingsBtn;
        DockPanel headerRow;
        TextBlock minIcon, header;
        StackPanel rings, body;

        readonly JavaScriptSerializer js = new JavaScriptSerializer();
        readonly List<Server> servers = new List<Server>();
        double setLeft = -1, setTop = -1, setScale = 1.0;
        bool setTopmost = true, setCollapsed = false, setNotify = true;
        int setInterval = 30, setCpu = 90, setRam = 90, setDisk = 90;
        int setColumns = 0;   // 0 = automatic (by number of servers), else 1..4
        MenuItem miSize, miLayout;
        ComboBox settingsColsCombo;
        static readonly string[] LayoutNames = { "Tự động", "1 cột", "2 cột", "3 cột", "4 cột" };
        DispatcherTimer checkTimer, applyTimer, noteTimer;
        readonly HashSet<Server> pendingRecheck = new HashSet<Server>();
        readonly Queue<string[]> notes = new Queue<string[]>();

        Window settingsWin;
        StackPanel settingsList;
        ScrollViewer settingsScroll;
        readonly Dictionary<Server, TextBlock> settingsStatus = new Dictionary<Server, TextBlock>();

        public Widget()
        {
            LoadSettings();

            Win = (Window)XamlReader.Parse(Xaml);
            card = (Border)Win.FindName("Card");
            headerRow = (DockPanel)Win.FindName("HeaderRow");
            closeBtn = (Border)Win.FindName("CloseBtn");
            minBtn = (Border)Win.FindName("MinBtn");
            reloadBtn = (Border)Win.FindName("ReloadBtn");
            settingsBtn = (Border)Win.FindName("SettingsBtn");
            minIcon = (TextBlock)Win.FindName("MinIcon");
            header = (TextBlock)Win.FindName("Header");
            rings = (StackPanel)Win.FindName("Rings");
            body = (StackPanel)Win.FindName("Body");

            Win.Topmost = setTopmost;
            card.LayoutTransform = new ScaleTransform(setScale, setScale);
            PlaceWindow();

            Win.MouseLeftButtonDown += delegate
            {
                try { Win.DragMove(); } catch { }
                KeepOnScreen();
                setLeft = Win.Left; setTop = Win.Top; SaveSettings();
            };
            Win.SizeChanged += delegate { KeepOnScreen(); };
            Win.Loaded += delegate { KeepOnScreen(); };
            HookButton(closeBtn, "#40E5484D", delegate { Win.Hide(); });   // stays in the tray; tray menu "Thoát" quits
            HookButton(minBtn, "#30FFFFFF", delegate { setCollapsed = !setCollapsed; SaveSettings(); UpdateUI(); });
            HookButton(reloadBtn, "#30FFFFFF", CheckAll);
            HookButton(settingsBtn, "#30FFFFFF", OpenSettings);
            updater = new WidgetUpdate.Updater(AppName, "ServerMonitorWidget.exe", Paths.DataDir, Paths.TestMode, "SERVER_MONITOR_WIDGET_UPDATE_FEED");
            updater.AttachUi(body, headerRow, () => body.Visibility != Visibility.Visible);
            updater.QuitApp = Quit;
            updater.Balloon = (title, text) => { if (tray == null) return; updateBalloon = true; tray.ShowBalloonTip(8000, title, text, System.Windows.Forms.ToolTipIcon.Info); };
            BuildMenu();
            BuildTray();
            Win.Closed += delegate { DisposeTray(); };
            updater.Start(Win.Dispatcher);
            if (WidgetUpdate.Updater.JustUpdated) updater.Balloon(AppName, "Đã cập nhật lên " + WidgetUpdate.Updater.Current);
            checkTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(setInterval) };
            checkTimer.Tick += delegate { CheckAll(); };
            // after "Thiết lập SSH key": re-check that server every 3 s for 1 minute
            var fastTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(3) };
            fastTimer.Tick += delegate
            {
                var now = DateTime.Now;
                foreach (var s in servers.ToList())
                    if (!s.Checking && ((s.FastUntil > now && s.ErrKind != null) || s.ActionUntil > now)) Check(s);
            };
            fastTimer.Start();
            // settings edits: re-check the changed servers once typing pauses
            applyTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(1.5) };
            applyTimer.Tick += delegate
            {
                applyTimer.Stop();
                foreach (var s in pendingRecheck.ToList()) if (servers.Contains(s)) Check(s);
                pendingRecheck.Clear();
            };
            noteTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(6) };
            noteTimer.Tick += delegate { ShowNextNote(); };
            var uiTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(10) };
            uiTimer.Tick += delegate { UpdateUI(); UpdateManageStatus(); };
            Win.Loaded += delegate { UpdateUI(); CheckAll(); checkTimer.Start(); uiTimer.Start(); };
        }

        // ---------- helpers ----------
        static Brush B(string hex)
        {
            var b = (SolidColorBrush)new BrushConverter().ConvertFrom(hex);
            b.Freeze();
            return b;
        }

        static object Get(Dict d, string k) { object v; return d != null && d.TryGetValue(k, out v) ? v : null; }
        static double ToDouble(object v)
        {
            if (v == null) return 0;
            try { return Convert.ToDouble(v, Inv); } catch { return 0; }
        }

        static string BarColor(double p, double thr) { return p >= thr ? Red : p >= Math.Min(75, thr) ? Yellow : Blue; }

        static TextBlock T(string text, string color, double size, bool bold = false)
        {
            return new TextBlock { Text = text ?? "", Foreground = B(color), FontSize = size, FontWeight = bold ? FontWeights.SemiBold : FontWeights.Normal, TextTrimming = TextTrimming.CharacterEllipsis };
        }

        static UIElement Dot(string color)
        {
            return new WEllipse { Width = 8, Height = 8, Fill = B(color), VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(0, 1, 7, 0) };
        }

        void HookButton(Border b, string hover, Action action, string normal = "Transparent")
        {
            b.MouseEnter += delegate { b.Background = B(hover); };
            b.MouseLeave += delegate { b.Background = B(normal); };
            b.MouseLeftButtonDown += (s, e) => { e.Handled = true; action(); };
        }

        Border Btn(string text, string bg, string hover, Action act, double size = 12)
        {
            var b = new Border { Background = B(bg), CornerRadius = new CornerRadius(6), Padding = new Thickness(12, 6, 12, 6), Cursor = Cursors.Hand, HorizontalAlignment = HorizontalAlignment.Left };
            b.Child = new TextBlock { Text = text, Foreground = Brushes.White, FontSize = size, FontWeight = FontWeights.SemiBold };
            HookButton(b, hover, act, bg);
            return b;
        }

        Border SmallBtn(string text, Action act)
        {
            var b = new Border { Background = B("#26FFFFFF"), CornerRadius = new CornerRadius(5), Padding = new Thickness(9, 3, 9, 4), Cursor = Cursors.Hand, Margin = new Thickness(0, 0, 6, 0), VerticalAlignment = VerticalAlignment.Center };
            b.Child = new TextBlock { Text = text, Foreground = Brushes.White, FontSize = 11 };
            HookButton(b, "#45FFFFFF", act, "#26FFFFFF");
            return b;
        }

        static string Rate(double bps)
        {
            if (bps < 0) return "–";
            if (bps >= 1024.0 * 1024 * 1024) return (bps / 1024 / 1024 / 1024).ToString("0.0", Inv) + " GB/s";
            if (bps >= 1024.0 * 1024) return (bps / 1024 / 1024).ToString("0.0", Inv) + " MB/s";
            if (bps >= 1024) return (bps / 1024).ToString("0", Inv) + " KB/s";
            return bps.ToString("0", Inv) + " B/s";
        }

        static string Gb(double kb) { double g = kb / 1024 / 1024; return g >= 100 ? g.ToString("0", Inv) : g.ToString("0.0", Inv); }

        static string SizePair(double usedKb, double totalKb)
        {
            double t = totalKb / 1024 / 1024;
            if (t >= 1024) return (usedKb / 1024 / 1024 / 1024).ToString("0.0", Inv) + "/" + (t / 1024).ToString("0.0", Inv) + " TB";
            return Gb(usedKb) + "/" + Gb(totalKb) + " GB";
        }

        static string UptimeText(double sec)
        {
            long m = (long)(sec / 60), h = m / 60, d = h / 24;
            if (d > 0) return d + " ngày " + (h % 24) + " giờ";
            if (h > 0) return h + " giờ " + (m % 60) + " phút";
            return m + " phút";
        }

        static string Ago(DateTime t)
        {
            var s = (DateTime.Now - t).TotalSeconds;
            if (s < 60) return Math.Max(0, (int)s) + " giây trước";
            if (s < 3600) return (int)(s / 60) + " phút trước";
            if (s < 86400) return (int)(s / 3600) + " giờ trước";
            return (int)(s / 86400) + " ngày trước";
        }

        static string ShortName(Server s)
        {
            string n = s.Display;
            return n.Length > 10 ? n.Substring(0, 9) + "…" : n;
        }

        // ---------- settings ----------
        void LoadSettings()
        {
            Dict d = null;
            try { if (File.Exists(SettingsFile)) d = js.Deserialize<Dict>(File.ReadAllText(SettingsFile)); } catch { }
            if (d == null) return;
            if (Get(d, "Left") != null) setLeft = ToDouble(Get(d, "Left"));
            if (Get(d, "Top") != null) setTop = ToDouble(Get(d, "Top"));
            if (Get(d, "Topmost") is bool) setTopmost = (bool)Get(d, "Topmost");
            if (Get(d, "Collapsed") is bool) setCollapsed = (bool)Get(d, "Collapsed");
            if (Get(d, "Notify") is bool) setNotify = (bool)Get(d, "Notify");
            if (Get(d, "Scale") != null) setScale = Math.Max(0.5, Math.Min(2.5, ToDouble(Get(d, "Scale"))));
            if (Get(d, "Columns") != null) setColumns = Math.Max(0, Math.Min(4, (int)ToDouble(Get(d, "Columns"))));
            if (Get(d, "Interval") != null) setInterval = Math.Max(10, Math.Min(3600, (int)ToDouble(Get(d, "Interval"))));
            Func<string, int, int> thr = (k, def) => Get(d, k) != null ? Math.Max(50, Math.Min(99, (int)ToDouble(Get(d, k)))) : def;
            setCpu = thr("Cpu", 90); setRam = thr("Ram", 90); setDisk = thr("Disk", 90);
            var list = Get(d, "Servers") as ArrayList;
            if (list == null) return;
            foreach (object it in list)
            {
                var a = it as Dict;
                if (a == null) continue;
                var s = new Server
                {
                    Id = (Get(a, "Id") as string) ?? NewId(), Name = Get(a, "Name") as string, Host = Get(a, "Host") as string,
                    User = Get(a, "User") as string, Key = Get(a, "Key") as string, Services = Get(a, "Services") as string,
                    Port = Get(a, "Port") != null ? (int)ToDouble(Get(a, "Port")) : 22,
                    Docker = !(Get(a, "Docker") is bool) || (bool)Get(a, "Docker")
                };
                if (s.Port <= 0 || s.Port > 65535) s.Port = 22;
                servers.Add(s);
                LoadHistory(s);
            }
        }

        static string NewId() { return "srv-" + Guid.NewGuid().ToString("N").Substring(0, 8); }

        void SaveSettings()
        {
            try
            {
                Directory.CreateDirectory(Paths.DataDir);
                var list = servers.Select(s => (object)new Dict {
                    { "Id", s.Id }, { "Name", s.Name }, { "Host", s.Host }, { "Port", s.Port }, { "User", s.User },
                    { "Key", s.Key }, { "Services", s.Services }, { "Docker", s.Docker } }).ToList();
                var d = new Dict {
                    { "Left", setLeft }, { "Top", setTop }, { "Topmost", setTopmost }, { "Collapsed", setCollapsed }, { "Scale", setScale },
                    { "Interval", setInterval }, { "Cpu", setCpu }, { "Ram", setRam }, { "Disk", setDisk }, { "Notify", setNotify },
                    { "Columns", setColumns }, { "Servers", list } };
                File.WriteAllText(SettingsFile, js.Serialize(d), new UTF8Encoding(false));
            }
            catch { }
        }

        // keep the whole widget inside the work area of the monitor it is on (left/right/bottom too)
        void KeepOnScreen()
        {
            if (Win.ActualWidth <= 0) return;
            double sx = 1, sy = 1;
            var src = PresentationSource.FromVisual(Win);
            if (src != null && src.CompositionTarget != null) { sx = src.CompositionTarget.TransformToDevice.M11; sy = src.CompositionTarget.TransformToDevice.M22; }
            var center = new System.Drawing.Point((int)((Win.Left + Win.ActualWidth / 2) * sx), (int)((Win.Top + Win.ActualHeight / 2) * sy));
            var wa = System.Windows.Forms.Screen.FromPoint(center).WorkingArea;
            double l = wa.Left / sx, t = wa.Top / sy, r = wa.Right / sx, b = wa.Bottom / sy;
            double nl = Math.Max(l, Math.Min(Win.Left, r - Win.ActualWidth));
            double nt = Math.Max(t, Math.Min(Win.Top, b - Win.ActualHeight));
            if (Math.Abs(nl - Win.Left) > 0.5) Win.Left = nl;
            if (Math.Abs(nt - Win.Top) > 0.5) Win.Top = nt;
        }

        void PlaceWindow()
        {
            Win.WindowStartupLocation = WindowStartupLocation.Manual;
            var vs = new Rect(SystemParameters.VirtualScreenLeft, SystemParameters.VirtualScreenTop,
                              SystemParameters.VirtualScreenWidth, SystemParameters.VirtualScreenHeight);
            if (setLeft != -1 && vs.Contains(new Point(setLeft + 40, setTop + 10)))
            {
                Win.Left = setLeft; Win.Top = setTop;
            }
            else
            {
                var wa = SystemParameters.WorkArea;
                Win.Left = wa.Right - ExpandedWidth * setScale - 20; Win.Top = wa.Top + 20;
            }
        }

        // ---------- context menu ----------
        static bool IsAutostart()
        {
            try { using (var k = Registry.CurrentUser.OpenSubKey(RunKey)) return k != null && k.GetValue(RunName) != null; }
            catch { return false; }
        }

        static void SetAutostart(bool on)
        {
            using (var k = Registry.CurrentUser.CreateSubKey(RunKey))
            {
                if (on) k.SetValue(RunName, "\"" + ExePath + "\"");
                else k.DeleteValue(RunName, false);
            }
        }

        static void CreateDesktopShortcut()
        {
            try
            {
                Type t = Type.GetTypeFromProgID("WScript.Shell");
                dynamic sh = Activator.CreateInstance(t);
                string p = IOPath.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), AppName + ".lnk");
                dynamic lnk = sh.CreateShortcut(p);
                lnk.TargetPath = ExePath;
                lnk.WorkingDirectory = IOPath.GetDirectoryName(ExePath);
                lnk.IconLocation = ExePath + ",0";
                lnk.Description = AppName;
                lnk.Save();
                MessageBox.Show("Đã tạo shortcut \"" + AppName + "\" trên Desktop.", AppName);
            }
            catch (Exception ex) { MessageBox.Show("Không tạo được shortcut: " + ex.Message, AppName); }
        }

        static string ScaleText(double s) { return Math.Round(s * 100).ToString(Inv) + "%" + (Math.Abs(s - 1) < 0.001 ? " (mặc định)" : ""); }

        void BuildMenu()
        {
            var menu = new ContextMenu();
            var miCheck = new MenuItem { Header = "Kiểm tra lại ngay" };
            miCheck.Click += delegate { CheckAll(); };
            var miSettings = new MenuItem { Header = "Cài đặt server…" };
            miSettings.Click += delegate { OpenSettings(); };
            var miAdd = new MenuItem { Header = "Thêm server" };
            miAdd.Click += delegate { AddServer(); };
            var miTop = new MenuItem { Header = "Luôn nổi trên cùng", IsCheckable = true, IsChecked = setTopmost };
            miTop.Click += delegate { Win.Topmost = miTop.IsChecked; setTopmost = miTop.IsChecked; SaveSettings(); };
            var miAuto = new MenuItem { Header = "Tự chạy khi khởi động Windows", IsCheckable = true, IsChecked = IsAutostart() };
            miAuto.Click += delegate
            {
                try { SetAutostart(miAuto.IsChecked); }
                catch (Exception ex) { MessageBox.Show("Không đổi được: " + ex.Message, AppName); }
                miAuto.IsChecked = IsAutostart();
            };
            var miShortcut = new MenuItem { Header = "Tạo shortcut trên Desktop" };
            miShortcut.Click += delegate { CreateDesktopShortcut(); };
            var miExit = new MenuItem { Header = "Thoát" };
            miExit.Click += delegate { Quit(); };
            menu.Items.Add(miCheck);
            menu.Items.Add(miSettings);
            menu.Items.Add(miAdd);
            miSize = new MenuItem { Header = "Kích thước hiển thị" };
            foreach (double s in Scales)
            {
                double sc = s;
                var mi = new MenuItem { Header = ScaleText(sc), IsCheckable = true, IsChecked = Math.Abs(sc - setScale) < 0.001 };
                mi.Click += delegate { SetScale(sc); };
                miSize.Items.Add(mi);
            }
            menu.Items.Add(miSize);
            miLayout = new MenuItem { Header = "Bố cục" };
            for (int i = 0; i < LayoutNames.Length; i++)
            {
                int v = i;
                var mi = new MenuItem { Header = LayoutNames[i], IsCheckable = true, IsChecked = v == setColumns };
                mi.Click += delegate { SetColumns(v); };
                miLayout.Items.Add(mi);
            }
            menu.Items.Add(miLayout);
            menu.Items.Add(miTop);
            menu.Items.Add(miAuto);
            menu.Items.Add(miShortcut);
            menu.Items.Add(new Separator());
            menu.Items.Add(miExit);
            updater.AddToWpfMenu(menu);
            Win.ContextMenu = menu;
        }

        void SetColumns(int v)
        {
            v = Math.Max(0, Math.Min(4, v));
            if (miLayout != null)
                for (int i = 0; i < miLayout.Items.Count; i++) ((MenuItem)miLayout.Items[i]).IsChecked = i == v;
            if (settingsColsCombo != null && settingsColsCombo.SelectedIndex != v) settingsColsCombo.SelectedIndex = v;
            if (v == setColumns) return;
            setColumns = v;
            SaveSettings();
            UpdateUI();
        }

        // work area (in WPF units) of the monitor the widget is on
        Rect MonitorWorkArea()
        {
            try
            {
                double sx = 1, sy = 1;
                var src = PresentationSource.FromVisual(Win);
                if (src != null && src.CompositionTarget != null) { sx = src.CompositionTarget.TransformToDevice.M11; sy = src.CompositionTarget.TransformToDevice.M22; }
                double w = Win.ActualWidth > 0 ? Win.ActualWidth : ExpandedWidth * setScale;
                double h = Win.ActualHeight > 0 ? Win.ActualHeight : 100;
                var center = new System.Drawing.Point((int)((Win.Left + w / 2) * sx), (int)((Win.Top + h / 2) * sy));
                var wa = System.Windows.Forms.Screen.FromPoint(center).WorkingArea;
                return new Rect(wa.Left / sx, wa.Top / sy, wa.Width / sx, wa.Height / sy);
            }
            catch { return SystemParameters.WorkArea; }
        }

        const double CellGap = 16;   // between grid columns (unscaled)

        int GridColumns(Rect wa)
        {
            int n = servers.Count;
            int c = setColumns > 0 ? setColumns : n <= 1 ? 1 : n <= 4 ? 2 : n <= 9 ? 3 : 4;
            c = Math.Min(c, Math.Max(1, n));
            // the whole width must fit in 95 % of the monitor
            int max = (int)Math.Floor((wa.Width * 0.95 / setScale - ExpandedWidth) / (ChartW + CellGap)) + 1;
            return Math.Max(1, Math.Min(c, max));
        }

        static Style thinScroll;
        static Style ThinScrollBar()
        {
            if (thinScroll == null)
                thinScroll = (Style)XamlReader.Parse(
@"<Style xmlns='http://schemas.microsoft.com/winfx/2006/xaml/presentation' xmlns:x='http://schemas.microsoft.com/winfx/2006/xaml' TargetType='ScrollBar'>
  <Setter Property='Width' Value='8'/>
  <Setter Property='MinWidth' Value='8'/>
  <Setter Property='Template'><Setter.Value>
    <ControlTemplate TargetType='ScrollBar'>
      <Track x:Name='PART_Track' IsDirectionReversed='True'>
        <Track.Thumb><Thumb><Thumb.Template><ControlTemplate TargetType='Thumb'>
          <Border CornerRadius='4' Background='#45FFFFFF' Margin='1,0,1,0'/>
        </ControlTemplate></Thumb.Template></Thumb></Track.Thumb>
      </Track>
    </ControlTemplate>
  </Setter.Value></Setter>
</Style>");
            return thinScroll;
        }

        void SetScale(double s)
        {
            if (Math.Abs(s - setScale) < 0.001) return;
            setScale = s;
            card.LayoutTransform = new ScaleTransform(s, s);
            if (miSize != null)
                for (int i = 0; i < miSize.Items.Count && i < Scales.Length; i++)
                    ((MenuItem)miSize.Items[i]).IsChecked = Math.Abs(Scales[i] - s) < 0.001;
            SaveSettings();
            UpdateUI();
        }

        // ---------- checking ----------
        void CheckAll() { foreach (var s in servers.ToList()) Check(s); }

        void Check(Server s)
        {
            if (s.Checking) return;
            if (string.IsNullOrWhiteSpace(s.Host)) { s.Stat = null; s.ErrKind = null; s.ErrText = null; UpdateUI(); return; }
            s.Checking = true;
            var job = new Job { Id = s.Id, Host = (s.Host ?? "").Trim(), User = (s.User ?? "").Trim(), Key = PrivKey(s), Services = s.Services, Port = s.Port, Docker = s.Docker, Gen = s.Gen };
            UpdateUI();
            ThreadPool.QueueUserWorkItem(delegate
            {
                var r = Collector.Run(job);
                Win.Dispatcher.BeginInvoke(new Action(delegate { Apply(s, r); }));
            });
        }

        void Apply(Server s, Result r)
        {
            s.Checking = false;
            if (!servers.Contains(s)) return;
            if (r.Gen != s.Gen) { Check(s); return; }   // settings changed while checking: the result is for the old address
            s.Tried = true;
            bool ok = r.Stat != null;
            if (ok)
            {
                s.Stat = r.Stat; s.ErrKind = s.ErrText = null; s.LastOk = DateTime.Now; s.Fails = 0; s.FastUntil = DateTime.MinValue;
                s.CpuHigh = r.Stat.Cpu >= setCpu ? s.CpuHigh + 1 : 0;
                var running = new HashSet<string>(r.Stat.Containers.Where(c => c.Running).Select(c => c.Name));
                var listed = new HashSet<string>(r.Stat.Containers.Select(c => c.Name));
                foreach (var n in s.WasRunning) if (!running.Contains(n) && listed.Contains(n)) s.Stopped.Add(n);
                s.Stopped.RemoveWhere(n => running.Contains(n) || !listed.Contains(n));
                s.WasRunning = running;
                AddSample(s, r.Stat);
            }
            else
            {
                s.ErrKind = r.Kind ?? "error"; s.ErrText = r.Error; s.Fails++;
            }
            Evaluate(s, ok);
            UpdateUI();
            RefreshManage(s);
        }

        // ---------- history (charts) ----------
        static double UnixNow() { return (DateTime.UtcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds; }
        static string HistPath(Server s) { return IOPath.Combine(Paths.DataDir, "history-" + s.Id + ".json"); }

        void LoadHistory(Server s)
        {
            try
            {
                string p = HistPath(s);
                if (!File.Exists(p)) return;
                var arr = js.Deserialize<ArrayList>(File.ReadAllText(p));
                double min = UnixNow() - 3600;
                foreach (object o in arr)
                {
                    var a = o as ArrayList;
                    if (a == null || a.Count < 5) continue;
                    var v = new double[5];
                    bool good = true;
                    for (int i = 0; i < 5 && good; i++)
                    {
                        object x = a[i];
                        if (!(x is int || x is long || x is decimal || x is double)) { good = false; break; }
                        v[i] = ToDouble(x);
                        if (double.IsNaN(v[i]) || double.IsInfinity(v[i])) good = false;
                    }
                    if (good && v[0] >= min) s.Hist.Add(v);
                }
                s.Hist.Sort((x, y) => x[0].CompareTo(y[0]));
            }
            catch { }
            s.HistFor = (s.Host ?? "").Trim().ToLowerInvariant();
        }

        static bool Finite(double[] v) { return v.All(x => !double.IsNaN(x) && !double.IsInfinity(x)); }

        void WriteHistory(Server s)
        {
            try
            {
                Directory.CreateDirectory(Paths.DataDir);
                string p = HistPath(s), tmp = p + ".tmp";
                File.WriteAllText(tmp, js.Serialize(s.Hist.Where(Finite).ToList()), new UTF8Encoding(false));
                if (File.Exists(p)) File.Replace(tmp, p, null); else File.Move(tmp, p);
            }
            catch { }
        }

        void AddSample(Server s, Stat st)
        {
            double t = Math.Round(UnixNow());
            var v = new[] { t, Math.Round(Math.Max(0, st.Cpu), 1), Math.Round(st.RamPct, 1), Math.Round(Math.Max(0, st.Rx)), Math.Round(Math.Max(0, st.Tx)) };
            if (Finite(v)) s.Hist.Add(v);
            s.Hist.RemoveAll(x => x[0] < t - 3600);
            WriteHistory(s);
        }

        // alerts: notify when a problem appears, and once when everything is fine again
        void Evaluate(Server s, bool ok)
        {
            var act = new Dictionary<string, string>();
            if (!ok)
            {
                foreach (var kv in s.Active) if (kv.Key != "conn") act[kv.Key] = kv.Value;   // metrics unknown: keep the last state
                if (s.ErrKind == "auth") act["conn"] = "Chưa đăng nhập bằng SSH key";
                else if (s.ErrKind == "hostkey") act["conn"] = "Khoá máy chủ đã thay đổi";
                else if (s.Fails >= 2) act["conn"] = s.ErrKind == "offline" ? "Mất kết nối" : "Lỗi: " + s.ErrText;
            }
            else
            {
                var st = s.Stat;
                if (s.CpuHigh >= 2) act["cpu"] = "CPU " + st.Cpu.ToString("0", Inv) + "%";
                if (st.RamPct >= setRam) act["ram"] = "RAM " + st.RamPct.ToString("0", Inv) + "%";
                foreach (var d in st.Disks) if (d.Pct >= setDisk) act["disk:" + d.Mount] = "Disk " + d.Mount + " " + d.Pct.ToString("0", Inv) + "%";
                foreach (var v in st.Services) if (!v.Ok) act["svc:" + v.Name] = "Service " + v.Name + ": " + (string.IsNullOrEmpty(v.State) ? "không chạy" : v.State);
                foreach (var n in s.Stopped) act["ct:" + n] = "Container " + n + " đã dừng";
            }
            var added = act.Where(kv => !s.Active.ContainsKey(kv.Key)).Select(kv => kv.Value).ToList();
            bool recovered = s.Active.Count > 0 && act.Count == 0;
            s.Active = act;
            string title = "Server Monitor: " + s.Display;
            if (added.Count > 0) Notify(title, string.Join("\n", added.ToArray()), true);
            else if (recovered) Notify(title, "Đã ổn trở lại", false);
        }

        void Notify(string title, string text, bool warn)
        {
            if (!setNotify) return;
            if (Paths.TestMode)
                try { File.AppendAllText(IOPath.Combine(Paths.DataDir, "notifications.log"), DateTime.Now.ToString("HH:mm:ss", Inv) + " | " + title + " | " + text.Replace("\n", " / ") + "\r\n", Encoding.UTF8); } catch { }
            notes.Enqueue(new[] { title, text, warn ? "1" : "0" });
            if (!noteTimer.IsEnabled) { ShowNextNote(); noteTimer.Start(); }
        }

        void ShowNextNote()
        {
            if (notes.Count == 0 || tray == null) { noteTimer.Stop(); return; }
            var n = notes.Dequeue();
            updateBalloon = false;
            string text = n[1].Length > 250 ? n[1].Substring(0, 249) + "…" : n[1];
            tray.ShowBalloonTip(6000, n[0], text, n[2] == "1" ? System.Windows.Forms.ToolTipIcon.Warning : System.Windows.Forms.ToolTipIcon.Info);
        }

        // ---------- terminals ----------
        static string PsQ(string s) { return "'" + (s ?? "").Replace("'", "''") + "'"; }

        void RunInTerminal(string name, string script)
        {
            try
            {
                string path = IOPath.Combine(IOPath.GetTempPath(), "server-monitor-widget-" + name + ".ps1");
                File.WriteAllText(path, script, new UTF8Encoding(true));   // BOM: PowerShell 5.1 needs it for Vietnamese text
                string home = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
                string psArgs = "-NoProfile -ExecutionPolicy Bypass -NoExit -File \"" + path + "\"";
                // Windows Terminal when installed (tabs, better rendering), else a PowerShell window
                string wt = IOPath.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), @"Microsoft\WindowsApps\wt.exe");
                var psi = File.Exists(wt)
                    ? new System.Diagnostics.ProcessStartInfo(wt, "-d \"" + home + "\" powershell.exe " + psArgs)
                    : new System.Diagnostics.ProcessStartInfo("powershell.exe", psArgs) { WorkingDirectory = home };
                psi.UseShellExecute = true;
                System.Diagnostics.Process.Start(psi);
            }
            catch (Exception ex) { MessageBox.Show("Không mở được terminal: " + ex.Message, AppName); }
        }

        bool CanSsh(Server s, out string ssh)
        {
            ssh = Collector.SshPath();
            string bad = Collector.Validate((s.Host ?? "").Trim(), (s.User ?? "").Trim(), (s.Key ?? "").Trim());
            if (bad != null) { MessageBox.Show(bad, AppName); return false; }
            if (ssh == null) { MessageBox.Show(Collector.NoSsh, AppName); return false; }
            return true;
        }

        // the private key, even if the .pub file was picked
        static string PrivKey(Server s)
        {
            string k = (s.Key ?? "").Trim();
            return k.EndsWith(".pub", StringComparison.OrdinalIgnoreCase) ? k.Substring(0, k.Length - 4) : k;
        }

        void OpenSsh(Server s)
        {
            string ssh;
            if (!CanSsh(s, out ssh)) return;
            var args = new List<string> { "-p", s.Port.ToString(Inv) };
            if (PrivKey(s) != "") { args.Add("-i"); args.Add(PrivKey(s)); }
            args.Add(TargetOf(s));
            string script = "$Host.UI.RawUI.WindowTitle = " + PsQ(s.Display + " (" + TargetOf(s) + ") - " + AppName) + "\r\n"
                + "& " + PsQ(ssh) + " " + string.Join(" ", args.Select(PsQ).ToArray()) + "\r\n";
            RunInTerminal("ssh-" + s.Id, script);
        }

        static string TargetOf(Server s)
        {
            string h = (s.Host ?? "").Trim(), u = (s.User ?? "").Trim();
            return u.Length == 0 ? h : u + "@" + h;
        }

        const string KeySetupScript = @"$Host.UI.RawUI.WindowTitle = __TITLE__
$ssh = __SSH__
$keygen = Join-Path (Split-Path $ssh) 'ssh-keygen.exe'
$key = __KEY__
if (-not $key) { $key = __DEFKEY__ }
Write-Host ''
Write-Host '  Thiết lập SSH key cho __NAME__' -ForegroundColor Cyan
Write-Host ''
if (-not (Test-Path -LiteralPath $key)) {
    Write-Host ""  Chưa có SSH key, đang tạo: $key""
    New-Item -ItemType Directory -Force -Path (Split-Path $key) | Out-Null
    & $keygen -q -t ed25519 -N '""""' -f $key
    if (-not (Test-Path -LiteralPath $key)) { Write-Host '  Không tạo được SSH key.' -ForegroundColor Red; return }
}
if (-not (Test-Path -LiteralPath ""$key.pub"")) { Write-Host ""  Không thấy khoá công khai $key.pub"" -ForegroundColor Red; return }
$pub = (Get-Content -LiteralPath ""$key.pub"" -Raw).Trim()
Write-Host '  Nhập mật khẩu của server (chỉ cần một lần):' -ForegroundColor Yellow
& $ssh -p __PORT__ -o StrictHostKeyChecking=accept-new __TARGET__ ""umask 077; mkdir -p ~/.ssh && printf '%s\n' '$pub' >> ~/.ssh/authorized_keys""
if ($LASTEXITCODE -eq 0) {
    Write-Host ''
    Write-Host '  Xong. Widget sẽ tự kết nối lại.' -ForegroundColor Green
} else {
    Write-Host ''
    Write-Host ""  Chưa được (mã lỗi $LASTEXITCODE). Kiểm tra lại Host, Port, User và mật khẩu rồi thử lại."" -ForegroundColor Red
}
";

        void SetupKey(Server s)
        {
            string ssh;
            if (!CanSsh(s, out ssh)) return;
            string script = KeySetupScript
                .Replace("__TITLE__", PsQ("Thiết lập SSH key - " + s.Display + " - " + AppName))
                .Replace("__SSH__", PsQ(ssh))
                .Replace("__KEY__", PsQ(PrivKey(s)))
                .Replace("__DEFKEY__", PsQ(IOPath.Combine(Paths.Home, @".ssh\id_ed25519")))
                .Replace("__NAME__", (s.Display + " (" + TargetOf(s) + ")").Replace("'", "''"))
                .Replace("__PORT__", s.Port.ToString(Inv))
                .Replace("__TARGET__", PsQ(TargetOf(s)));
            RunInTerminal("key-" + s.Id, script);
            s.FastUntil = DateTime.Now.AddMinutes(1);
        }

        // ---------- server management ----------
        void AddServer()
        {
            var s = new Server { Id = NewId(), Port = 22, Docker = true };
            servers.Add(s);
            SaveSettings();
            UpdateUI();
            if (settingsWin == null) OpenSettings(); else { RebuildSettings(); settingsWin.Activate(); }
            if (settingsScroll != null) settingsScroll.Dispatcher.BeginInvoke(DispatcherPriority.Loaded, new Action(settingsScroll.ScrollToEnd));
        }

        void RemoveServer(Server s)
        {
            var res = MessageBox.Show("Bỏ theo dõi server \"" + s.Display + "\"?", AppName, MessageBoxButton.YesNo, MessageBoxImage.Question);
            if (res != MessageBoxResult.Yes) return;
            servers.Remove(s);
            try { File.Delete(HistPath(s)); } catch { }
            ManageView mv;
            if (manage.TryGetValue(s, out mv)) mv.Win.Close();
            SaveSettings();
            RebuildSettings();
            UpdateUI();
        }

        void MoveServer(Server s, int delta)
        {
            int i = servers.IndexOf(s), j = i + delta;
            if (i < 0 || j < 0 || j >= servers.Count) return;
            servers.RemoveAt(i);
            servers.Insert(j, s);
            SaveSettings();
            RebuildSettings();
            UpdateUI();
        }

        void ConfigChanged(Server s)
        {
            s.ResetState();
            string host = (s.Host ?? "").Trim().ToLowerInvariant();
            if (host != s.HistFor)
            {
                // another machine: its chart starts empty (file overwritten with [])
                s.HistFor = host;
                s.Hist.Clear();
                WriteHistory(s);
            }
            SaveSettings();
            pendingRecheck.Add(s);
            applyTimer.Stop(); applyTimer.Start();
            UpdateUI();
        }

        // ---------- settings window ----------
        static TextBox Box(string text, string tip = null)
        {
            var tb = new TextBox
            {
                Text = text ?? "", Background = B("#26FFFFFF"), Foreground = Brushes.White, CaretBrush = Brushes.White,
                BorderBrush = B("#40FFFFFF"), BorderThickness = new Thickness(1), Padding = new Thickness(6, 3, 6, 3), FontSize = 12
            };
            if (tip != null) tb.ToolTip = tip;
            return tb;
        }

        static DockPanel Field(string label, UIElement input, double top = 6)
        {
            var row = new DockPanel { Margin = new Thickness(0, top, 0, 0) };
            var lbl = T(label, "#A6FFFFFF", 11.5);
            lbl.Width = 70; lbl.VerticalAlignment = VerticalAlignment.Center;
            row.Children.Add(lbl);
            row.Children.Add(input);
            return row;
        }

        static ComboBox Combo(IEnumerable<string> items, int selected, double width = 90)
        {
            var c = new ComboBox { Width = width, FontSize = 12 };
            foreach (var it in items) c.Items.Add(it);
            c.SelectedIndex = selected;
            return c;
        }

        DockPanel SettingRow(string label, UIElement right, double top = 10)
        {
            var row = new DockPanel { Margin = new Thickness(0, top, 0, 0) };
            var lbl = T(label, "#FFFFFFFF", 12.5, true);
            lbl.VerticalAlignment = VerticalAlignment.Center;
            DockPanel.SetDock(right, Dock.Right);
            row.Children.Add(right);
            row.Children.Add(lbl);
            return row;
        }

        void OpenSettings()
        {
            if (settingsWin != null) { settingsWin.Activate(); return; }
            var w = new Window
            {
                Title = "Cài đặt server - " + AppName, Width = 500, SizeToContent = SizeToContent.Height, ResizeMode = ResizeMode.CanResizeWithGrip, MinWidth = 420, MaxHeight = SystemParameters.WorkArea.Height - 16,
                WindowStartupLocation = WindowStartupLocation.CenterScreen, Background = B("#FF262624"), Topmost = true
            };
            var dock = new DockPanel { Margin = new Thickness(18, 14, 18, 16), LastChildFill = true };
            var head = new StackPanel();
            var root = new StackPanel();
            head.Children.Add(T("Server đang theo dõi", "#FFFFFFFF", 15, true));
            var intro = T("Widget đăng nhập bằng SSH key (không lưu mật khẩu). Chưa có key thì bấm \"Thiết lập SSH key\" và nhập mật khẩu server một lần.", "#80FFFFFF", 11);
            intro.TextWrapping = TextWrapping.Wrap; intro.Margin = new Thickness(0, 4, 0, 0);
            head.Children.Add(intro);

            settingsList = new StackPanel { Margin = new Thickness(0, 4, 0, 0) };
            var scroll = settingsScroll = new ScrollViewer { Content = settingsList, VerticalScrollBarVisibility = ScrollBarVisibility.Auto };

            var add = Btn("+ Thêm server", "#FF238636", "#FF2EA043", AddServer);
            add.Margin = new Thickness(0, 12, 0, 0);
            root.Children.Add(add);

            root.Children.Add(new Border { Height = 1, Background = B("#20FFFFFF"), Margin = new Thickness(0, 14, 0, 2) });

            var ci = Combo(Intervals.Select(x => x + " giây"), Math.Max(0, Array.IndexOf(Intervals, setInterval)));
            if (Array.IndexOf(Intervals, setInterval) < 0) { ci.Items.Add(setInterval + " giây"); ci.SelectedIndex = ci.Items.Count - 1; }
            ci.SelectionChanged += delegate
            {
                if (ci.SelectedIndex < 0 || ci.SelectedIndex >= Intervals.Length) return;
                setInterval = Intervals[ci.SelectedIndex];
                checkTimer.Interval = TimeSpan.FromSeconds(setInterval);
                SaveSettings(); UpdateUI();
            };
            root.Children.Add(SettingRow("Kiểm tra mỗi", ci));

            var thrRow = new StackPanel { Orientation = Orientation.Horizontal };
            var pcts = Enumerable.Range(50, 50).Select(x => x + "%").ToList();
            foreach (var key in new[] { "CPU", "RAM", "Disk" })
            {
                string k = key;
                int cur = k == "CPU" ? setCpu : k == "RAM" ? setRam : setDisk;
                var lb = T(k, "#A6FFFFFF", 11.5); lb.VerticalAlignment = VerticalAlignment.Center; lb.Margin = new Thickness(10, 0, 5, 0);
                var cb = Combo(pcts, cur - 50, 62);
                cb.SelectionChanged += delegate
                {
                    int v = cb.SelectedIndex + 50;
                    if (k == "CPU") setCpu = v; else if (k == "RAM") setRam = v; else setDisk = v;
                    SaveSettings(); UpdateUI();
                };
                thrRow.Children.Add(lb); thrRow.Children.Add(cb);
            }
            root.Children.Add(SettingRow("Ngưỡng cảnh báo", thrRow));

            var notify = new CheckBox { Content = "Thông báo khi có sự cố", IsChecked = setNotify, Foreground = Brushes.White, FontSize = 12.5, FontWeight = FontWeights.SemiBold, Margin = new Thickness(0, 12, 0, 0) };
            notify.Click += delegate { setNotify = notify.IsChecked == true; SaveSettings(); };
            root.Children.Add(notify);

            var cs = Combo(Scales.Select(ScaleText), Array.FindIndex(Scales, x => Math.Abs(x - setScale) < 0.001), 135);
            if (cs.SelectedIndex < 0) { cs.Items.Add(ScaleText(setScale)); cs.SelectedIndex = cs.Items.Count - 1; }
            cs.SelectionChanged += delegate { if (cs.SelectedIndex >= 0 && cs.SelectedIndex < Scales.Length) SetScale(Scales[cs.SelectedIndex]); };
            root.Children.Add(SettingRow("Kích thước hiển thị của widget", cs, 12));

            var cl = settingsColsCombo = Combo(LayoutNames, setColumns, 135);
            cl.SelectionChanged += delegate { if (cl.SelectedIndex >= 0) SetColumns(cl.SelectedIndex); };
            root.Children.Add(SettingRow("Bố cục (nhiều server xếp thành lưới ngang)", cl, 12));

            var done = Btn("Xong", "#30FFFFFF", "#45FFFFFF", delegate { w.Close(); });
            done.HorizontalAlignment = HorizontalAlignment.Right; done.Margin = new Thickness(0, 14, 0, 0);
            root.Children.Add(done);

            // title on top, settings and buttons at the bottom, the list in between takes what is left
            // and scrolls: so the window can be resized by dragging (its edges or the grip)
            DockPanel.SetDock(head, Dock.Top); DockPanel.SetDock(root, Dock.Bottom);
            dock.Children.Add(head); dock.Children.Add(root); dock.Children.Add(scroll);
            w.Content = dock;
            // growing with the list (SizeToContent) must not push the bottom off the screen
            w.SizeChanged += delegate
            {
                var wa = SystemParameters.WorkArea;
                if (w.Top + w.ActualHeight > wa.Bottom) w.Top = Math.Max(wa.Top, wa.Bottom - w.ActualHeight);
            };            // smallest height: everything but the list, plus about two lines of it
            w.ContentRendered += delegate { w.MinHeight = Math.Min(w.ActualHeight, (w.ActualHeight - dock.ActualHeight) + dock.Margin.Top + dock.Margin.Bottom + head.ActualHeight + root.ActualHeight + 90); };            w.Closed += delegate { settingsWin = null; settingsList = null; settingsScroll = null; settingsColsCombo = null; settingsStatus.Clear(); };
            settingsWin = w;
            RebuildSettings();
            w.Show();
        }

        void RebuildSettings()
        {
            if (settingsList == null) return;
            settingsList.Children.Clear();
            settingsStatus.Clear();
            if (servers.Count == 0)
            {
                var empty = T("Chưa có server nào. Bấm \"+ Thêm server\" bên dưới.", "#A6FFFFFF", 12);
                empty.Margin = new Thickness(0, 12, 0, 0);
                settingsList.Children.Add(empty);
            }
            foreach (var s in servers) settingsList.Children.Add(ServerRow(s));
        }

        void RefreshSettingsStatus()
        {
            foreach (var kv in settingsStatus)
            {
                string color;
                kv.Value.Text = StatusText(kv.Key, out color);
                kv.Value.Foreground = B(color);
            }
        }

        UIElement ServerRow(Server s)
        {
            var cardB = new Border { Background = B("#14FFFFFF"), CornerRadius = new CornerRadius(8), Padding = new Thickness(12, 10, 12, 10), Margin = new Thickness(0, 10, 0, 0) };
            var sp = new StackPanel();

            var status = T("", Grey, 11.5);
            status.TextWrapping = TextWrapping.Wrap;
            settingsStatus[s] = status;
            string col;
            status.Text = StatusText(s, out col); status.Foreground = B(col);
            sp.Children.Add(status);

            var name = Box(s.Name, "Tên hiển thị, ví dụ: web1, Database. Để trống thì hiện Host.");
            name.TextChanged += delegate { s.Name = name.Text.Trim(); SaveSettings(); UpdateUI(); };
            sp.Children.Add(Field("Tên", name));

            var hostRow = new DockPanel();
            var port = Box(s.Port.ToString(Inv), "Cổng SSH (mặc định 22)");
            port.Width = 60;
            port.TextChanged += delegate
            {
                int p;
                if (int.TryParse(port.Text.Trim(), out p) && p > 0 && p <= 65535 && p != s.Port) { s.Port = p; ConfigChanged(s); }
            };
            DockPanel.SetDock(port, Dock.Right);
            var portLbl = T("Port", "#A6FFFFFF", 11.5); portLbl.VerticalAlignment = VerticalAlignment.Center; portLbl.Margin = new Thickness(10, 0, 6, 0);
            DockPanel.SetDock(portLbl, Dock.Right);
            var host = Box(s.Host, "Địa chỉ IP hoặc tên miền của server");
            host.TextChanged += delegate { s.Host = host.Text.Trim(); ConfigChanged(s); };
            hostRow.Children.Add(port); hostRow.Children.Add(portLbl); hostRow.Children.Add(host);
            sp.Children.Add(Field("Host", hostRow));

            var user = Box(s.User, "Tài khoản SSH trên server, ví dụ: ubuntu, root");
            user.TextChanged += delegate { s.User = user.Text.Trim(); ConfigChanged(s); };
            sp.Children.Add(Field("User", user));

            var keyRow = new DockPanel();
            var key = Box(s.Key, "Tuỳ chọn: file private key. Để trống thì dùng key mặc định (~/.ssh/id_ed25519, id_rsa…)");
            var pick = SmallBtn("Chọn…", delegate
            {
                var dlg = new OpenFileDialog { Title = "Chọn file SSH private key", CheckFileExists = true };
                try { string dir = IOPath.Combine(Paths.Home, ".ssh"); if (Directory.Exists(dir)) dlg.InitialDirectory = dir; } catch { }
                if (dlg.ShowDialog(settingsWin) == true) key.Text = dlg.FileName;
            });
            pick.Margin = new Thickness(6, 0, 0, 0);
            DockPanel.SetDock(pick, Dock.Right);
            key.TextChanged += delegate { s.Key = key.Text.Trim(); ConfigChanged(s); };
            keyRow.Children.Add(pick); keyRow.Children.Add(key);
            sp.Children.Add(Field("SSH key", keyRow));

            var svc = Box(s.Services, "Tên các dịch vụ systemd cần theo dõi, cách nhau bằng dấu cách. Ví dụ: nginx mysql docker");
            svc.TextChanged += delegate { s.Services = svc.Text.Trim(); ConfigChanged(s); };
            sp.Children.Add(Field("Services", svc));

            var docker = new CheckBox { Content = "Theo dõi Docker containers", IsChecked = s.Docker, Foreground = Brushes.White, FontSize = 12, Margin = new Thickness(70, 8, 0, 0) };
            docker.Click += delegate { s.Docker = docker.IsChecked == true; ConfigChanged(s); };
            sp.Children.Add(docker);

            var btns = new WrapPanel { Margin = new Thickness(0, 10, 0, 0) };
            btns.Children.Add(SmallBtn("Thiết lập SSH key", delegate { SetupKey(s); }));
            btns.Children.Add(SmallBtn("Mở SSH", delegate { OpenSsh(s); }));
            var del = SmallBtn("Xoá", delegate { RemoveServer(s); });
            ((TextBlock)del.Child).Foreground = B("#FFFF8A8D");
            del.ToolTip = "Bỏ theo dõi server này (không đụng gì tới server)";
            btns.Children.Add(del);
            // change the order (widget, tray and this list follow it)
            int idx = servers.IndexOf(s);
            var up = SmallBtn("▲", delegate { MoveServer(s, -1); });
            up.ToolTip = "Chuyển lên trên"; up.Padding = new Thickness(7, 3, 7, 4);
            if (idx <= 0) { up.IsEnabled = false; up.Opacity = 0.3; }
            btns.Children.Add(up);
            var down = SmallBtn("▼", delegate { MoveServer(s, 1); });
            down.ToolTip = "Chuyển xuống dưới"; down.Padding = new Thickness(7, 3, 7, 4);
            if (idx >= servers.Count - 1) { down.IsEnabled = false; down.Opacity = 0.3; }
            btns.Children.Add(down);
            sp.Children.Add(btns);

            cardB.Child = sp;
            return cardB;
        }

        string StatusText(Server s, out string color)
        {
            if (string.IsNullOrWhiteSpace(s.Host)) { color = Yellow; return "Nhập Host và User của server bên dưới"; }
            if (s.ErrText != null) { color = Red; return s.ErrText; }
            if (s.Stat != null) { color = Green; return "Đang kết nối được · " + (s.Stat.Host ?? "") + " · cập nhật " + Ago(s.LastOk); }
            color = Grey; return s.Checking ? "Đang kiểm tra…" : "Chưa kiểm tra";
        }

        // ---------- UI ----------
        UIElement Bar(string label, double pct, string right, double thr)
        {
            var sp = new StackPanel { Margin = new Thickness(0, 8, 0, 0) };
            var dp = new DockPanel();
            var pctTb = new TextBlock { Text = pct < 0 ? "–" : pct.ToString("0", Inv) + "%", Foreground = B("#A6FFFFFF"), FontSize = 12, Margin = new Thickness(8, 0, 0, 0), Width = 34, TextAlignment = TextAlignment.Right };
            DockPanel.SetDock(pctTb, Dock.Right); dp.Children.Add(pctTb);
            var rt = new TextBlock { Text = right ?? "", Foreground = B("#80FFFFFF"), FontSize = 11, VerticalAlignment = VerticalAlignment.Center };
            DockPanel.SetDock(rt, Dock.Right); dp.Children.Add(rt);
            dp.Children.Add(new TextBlock { Text = label ?? "", Foreground = Brushes.White, FontSize = 12.5, FontWeight = FontWeights.SemiBold, TextTrimming = TextTrimming.CharacterEllipsis });
            sp.Children.Add(dp);

            double p = Math.Max(0, Math.Min(100, pct));
            var g = new Grid { Height = 4, Margin = new Thickness(0, 5, 0, 0) };
            g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(p, GridUnitType.Star) });
            g.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(100 - p, GridUnitType.Star) });
            var track = new Border { Background = B("#33FFFFFF"), CornerRadius = new CornerRadius(2) };
            Grid.SetColumnSpan(track, 2);
            g.Children.Add(track);
            if (p > 0) g.Children.Add(new Border { Background = B(BarColor(pct, thr)), CornerRadius = new CornerRadius(2) });
            sp.Children.Add(g);
            return sp;
        }

        UIElement Ring(double pct, bool hasData, bool problem, string shortLabel, string tip)
        {
            double size = 26, st = 3, r = (size - st) / 2, c = size / 2;
            var g = new Grid { Width = size, Height = size };
            g.Children.Add(new WEllipse { Width = size - st, Height = size - st, Stroke = B("#33FFFFFF"), StrokeThickness = st });
            double p = problem ? 100 : Math.Max(0, Math.Min(100, pct));
            var color = B(problem ? Red : BarColor(pct, Math.Min(setCpu, Math.Min(setRam, setDisk))));
            if ((hasData || problem) && p >= 99.9)
                g.Children.Add(new WEllipse { Width = size - st, Height = size - st, Stroke = color, StrokeThickness = st });
            else if (hasData && p > 0)
            {
                double a = p / 100 * 2 * Math.PI;
                var fig = new PathFigure { StartPoint = new Point(c, c - r) };
                fig.Segments.Add(new ArcSegment(new Point(c + r * Math.Sin(a), c - r * Math.Cos(a)), new Size(r, r), 0, p > 50, SweepDirection.Clockwise, true));
                var geo = new PathGeometry(); geo.Figures.Add(fig);
                g.Children.Add(new WPath { Data = geo, Stroke = color, StrokeThickness = st, StrokeStartLineCap = PenLineCap.Round, StrokeEndLineCap = PenLineCap.Round });
            }
            string text = problem ? "!" : hasData ? pct.ToString("0", Inv) : "–";
            g.Children.Add(new TextBlock { Text = text, Foreground = Brushes.White, FontSize = problem ? 12 : 9, FontWeight = problem ? FontWeights.Bold : FontWeights.SemiBold, HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center });

            var sp = new StackPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 0, 8, 0), ToolTip = tip, Background = Brushes.Transparent };
            sp.Children.Add(g);
            sp.Children.Add(new TextBlock { Text = shortLabel, Foreground = B("#FFB4E5BE"), FontSize = 11, Margin = new Thickness(5, 0, 0, 0), VerticalAlignment = VerticalAlignment.Center });
            return sp;
        }

        string DotColor(Server s)
        {
            if (!s.Tried && s.Stat == null) return Grey;
            return s.HasProblem ? Red : Green;
        }

        UIElement ServerSection(Server s)
        {
            var sp = new StackPanel();

            var top = new DockPanel();
            var term = new Border { Width = 26, Height = 20, CornerRadius = new CornerRadius(4), Background = Brushes.Transparent, Cursor = Cursors.Hand, ToolTip = "Mở terminal SSH tới server này", VerticalAlignment = VerticalAlignment.Center };
            term.Child = new TextBlock { Text = ">_", Foreground = B("#B3FFFFFF"), FontSize = 11, FontFamily = new FontFamily("Consolas"), FontWeight = FontWeights.Bold, HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center };
            HookButton(term, "#30FFFFFF", delegate { OpenSsh(s); });
            DockPanel.SetDock(term, Dock.Right); top.Children.Add(term);
            var mng = new Border { Width = 24, Height = 20, CornerRadius = new CornerRadius(4), Background = Brushes.Transparent, Cursor = Cursors.Hand, ToolTip = "Quản lý dịch vụ và container", VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(0, 0, 2, 0) };
            mng.Child = new TextBlock { Text = "☰", Foreground = B("#B3FFFFFF"), FontSize = 12, FontFamily = new FontFamily("Segoe UI Symbol"), HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center };
            HookButton(mng, "#30FFFFFF", delegate { OpenManage(s); });
            DockPanel.SetDock(mng, Dock.Right); top.Children.Add(mng);
            var title = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
            title.Children.Add(Dot(DotColor(s)));
            title.Children.Add(T(s.Display, "#FFFFFFFF", 13, true));
            if (!string.IsNullOrWhiteSpace(s.Host))
            {
                var tg = T(TargetOf(s) + (s.Port != 22 ? ":" + s.Port : ""), "#66FFFFFF", 11);
                tg.Margin = new Thickness(7, 1, 0, 0); tg.VerticalAlignment = VerticalAlignment.Center; tg.MaxWidth = 170;
                title.Children.Add(tg);
            }
            top.Children.Add(title);
            sp.Children.Add(top);

            var st = s.Stat;
            if (st != null)
            {
                var data = new StackPanel { Opacity = s.ErrText != null ? 0.45 : 1 };
                string cpuRight = (st.Load.Length > 0 ? "load " + st.Load.Split(' ')[0] + " · " : "") + (st.Cpus > 0 ? st.Cpus + " CPU" : "");
                data.Children.Add(Bar("CPU", st.Cpu, cpuRight, setCpu));
                if (st.MemTotal > 0) data.Children.Add(Bar("RAM", st.RamPct, Gb(st.MemUsed) + "/" + Gb(st.MemTotal) + " GB", setRam));
                foreach (var d in st.Disks) data.Children.Add(Bar("Disk " + d.Mount, d.Pct, SizePair(d.UsedKB, d.TotalKB), setDisk));
                data.Children.Add(Charts(s));

                var parts = new List<string>();
                if (st.Rx >= 0) parts.Add("↓ " + Rate(st.Rx) + "  ↑ " + Rate(st.Tx));
                if (st.Uptime > 0) parts.Add("Uptime " + UptimeText(st.Uptime));
                if (!string.IsNullOrEmpty(st.Os)) parts.Add(st.Os);
                var info = T(string.Join(" · ", parts.ToArray()), "#80FFFFFF", 10.5);
                info.TextWrapping = TextWrapping.Wrap; info.Margin = new Thickness(0, 8, 0, 0);
                data.Children.Add(info);

                if (st.Services.Count > 0)
                {
                    var chips = new WrapPanel { Margin = new Thickness(0, 6, 0, 0) };
                    foreach (var v in st.Services)
                    {
                        var chip = new Border { Background = B("#1AFFFFFF"), CornerRadius = new CornerRadius(9), Padding = new Thickness(7, 1, 8, 2), Margin = new Thickness(0, 0, 5, 4), ToolTip = v.Name + ": " + (string.IsNullOrEmpty(v.State) ? "không chạy" : v.State) };
                        var tb = new TextBlock { FontSize = 11 };
                        tb.Inlines.Add(new Run("● ") { Foreground = B(v.Ok ? Green : Red) });
                        tb.Inlines.Add(new Run(v.Name) { Foreground = B(v.Ok ? "#D9FFFFFF" : "#FFFF8A8D") });
                        chip.Child = tb;
                        chip.Cursor = Cursors.Hand;
                        chip.ToolTip = chip.ToolTip + "\n(bấm để khởi động lại / xem log)";
                        chip.MouseLeftButtonDown += (o, e) => { e.Handled = true; OpenManage(s); };
                        chips.Children.Add(chip);
                    }
                    data.Children.Add(chips);
                }

                if (st.Docker == "noperm")
                {
                    var t = T("Không có quyền đọc Docker (thêm user vào nhóm docker)", Yellow, 11);
                    t.TextWrapping = TextWrapping.Wrap; t.Margin = new Thickness(0, 4, 0, 0);
                    data.Children.Add(t);
                }
                else if (st.Docker == "ok")
                {
                    var tb = new TextBlock { FontSize = 11, Margin = new Thickness(0, st.Services.Count > 0 ? 0 : 6, 0, 0), TextWrapping = TextWrapping.Wrap };
                    int run = st.Containers.Count(x => x.Running), all = st.Containers.Count;
                    tb.Inlines.Add(new Run(all == 0 ? "Docker: 0 container" : "Docker: " + run + "/" + all + " đang chạy") { Foreground = B("#CCFFFFFF") });
                    var down = st.Containers.Where(x => !x.Running).OrderBy(x => s.Stopped.Contains(x.Name) ? 0 : 1).ToList();
                    if (down.Count > 0)
                    {
                        string names = string.Join(", ", down.Take(4).Select(x => x.Name).ToArray()) + (down.Count > 4 ? " +" + (down.Count - 4) : "");
                        tb.Inlines.Add(new Run(" · " + names) { Foreground = B("#FFFF8A8D") });
                        tb.ToolTip = string.Join("\n", down.Select(x => x.Name + ": " + x.Status).ToArray()) + "\n\n";
                    }
                    tb.ToolTip = (tb.ToolTip as string ?? "") + "Bấm để quản lý container";
                    tb.Cursor = Cursors.Hand;
                    tb.MouseLeftButtonDown += (o, e) => { e.Handled = true; OpenManage(s); };
                    data.Children.Add(tb);
                }
                sp.Children.Add(data);
            }
            else if (s.Hist.Count > 0) sp.Children.Add(Charts(s));   // last hour from before a restart, until the first check

            // status line
            string color;
            string text;
            if (string.IsNullOrWhiteSpace(s.Host)) { text = "Chưa nhập Host — mở Cài đặt để điền"; color = Yellow; }
            else if (s.ErrText != null) { text = s.ErrText; color = Red; }
            else if (st != null)
            {
                text = "Cập nhật " + Ago(s.LastOk) + (s.Checking ? " · đang kiểm tra…" : "");
                color = (DateTime.Now - s.LastOk).TotalSeconds > 3 * setInterval ? Yellow : "#66FFFFFF";
            }
            else { text = s.Checking ? "Đang kiểm tra…" : "Chưa kiểm tra"; color = "#66FFFFFF"; }
            var status = T(text, color, 11);
            status.TextWrapping = TextWrapping.Wrap; status.Margin = new Thickness(0, 6, 0, 0);
            sp.Children.Add(status);
            if (s.ErrKind == "auth")
            {
                var b = Btn("Thiết lập SSH key", "#FF238636", "#FF2EA043", delegate { SetupKey(s); }, 11.5);
                b.Padding = new Thickness(10, 4, 10, 5); b.Margin = new Thickness(0, 6, 0, 0);
                sp.Children.Add(b);
            }
            return sp;
        }

        // ---------- charts: last 60 minutes ----------
        const double ChartW = 306;   // content width of the expanded card (340 - padding - border)
        const string CpuC = "#FF4A90E2", RamC = "#FFA06CD5", RxC = "#FF3FB950", TxC = "#FFD29922";

        static UIElement ChartHeader(string left, string[][] legend)
        {
            var dp = new DockPanel { Margin = new Thickness(0, 0, 0, 3) };
            var lg = new TextBlock { FontSize = 9.5, VerticalAlignment = VerticalAlignment.Bottom };
            foreach (var l in legend)
            {
                if (lg.Inlines.Count > 0) lg.Inlines.Add(new Run("  "));
                lg.Inlines.Add(new Run("● ") { Foreground = B(l[1]) });
                lg.Inlines.Add(new Run(l[0]) { Foreground = B("#80FFFFFF") });
            }
            DockPanel.SetDock(lg, Dock.Right); dp.Children.Add(lg);
            dp.Children.Add(T(left, "#80FFFFFF", 10));
            return dp;
        }

        static List<List<double[]>> Segments(List<double[]> h, double gap)
        {
            var segs = new List<List<double[]>>();
            List<double[]> cur = null;
            foreach (var x in h)
            {
                if (cur == null || x[0] - cur[cur.Count - 1][0] > gap) { cur = new List<double[]>(); segs.Add(cur); }
                cur.Add(x);
            }
            return segs;
        }

        // one chart: series = column index in the samples, colours; yMax = value at the top
        Canvas Chart(List<double[]> h, double t0, double height, int[] cols, string[] colors, double yMax, bool fillFirst, bool grid50, double gap)
        {
            var c = new Canvas { Width = ChartW, Height = height, Background = Brushes.Transparent, ClipToBounds = true };
            c.Children.Add(new Border { Width = ChartW, Height = height, Background = B("#0DFFFFFF"), CornerRadius = new CornerRadius(3) });
            c.Children.Add(new System.Windows.Shapes.Line { X1 = 0, X2 = ChartW, Y1 = height - 0.5, Y2 = height - 0.5, Stroke = B("#33FFFFFF"), StrokeThickness = 1 });
            if (grid50)
                c.Children.Add(new System.Windows.Shapes.Line { X1 = 0, X2 = ChartW, Y1 = Math.Round(height / 2) + 0.5, Y2 = Math.Round(height / 2) + 0.5, Stroke = B("#17FFFFFF"), StrokeThickness = 1, StrokeDashArray = new DoubleCollection { 3, 3 } });
            Func<double, double> X = t => Math.Max(0, Math.Min(ChartW, (t - t0) / 3600 * ChartW));
            Func<double, double> Y = v => height - 1.5 - Math.Max(0, Math.Min(1, v / yMax)) * (height - 3);
            foreach (var seg in Segments(h, gap))
            {
                for (int k = cols.Length - 1; k >= 0; k--)
                {
                    int col = cols[k];
                    var brush = B(colors[k]);
                    if (seg.Count == 1)
                    {
                        var dot = new WEllipse { Width = 3, Height = 3, Fill = brush };
                        Canvas.SetLeft(dot, X(seg[0][0]) - 1.5); Canvas.SetTop(dot, Y(seg[0][col]) - 1.5);
                        c.Children.Add(dot);
                        continue;
                    }
                    var pts = new PointCollection(seg.Select(x => new Point(X(x[0]), Y(x[col]))));
                    if (k == 0 && fillFirst)
                    {
                        var fill = new PointCollection(pts);
                        fill.Insert(0, new Point(pts[0].X, height - 1));
                        fill.Add(new Point(pts[pts.Count - 1].X, height - 1));
                        var fc = ((SolidColorBrush)brush).Color; fc.A = 0x26;
                        c.Children.Add(new System.Windows.Shapes.Polygon { Points = fill, Fill = new SolidColorBrush(fc) });
                    }
                    c.Children.Add(new System.Windows.Shapes.Polyline { Points = pts, Stroke = brush, StrokeThickness = 1.5, StrokeLineJoin = PenLineJoin.Round });
                }
            }
            if (h.Count < 2)
            {
                var tb = T("Đang thu thập dữ liệu…", "#66FFFFFF", 10);
                tb.Width = ChartW; tb.TextAlignment = TextAlignment.Center;
                Canvas.SetTop(tb, Math.Max(0, height / 2 - 7));
                c.Children.Add(tb);
            }
            AttachHover(c, h, t0, height);
            return c;
        }

        // hover: thin vertical line + tooltip with the nearest sample
        void AttachHover(Canvas c, List<double[]> h, double t0, double height)
        {
            var line = new System.Windows.Shapes.Line { Y1 = 0, Y2 = height, Stroke = B("#66FFFFFF"), StrokeThickness = 1, Visibility = Visibility.Hidden, IsHitTestVisible = false };
            c.Children.Add(line);
            var tt = new ToolTip { Content = "", Placement = System.Windows.Controls.Primitives.PlacementMode.Relative, PlacementTarget = c };
            c.ToolTip = tt;
            ToolTipService.SetInitialShowDelay(c, 0);
            ToolTipService.SetShowDuration(c, 60000);
            c.MouseMove += (o, e) =>
            {
                var p = e.GetPosition(c);
                tt.HorizontalOffset = Math.Min(p.X + 12, ChartW - 40); tt.VerticalOffset = height + 4;
                if (h.Count == 0) { tt.Content = "Chưa có dữ liệu"; line.Visibility = Visibility.Hidden; return; }
                double t = t0 + p.X / ChartW * 3600;
                var n = h.OrderBy(x => Math.Abs(x[0] - t)).First();
                double x0 = (n[0] - t0) / 3600 * ChartW;
                line.X1 = line.X2 = Math.Round(x0) + 0.5; line.Visibility = Visibility.Visible;
                var when = new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc).AddSeconds(n[0]).ToLocalTime();
                tt.Content = when.ToString("HH:mm", Inv) + " · CPU " + n[1].ToString("0", Inv) + "% · RAM " + n[2].ToString("0", Inv) + "% · ↓" + Rate(n[3]) + " ↑" + Rate(n[4]);
            };
            c.MouseLeave += delegate { line.Visibility = Visibility.Hidden; };
        }

        UIElement Charts(Server s)
        {
            double now = UnixNow(), t0 = now - 3600, gap = Math.Max(3 * setInterval, 45);
            var h = s.Hist.Where(x => x[0] >= t0).ToList();
            var sp = new StackPanel { Margin = new Thickness(0, 10, 0, 0) };
            sp.Children.Add(ChartHeader("CPU · RAM — 60 phút", new[] { new[] { "CPU", CpuC }, new[] { "RAM", RamC } }));
            sp.Children.Add(Chart(h, t0, 34, new[] { 1, 2 }, new[] { CpuC, RamC }, 100, true, true, gap));
            double peak = h.Count == 0 ? 0 : h.Max(x => Math.Max(x[3], x[4]));
            var net = ChartHeader("Mạng" + (h.Count > 0 ? " · đỉnh " + Rate(peak) : ""), new[] { new[] { "↓ nhận", RxC }, new[] { "↑ gửi", TxC } });
            ((FrameworkElement)net).Margin = new Thickness(0, 7, 0, 3);
            sp.Children.Add(net);
            sp.Children.Add(Chart(h, t0, 26, new[] { 3, 4 }, new[] { RxC, TxC }, Math.Max(peak, 10240), false, false, gap));
            var axis = new DockPanel { Margin = new Thickness(0, 2, 0, 0) };
            var right = T("bây giờ", "#59FFFFFF", 9.5);
            DockPanel.SetDock(right, Dock.Right); axis.Children.Add(right);
            axis.Children.Add(T("-60 phút", "#59FFFFFF", 9.5));
            sp.Children.Add(axis);
            return sp;
        }

        // ---------- manage window: services + containers ----------
        class ManageView
        {
            public Window Win; public string Filter = "all"; public StackPanel Root; public TextBlock Status; public ScrollViewer Scroll;
            public string Key;                                                       // what the rows were built from
            public Dictionary<string, TextBlock> Subs = new Dictionary<string, TextBlock>();   // container status texts, updated in place
        }

        // rows only need rebuilding when this changes (container status text like "Up 3 minutes" is updated in place)
        static string ManageKey(Server s, ManageView mv)
        {
            var sb = new StringBuilder(mv.Filter).Append('|').Append(s.ErrText ?? "").Append('|').Append(s.HasProblem).Append('|').Append(s.Display);
            var st = s.Stat;
            if (st != null)
            {
                sb.Append('|').Append(st.Docker);
                foreach (var v in st.Services) sb.Append("|s:").Append(v.Name).Append('=').Append(v.State);
                foreach (var c in st.Containers) sb.Append("|c:").Append(c.Name).Append('=').Append(c.State);
            }
            return sb.ToString();
        }
        readonly Dictionary<Server, ManageView> manage = new Dictionary<Server, ManageView>();
        // \A ... \z: whole string, no trailing-newline loophole
        static readonly Regex RxCtrName = new Regex(@"\A[A-Za-z0-9][A-Za-z0-9_.-]*\z");
        static readonly Regex RxSvcName = new Regex(@"\A[A-Za-z0-9@._:-]+\z");

        void OpenManage(Server s)
        {
            ManageView mv;
            if (manage.TryGetValue(s, out mv))
            {
                if (mv.Win.WindowState == WindowState.Minimized) mv.Win.WindowState = WindowState.Normal;
                mv.Win.Activate();
                return;
            }
            mv = new ManageView();
            var w = new Window
            {
                Title = "Quản lý " + s.Display + " - " + AppName, Width = 480, SizeToContent = SizeToContent.Height, ResizeMode = ResizeMode.CanMinimize,
                WindowStartupLocation = WindowStartupLocation.CenterScreen, Background = B("#FF262624"), Topmost = true
            };
            mv.Win = w;
            mv.Root = new StackPanel { Margin = new Thickness(18, 14, 18, 16) };
            w.Content = mv.Root;
            w.Closed += delegate { manage.Remove(s); };
            manage[s] = mv;
            BuildManage(s, mv);
            w.Show();
        }

        void RefreshManage(Server s)
        {
            ManageView mv;
            if (!manage.TryGetValue(s, out mv)) return;
            if (mv.Key != ManageKey(s, mv)) { BuildManage(s, mv); return; }
            // same rows: keep the buttons under the pointer, just refresh texts
            string color;
            if (mv.Status != null) { mv.Status.Text = ManageStatusText(s, out color); mv.Status.Foreground = B(color); }
            if (s.Stat != null)
                foreach (var c in s.Stat.Containers)
                {
                    TextBlock tb;
                    if (mv.Subs.TryGetValue(c.Name, out tb) && tb.Text != c.Status) { tb.Text = c.Status ?? ""; tb.ToolTip = c.Status; }
                }
        }

        string ManageStatusText(Server s, out string color)
        {
            color = "#80FFFFFF";
            if (s.ErrText != null) { color = Red; return s.ErrText; }
            if (s.Stat != null) return "Cập nhật " + Ago(s.LastOk) + (s.Checking ? " · đang kiểm tra…" : "");
            return s.Checking ? "Đang kiểm tra…" : "Chưa kiểm tra";
        }

        void UpdateManageStatus()
        {
            foreach (var kv in manage.ToList())
            {
                if (kv.Value.Status == null) continue;
                string color;
                kv.Value.Status.Text = ManageStatusText(kv.Key, out color);
                kv.Value.Status.Foreground = B(color);
            }
        }

        Border MiniBtn(string text, Action act, string tip = null)
        {
            var b = new Border { Background = B("#26FFFFFF"), CornerRadius = new CornerRadius(5), Padding = new Thickness(8, 2, 8, 3), Cursor = Cursors.Hand, Margin = new Thickness(5, 0, 0, 0), VerticalAlignment = VerticalAlignment.Center, ToolTip = tip };
            b.Child = new TextBlock { Text = text, Foreground = Brushes.White, FontSize = 11 };
            HookButton(b, "#45FFFFFF", act, "#26FFFFFF");
            return b;
        }

        UIElement ManageRow(string dot, string name, string sub, bool on, Action restart, Action stopStart, Action log, ManageView mv = null)
        {
            var row = new DockPanel { Margin = new Thickness(0, 7, 0, 0) };
            var btns = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
            btns.Children.Add(MiniBtn("Khởi động lại", restart));
            var ss = MiniBtn(on ? "Dừng" : "Chạy", stopStart);
            ss.MinWidth = 48; ((TextBlock)ss.Child).HorizontalAlignment = HorizontalAlignment.Center;
            btns.Children.Add(ss);
            btns.Children.Add(MiniBtn("Log", log, "Xem 100 dòng log cuối (theo dõi trực tiếp)"));
            DockPanel.SetDock(btns, Dock.Right); row.Children.Add(btns);
            var left = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
            left.Children.Add(Dot(dot));
            var txt = new StackPanel();
            var nm = T(name, "#FFFFFFFF", 12.5, true); nm.ToolTip = name;
            txt.Children.Add(nm);
            var st = T(sub ?? "", "#80FFFFFF", 10.5); st.ToolTip = sub; txt.Children.Add(st);
            if (mv != null) mv.Subs[name] = st;
            left.Children.Add(txt);
            row.Children.Add(left);
            return row;
        }

        static UIElement SectionTitle(string text)
        {
            var t = T(text, "#FFFFFFFF", 13, true);
            t.Margin = new Thickness(0, 14, 0, 0);
            return t;
        }

        void BuildManage(Server s, ManageView mv)
        {
            double off = mv.Scroll != null ? mv.Scroll.VerticalOffset : 0;
            mv.Scroll = null;
            mv.Key = ManageKey(s, mv);
            mv.Subs.Clear();
            var root = mv.Root;
            root.Children.Clear();
            mv.Win.Title = "Quản lý " + s.Display + " - " + AppName;

            var head = new DockPanel();
            var re = SmallBtn("⟳ Kiểm tra lại", delegate { Check(s); });
            re.Margin = new Thickness(8, 0, 0, 0);
            DockPanel.SetDock(re, Dock.Right); head.Children.Add(re);
            var tl = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
            tl.Children.Add(Dot(DotColor(s)));
            tl.Children.Add(T(s.Display, "#FFFFFFFF", 15, true));
            var tg = T(TargetOf(s) + (s.Port != 22 ? ":" + s.Port : ""), "#66FFFFFF", 11.5);
            tg.Margin = new Thickness(8, 2, 0, 0); tg.VerticalAlignment = VerticalAlignment.Center; tg.MaxWidth = 220;
            tl.Children.Add(tg);
            head.Children.Add(tl);
            root.Children.Add(head);
            string color;
            mv.Status = T(ManageStatusText(s, out color), color, 11);
            mv.Status.TextWrapping = TextWrapping.Wrap; mv.Status.Margin = new Thickness(0, 4, 0, 0);
            root.Children.Add(mv.Status);

            var st = s.Stat;
            if (st == null || s.ErrText != null) return;

            if (st.Services.Count > 0)
            {
                root.Children.Add(SectionTitle("Dịch vụ"));
                foreach (var v in st.Services)
                {
                    var sv = v;
                    root.Children.Add(ManageRow(sv.Ok ? Green : Red, sv.Name, string.IsNullOrEmpty(sv.State) ? "không chạy" : sv.State, sv.Ok,
                        delegate { Act(s, "service", "restart", sv.Name, mv.Win); },
                        delegate { Act(s, "service", sv.Ok ? "stop" : "start", sv.Name, mv.Win); },
                        delegate { Act(s, "service", "log", sv.Name, mv.Win); }));
                }
            }

            if (st.Docker == "noperm")
            {
                root.Children.Add(SectionTitle("Docker"));
                var t = T("Không có quyền đọc Docker (thêm user vào nhóm docker)", Yellow, 11.5);
                t.TextWrapping = TextWrapping.Wrap; t.Margin = new Thickness(0, 4, 0, 0);
                root.Children.Add(t);
            }
            else if (st.Docker == "ok")
            {
                int run = st.Containers.Count(x => x.Running), all = st.Containers.Count;
                var hd = new DockPanel { Margin = new Thickness(0, 14, 0, 0) };
                var filters = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
                foreach (var f in new[] { new[] { "all", "Tất cả" }, new[] { "run", "Đang chạy" }, new[] { "stop", "Đã dừng" } })
                {
                    string key = f[0];
                    bool sel = mv.Filter == key;
                    string bg = sel ? "#4DFFFFFF" : "#14FFFFFF";
                    var pill = new Border { Background = B(bg), CornerRadius = new CornerRadius(10), Padding = new Thickness(9, 2, 9, 3), Margin = new Thickness(5, 0, 0, 0), Cursor = Cursors.Hand };
                    pill.Child = new TextBlock { Text = f[1], Foreground = B(sel ? "#FFFFFFFF" : "#A6FFFFFF"), FontSize = 11, FontWeight = sel ? FontWeights.SemiBold : FontWeights.Normal };
                    HookButton(pill, sel ? bg : "#2EFFFFFF", delegate { mv.Filter = key; BuildManage(s, mv); }, bg);
                    filters.Children.Add(pill);
                }
                DockPanel.SetDock(filters, Dock.Right); hd.Children.Add(filters);
                var dt = T("Docker · " + run + "/" + all + " đang chạy", "#FFFFFFFF", 13, true);
                dt.VerticalAlignment = VerticalAlignment.Center;
                hd.Children.Add(dt);
                root.Children.Add(hd);

                var list = new StackPanel();
                var items = st.Containers.Where(x => mv.Filter == "all" || (mv.Filter == "run") == x.Running)
                    .OrderBy(x => x.Running ? 1 : 0).ThenBy(x => x.Name, StringComparer.OrdinalIgnoreCase).ToList();
                foreach (var c in items)
                {
                    var ct = c;
                    list.Children.Add(ManageRow(ct.Running ? Green : Red, ct.Name, ct.Status, ct.Running,
                        delegate { Act(s, "container", "restart", ct.Name, mv.Win); },
                        delegate { Act(s, "container", ct.Running ? "stop" : "start", ct.Name, mv.Win); },
                        delegate { Act(s, "container", "log", ct.Name, mv.Win); }, mv));
                }
                if (items.Count == 0)
                {
                    var none = T(all == 0 ? "Không có container nào." : "Không có container nào ở mục này.", "#80FFFFFF", 11.5);
                    none.Margin = new Thickness(0, 8, 0, 0);
                    list.Children.Add(none);
                }
                var sc = mv.Scroll = new ScrollViewer { Content = list, MaxHeight = Math.Max(200, SystemParameters.WorkArea.Height * 0.6 - 120), VerticalScrollBarVisibility = ScrollBarVisibility.Auto, Margin = new Thickness(0, 2, 0, 0) };
                root.Children.Add(sc);
                if (off > 0) sc.Dispatcher.BeginInvoke(DispatcherPriority.Loaded, new Action(delegate { sc.ScrollToVerticalOffset(off); }));
            }
        }

        bool Confirm(string text, Window owner, bool danger)
        {
            bool res = false;
            var w = new Window
            {
                Title = AppName, SizeToContent = SizeToContent.WidthAndHeight, ResizeMode = ResizeMode.NoResize, WindowStyle = WindowStyle.ToolWindow,
                Background = B("#FF262624"), Topmost = true, ShowInTaskbar = false,
                WindowStartupLocation = owner != null ? WindowStartupLocation.CenterOwner : WindowStartupLocation.CenterScreen
            };
            if (owner != null) w.Owner = owner;
            var root = new StackPanel { Margin = new Thickness(20, 16, 20, 14) };
            var t = T(text, "#FFFFFFFF", 13.5); t.TextWrapping = TextWrapping.Wrap; t.MaxWidth = 360;
            root.Children.Add(t);
            var btns = new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right, Margin = new Thickness(0, 16, 0, 0) };
            var no = Btn("Huỷ", "#30FFFFFF", "#45FFFFFF", delegate { w.Close(); });
            var yes = Btn("Đồng ý", danger ? "#FFDA3633" : "#FF1F6FEB", danger ? "#FFE5484D" : "#FF388BFD", delegate { res = true; w.Close(); });
            yes.Margin = new Thickness(8, 0, 0, 0);
            btns.Children.Add(no); btns.Children.Add(yes);
            root.Children.Add(btns);
            w.Content = root;
            w.KeyDown += (o, e) => { if (e.Key == Key.Escape) w.Close(); else if (e.Key == Key.Enter) { res = true; w.Close(); } };
            w.ShowDialog();
            return res;
        }

        // The command run on the server for an action, always under POSIX sh (the login shell may be fish, zsh, csh…).
        // NAME is validated before (no quotes, spaces or $). No double quotes anywhere: Windows PowerShell 5.1 does not
        // escape them when passing arguments to native programs such as ssh.exe.
        static string ActionCommand(string kind, string action, string name)
        {
            const string Pause = "; echo; printf '%s' 'Nhấn Enter để đóng…'; read _";
            if (kind == "container")
            {
                if (action == "log")
                    return "if docker info >/dev/null 2>&1; then docker logs --tail 100 -f " + name + " 2>&1; else sudo docker logs --tail 100 -f " + name + "; fi";
                string filter = "--filter name=^/" + name.Replace(".", "\\.") + "$ --format '{{.Names}}: {{.Status}}'";
                return "echo '== docker " + action + " " + name + "'; (docker " + action + " " + name + " || sudo docker " + action + " " + name + ")"
                    + " && (docker ps -a " + filter + " 2>/dev/null || sudo docker ps -a " + filter + ")" + Pause;
            }
            if (action == "log")
                return "if [ $(id -u) = 0 ] || id -nG | grep -qw -e adm -e systemd-journal; then journalctl -u " + name + " -n 100 -f --no-pager; else sudo journalctl -u " + name + " -n 100 -f --no-pager; fi";
            return "echo '== systemctl " + action + " " + name + "'; sudo systemctl " + action + " " + name + "; systemctl status " + name + " --no-pager -n 10" + Pause;
        }

        // the .ps1 run in the terminal: ssh -t ... "sh -c '<command>'" (one argument)
        string ActionScript(string ssh, Server s, string kind, string action, string name)
        {
            string remote = "sh -c '" + ActionCommand(kind, action, name).Replace("'", "'\\''") + "'";
            string title = action == "log" ? s.Display + ": Log " + name + " — Ctrl+C để thoát - " + AppName : s.Display + ": " + action + " " + name + " - " + AppName;
            var args = new List<string> { "-t", "-o", "RemoteCommand=none", "-p", s.Port.ToString(Inv) };
            if (PrivKey(s) != "") { args.Add("-i"); args.Add(PrivKey(s)); }
            args.Add(TargetOf(s));
            args.Add(remote);
            return "$Host.UI.RawUI.WindowTitle = " + PsQ(title) + "\r\n"
                + (action == "log" ? "Write-Host '  Log " + name + " (Ctrl+C để thoát)' -ForegroundColor Cyan\r\n" : "")
                + "& " + PsQ(ssh) + " " + string.Join(" ", args.Select(PsQ).ToArray()) + "\r\n";
        }

        // start / stop / restart / log of a container or service: in a terminal with ssh -t (sudo can ask for the password)
        void Act(Server s, string kind, string action, string name, Window owner)
        {
            bool valid = kind == "container" ? RxCtrName.IsMatch(name ?? "") : RxSvcName.IsMatch(name ?? "");
            if (!valid) { MessageBox.Show("Tên không hợp lệ: " + name, AppName); return; }
            string what = (kind == "container" ? "container " : "service ") + name;
            if (action == "stop" || action == "restart")
            {
                string q = (action == "stop" ? "Dừng " : "Khởi động lại ") + what + " trên " + s.Display + "?";
                if (!Confirm(q, owner, action == "stop")) return;
            }
            if (action != "log") s.ActionUntil = DateTime.Now.AddSeconds(45);   // fast re-checks so the windows update
            if (!string.IsNullOrEmpty(Paths.FakeOutput))
            {
                try
                {
                    Directory.CreateDirectory(Paths.DataDir);
                    File.AppendAllText(IOPath.Combine(Paths.DataDir, "actions.log"), action + "|" + s.Id + "|" + kind + "|" + name + "\r\n", new UTF8Encoding(false));
                }
                catch { }
                return;
            }
            string ssh;
            if (!CanSsh(s, out ssh)) return;
            string script = ActionScript(ssh, s, kind, action, name);
            RunInTerminal("act-" + s.Id + "-" + DateTime.Now.Ticks.ToString(Inv), script);
        }

        void UpdateUI()
        {
            if (setCollapsed)
            {
                body.Visibility = Visibility.Collapsed;
                settingsBtn.Visibility = Visibility.Collapsed;
                headerRow.Margin = new Thickness(0);
                card.Padding = new Thickness(14, 8, 12, 8);
                header.Text = "Servers";
                minIcon.Text = "▢";
                rings.Children.Clear();
                foreach (var s in servers)
                {
                    bool has = s.Stat != null;
                    var tip = new StringBuilder(s.Display + (string.IsNullOrWhiteSpace(s.Host) ? "" : " · " + TargetOf(s)));
                    if (has) tip.Append("\nCPU " + Math.Max(0, s.Stat.Cpu).ToString("0", Inv) + "% · RAM " + s.Stat.RamPct.ToString("0", Inv) + "% · Disk " + s.Stat.WorstDisk.ToString("0", Inv) + "%");
                    if (s.ErrText != null) tip.Append("\n" + s.ErrText);
                    foreach (var a in s.Active.Values) if (s.ErrText == null || !a.StartsWith("Mất")) tip.Append("\n" + a);
                    rings.Children.Add(Ring(has ? s.Stat.Value : 0, has, s.HasProblem, ShortName(s), tip.ToString()));
                }
                if (servers.Count == 0) rings.Children.Add(T("chưa có server", "#80FFFFFF", 11));
                rings.Visibility = Visibility.Visible;
                Win.SizeToContent = SizeToContent.WidthAndHeight;
                Win.Width = double.NaN;
            }
            else
            {
                body.Visibility = Visibility.Visible;
                settingsBtn.Visibility = Visibility.Visible;
                headerRow.Margin = new Thickness(0, 0, 0, 10);
                card.Padding = new Thickness(16, 12, 16, 12);
                header.Text = "Server status";
                minIcon.Text = "—";
                rings.Visibility = Visibility.Collapsed;
                Win.SizeToContent = SizeToContent.Height;
                var wa = MonitorWorkArea();
                int cols = GridColumns(wa);
                double width = ExpandedWidth + (cols - 1) * (ChartW + CellGap);

                body.Children.Clear();
                if (servers.Count == 0)
                {
                    var empty = T("Chưa có server nào.", "#A6FFFFFF", 12.5);
                    body.Children.Add(empty);
                    var add = Btn("+ Thêm server", "#FF238636", "#FF2EA043", AddServer);
                    add.CornerRadius = new CornerRadius(14); add.Margin = new Thickness(0, 10, 0, 2);
                    body.Children.Add(add);
                }
                // servers in a grid: row by row, left to right, cards top-aligned
                var grid = new StackPanel();
                for (int i = 0; i < servers.Count; i += cols)
                {
                    if (i > 0) grid.Children.Add(new Border { Height = 1, Background = B("#20FFFFFF"), Margin = new Thickness(0, 12, 0, 10) });
                    var row = new StackPanel { Orientation = Orientation.Horizontal };
                    for (int j = i; j < Math.Min(i + cols, servers.Count); j++)
                        row.Children.Add(new Border { Width = ChartW, VerticalAlignment = VerticalAlignment.Top, Margin = new Thickness(j > i ? CellGap : 0, 0, 0, 0), Child = ServerSection(servers[j]) });
                    grid.Children.Add(row);
                }
                if (servers.Count > 0)
                {
                    // taller than ~88 % of the screen: the server area scrolls (header stays)
                    double maxH = Math.Max(200, wa.Height * 0.88 / setScale - 60);
                    grid.Measure(new Size(width, double.PositiveInfinity));
                    if (grid.DesiredSize.Height > maxH)
                    {
                        var sv = new ScrollViewer { Content = grid, MaxHeight = maxH, VerticalScrollBarVisibility = ScrollBarVisibility.Auto, HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled, Margin = new Thickness(0, 0, -12, 0) };
                        sv.Resources.Add(typeof(System.Windows.Controls.Primitives.ScrollBar), ThinScrollBar());
                        body.Children.Add(sv);
                    }
                    else body.Children.Add(grid);
                }
                Win.Width = width * setScale;
            }
            reloadBtn.Opacity = servers.Any(x => x.Checking) ? 0.5 : 1;
            UpdateTray();
            RefreshSettingsStatus();
            if (updater != null) updater.RefreshUi();
        }

        WidgetUpdate.Updater updater;
        bool updateBalloon;   // the last tray balloon was the update notice

        // ---------- system tray (notification area) ----------
        System.Windows.Forms.NotifyIcon tray;
        System.Windows.Forms.ToolStripMenuItem tmShow;
        IntPtr trayHandle = IntPtr.Zero;
        string trayKey;

        [System.Runtime.InteropServices.DllImport("user32.dll")]
        static extern bool DestroyIcon(IntPtr handle);

        public void ShowWidget()
        {
            Win.Show();
            if (Win.WindowState == WindowState.Minimized) Win.WindowState = WindowState.Normal;
            Win.Activate();
            Win.Topmost = true;          // bring it to the front even when "always on top" is off
            Win.Topmost = setTopmost;
        }

        void Quit()
        {
            DisposeTray();
            Win.Close();
        }

        void DisposeTray()
        {
            if (tray == null) return;
            tray.Visible = false;
            tray.Dispose();
            tray = null;
            if (trayHandle != IntPtr.Zero) { DestroyIcon(trayHandle); trayHandle = IntPtr.Zero; }
        }

        void BuildTray()
        {
            var m = new System.Windows.Forms.ContextMenuStrip
            {
                Renderer = new System.Windows.Forms.ToolStripProfessionalRenderer(new DarkMenuColors()),
                ShowImageMargin = false, BackColor = System.Drawing.Color.FromArgb(38, 38, 36),
                ForeColor = System.Drawing.Color.White, Font = new System.Drawing.Font("Segoe UI", 9.5f)
            };
            tmShow = new System.Windows.Forms.ToolStripMenuItem("Ẩn widget");
            tmShow.Font = new System.Drawing.Font(m.Font, System.Drawing.FontStyle.Bold);
            tmShow.Click += delegate { if (Win.IsVisible) Win.Hide(); else ShowWidget(); };
            m.Items.Add(tmShow);
            m.Items.Add(new System.Windows.Forms.ToolStripSeparator());
            m.Items.Add("Kiểm tra lại ngay", null, delegate { CheckAll(); });
            m.Items.Add("Cài đặt server…", null, delegate { OpenSettings(); });
            m.Items.Add(new System.Windows.Forms.ToolStripSeparator());
            m.Items.Add("Thoát", null, delegate { Quit(); });
            updater.AddToTrayMenu(m);
            foreach (System.Windows.Forms.ToolStripItem it in m.Items) { it.ForeColor = System.Drawing.Color.White; it.Padding = new System.Windows.Forms.Padding(4, 3, 12, 3); }
            m.Opening += delegate { tmShow.Text = Win.IsVisible ? "Ẩn widget" : "Hiện widget"; };

            tray = new System.Windows.Forms.NotifyIcon { ContextMenuStrip = m, Text = AppName };
            // left click opens the same menu (right click does it by itself)
            tray.MouseUp += (s, e) =>
            {
                if (e.Button != System.Windows.Forms.MouseButtons.Left) return;
                var mi = typeof(System.Windows.Forms.NotifyIcon).GetMethod("ShowContextMenu", BindingFlags.Instance | BindingFlags.NonPublic);
                if (mi != null) mi.Invoke(tray, null);
            };
            tray.BalloonTipClicked += delegate { if (updateBalloon) updater.ShowDialog(); else ShowWidget(); };
            UpdateTray();
            tray.Visible = true;
        }

        // the tray icon is the ring of the worst server
        void UpdateTray()
        {
            if (tray == null) return;
            double value = 0; bool any = false, problem = false;
            var tip = new StringBuilder("Server Monitor");
            foreach (var s in servers)
            {
                bool has = s.Stat != null;
                bool p = s.HasProblem;
                double v = has ? s.Stat.Value : 0;
                if (p) problem = true;
                if (has) { value = any ? Math.Max(value, v) : v; any = true; }
                string state = s.ErrText != null ? "lỗi" : has ? v.ToString("0", Inv) + "%" + (p ? " !" : "") : "–";
                tip.Append("\n" + ShortName(s) + ": " + state);
            }
            if (servers.Count == 0) tip.Append("\nChưa có server");
            string text = tip.ToString();
            if (text.Length > 63) text = text.Substring(0, 62) + "…";   // NotifyIcon limit
            tray.Text = text;

            int size = Math.Max(16, System.Windows.Forms.SystemInformation.SmallIconSize.Width);
            int thr = Math.Min(setCpu, Math.Min(setRam, setDisk));
            string key = size + "|" + (problem ? "!" : any ? Math.Round(value).ToString(Inv) : "-") + "|" + thr;
            if (key == trayKey) return;
            trayKey = key;
            using (var bmp = new System.Drawing.Bitmap(size, size))
            {
                using (var g = System.Drawing.Graphics.FromImage(bmp))
                {
                    g.SmoothingMode = System.Drawing.Drawing2D.SmoothingMode.AntiAlias;
                    g.TextRenderingHint = System.Drawing.Text.TextRenderingHint.AntiAliasGridFit;
                    g.Clear(System.Drawing.Color.Transparent);
                    float pw = Math.Max(1.6f, size * 0.13f), r = (size - pw) / 2f - 0.5f, c = size / 2f;
                    using (var bg = new System.Drawing.SolidBrush(System.Drawing.Color.FromArgb(240, 38, 38, 36)))
                        g.FillEllipse(bg, 0, 0, size, size);
                    using (var track = new System.Drawing.Pen(System.Drawing.Color.FromArgb(80, 255, 255, 255), pw))
                        g.DrawEllipse(track, c - r, c - r, 2 * r, 2 * r);
                    double p = problem ? 100 : Math.Max(0, Math.Min(100, value));
                    var red = System.Drawing.Color.FromArgb(229, 72, 77);
                    if (problem || (any && p > 0))
                    {
                        var col = problem || p >= thr ? red
                                : p >= Math.Min(75, thr) ? System.Drawing.Color.FromArgb(242, 184, 75) : System.Drawing.Color.FromArgb(74, 143, 231);
                        using (var arc = new System.Drawing.Pen(col, pw))
                        {
                            arc.StartCap = arc.EndCap = System.Drawing.Drawing2D.LineCap.Round;
                            if (p >= 99.9) g.DrawEllipse(arc, c - r, c - r, 2 * r, 2 * r);
                            else g.DrawArc(arc, c - r, c - r, 2 * r, 2 * r, -90, (float)(p * 3.6));
                        }
                    }
                    string t = problem ? "!" : any ? Math.Round(value).ToString(Inv) : "–";
                    float fs = size * (problem ? 0.62f : t.Length >= 3 ? 0.34f : 0.46f);
                    using (var font = new System.Drawing.Font("Segoe UI", fs, System.Drawing.FontStyle.Bold, System.Drawing.GraphicsUnit.Pixel))
                    using (var sf = new System.Drawing.StringFormat { Alignment = System.Drawing.StringAlignment.Center, LineAlignment = System.Drawing.StringAlignment.Center })
                        g.DrawString(t, font, System.Drawing.Brushes.White, new System.Drawing.RectangleF(0, 0.5f, size, size), sf);
                }
                IntPtr h = bmp.GetHicon();
                var old = trayHandle;
                tray.Icon = System.Drawing.Icon.FromHandle(h);
                trayHandle = h;
                if (old != IntPtr.Zero) DestroyIcon(old);
            }
        }
    }
}
