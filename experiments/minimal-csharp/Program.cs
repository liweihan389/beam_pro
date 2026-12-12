using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.IO.MemoryMappedFiles;
using System.Linq;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Threading;
using System.Web.Script.Serialization;
using Spiricon.Automation;

namespace MinimalCcdProbe
{
    // This experiment deliberately has no dependency on the production bridge or UI.
    internal static class Program
    {
        internal static readonly JavaScriptSerializer Json = new JavaScriptSerializer { MaxJsonLength = Int32.MaxValue };
        internal static void Save(string path, object value) => File.WriteAllText(path, Json.Serialize(value));
        internal static double Ms(long ticks) => ticks * 1000.0 / Stopwatch.Frequency;
        public static int Main(string[] args)
        {
            try {
                var options = Options.Parse(args);
                AppDomain.CurrentDomain.AssemblyResolve += (sender, request) => {
                    string file = Path.Combine(options.Vendor, new AssemblyName(request.Name).Name + ".dll");
                    return File.Exists(file) ? Assembly.LoadFrom(file) : null;
                };
                return Run(options);
            } catch (Exception error) { Console.Error.WriteLine(error); return 1; }
        }
        [MethodImpl(MethodImplOptions.NoInlining)]
        private static int Run(Options options)
        {
            if (options.SelfTest) return Checks.Run();
            Directory.CreateDirectory(options.Output);
            using (var probe = new Probe(options)) return probe.Run();
        }
    }

    internal sealed class Options
    {
        internal string Vendor = @"C:\Program Files\Spiricon\BeamMic";
        internal string Source = "", Instance = "BeamicIsolatedProbe";
        internal string Output = "", Python = "", Receiver = "", Setup = "", Label = "unlabeled", Modes = "";
        internal double Seconds = 20, Warmup = 3;
        internal int Repeats = 2;
        internal bool List, SelfTest, Session, ShowGui;
        internal static Options Parse(string[] args)
        {
            var result = new Options();
            for (int i = 0; i < args.Length; i++) {
                string key = args[i];
                if (key == "--list") { result.List = true; continue; }
                if (key == "--self-test") { result.SelfTest = true; continue; }
                if (key == "--session") { result.Session = true; continue; }
                if (key == "--show-gui") { result.ShowGui = true; continue; }
                if (++i == args.Length) throw new ArgumentException("Missing value: " + key);
                string value = args[i];
                switch (key) {
                    case "--source": result.Source = value; break;
                    case "--instance": result.Instance = value; break;
                    case "--vendor": result.Vendor = value; break;
                    case "--output": result.Output = value; break;
                    case "--python": result.Python = value; break;
                    case "--receiver": result.Receiver = value; break;
                    case "--setup": result.Setup = value; break;
                    case "--label": result.Label = value; break;
                    case "--modes": result.Modes = value; break;
                    case "--seconds": result.Seconds = Double.Parse(value, CultureInfo.InvariantCulture); break;
                    case "--warmup": result.Warmup = Double.Parse(value, CultureInfo.InvariantCulture); break;
                    case "--repeats": result.Repeats = Int32.Parse(value); break;
                    default: throw new ArgumentException("Unknown argument: " + key);
                }
            }
            if (!result.SelfTest && String.IsNullOrEmpty(result.Output)) throw new ArgumentException("--output is required");
            if (!result.List && !result.SelfTest && String.IsNullOrEmpty(result.Source)) throw new ArgumentException("--source must name an exact available camera");
            if (Double.IsNaN(result.Seconds) || Double.IsInfinity(result.Seconds) || result.Seconds < 1 || result.Seconds > 120
                || Double.IsNaN(result.Warmup) || Double.IsInfinity(result.Warmup) || result.Warmup < 0 || result.Warmup > 30
                || result.Repeats < 1 || result.Repeats > 5) throw new ArgumentException("Invalid test duration or repeats");
            return result;
        }
    }

    internal struct Sample
    {
        public long Started, Finished;
        public double Getter, Copy, Convert, Map, Pipe, Total;
        public int Length;
    }
    internal sealed class Phase
    {
        internal string Mode;
        internal int Round;
        internal long Begin, End, Events, Busy, Errors, Completed;
        internal string Error;
        internal Sample[] Samples = new Sample[30000];
        internal int Count;
    }
    internal static class Stats
    {
        internal static object Summary(IEnumerable<double> source) {
            double[] values = source.OrderBy(v => v).ToArray();
            if (values.Length == 0) return null;
            return new { count = values.Length, p50 = Percentile(values, .5), p95 = Percentile(values, .95), p99 = Percentile(values, .99), maximum = values[values.Length - 1] };
        }
        internal static double Percentile(double[] sorted, double q) {
            double index = (sorted.Length - 1) * q;
            int first = (int)index, last = (int)Math.Ceiling(index);
            return sorted[first] + (sorted[last] - sorted[first]) * (index - first);
        }
    }

    internal sealed class Probe : IDisposable
    {
        private readonly Options options;
        private AutomatedBeamMic app;
        private IAFrame frame;
        private AutomationFrameEvents events;
        private volatile Phase phase;
        private int busy, width, height;
        private long sequence;
        private double originalExposure;
        private bool originalAutoX, ownsExposure;
        private string originalSource;
        private Mapping mapping;
        private PythonSink sink;
        private readonly List<object> results = new List<object>();
        private readonly Dictionary<string, object> context = new Dictionary<string, object>();
        private Dictionary<EGBDesignator, double> expectedSettings;
        private Dictionary<EGBDesignator, double> originalSettings;
        private string originalSetup;
        private int originalWidth, originalHeight;
        private string currentLabel;
        private string processingSignature;
        internal Probe(Options options) { this.options = options; }
        internal int Run()
        {
            var startup = Stopwatch.StartNew();
            app = new AutomatedBeamMic(options.Instance, options.ShowGui);
            context["instance_startup_ms"] = startup.Elapsed.TotalMilliseconds;
            string[] sources = app.DataSource.DataSourceList;
            context["available_sources"] = sources;
            context["source_before_selection"] = app.DataSource.DataSource;
            context["vendor_gui"] = options.ShowGui;
            context["automation_version"] = typeof(IAFrame).Assembly.GetName().Version.ToString();
            context["beammic_version"] = typeof(AutomatedBeamMic).Assembly.GetName().Version.ToString();
            context["hardware_new_frame_identity_verified"] = false;
            context["stopwatch_frequency"] = Stopwatch.Frequency;
            context["status"] = "running";
            context["notice"] = "Event notifications and successful array deliveries are software rates, not verified hardware exposure IDs. No beam fit or image file is produced.";
            Program.Save(Path.Combine(options.Output, "context.json"), context);
            if (options.List) { Console.WriteLine(Program.Json.Serialize(context)); return 0; }
            if (!sources.Contains(options.Source, StringComparer.Ordinal)) throw new InvalidOperationException("Requested camera unavailable: " + options.Source + "; available: " + String.Join(", ", sources));
            if (!String.IsNullOrEmpty(app.DataSource.DataSource) && app.DataSource.DataSource != options.Source)
                throw new InvalidOperationException("Named experiment instance already owns a different camera");
            app.DataSource.Stop();
            app.DataSource.DataSource = options.Source;
            if (app.DataSource.DataSource != options.Source) throw new InvalidOperationException("Camera selection readback failed");
            originalSource = options.Source;
            originalExposure = app.EGB.Get(EGBDesignator.EXPOSURE);
            originalAutoX = app.Calibration.AutoXIsEnabled;
            originalSettings = Enum.GetValues(typeof(EGBDesignator)).Cast<EGBDesignator>().ToDictionary(item => item, item => app.EGB.Get(item));
            originalSettings[EGBDesignator.EXPOSURE] = originalExposure;
            context["egb_original_native_values"] = originalSettings.ToDictionary(item => item.Key.ToString(), item => item.Value);
            originalWidth = app.ResultsPriorityFrame.Width; originalHeight = app.ResultsPriorityFrame.Height;
            context["processing_original"] = ReadProcessing();
            if (options.Session || !String.IsNullOrEmpty(options.Setup)) {
                originalSetup = Path.Combine(options.Output, "original.bgSetup");
                if (app.SaveLoadSetup.SaveSetup(originalSetup) != ASaveLoadStatus.SUCCESS || !File.Exists(originalSetup))
                    throw new InvalidOperationException("Could not save original vendor setup");
                context["original_setup"] = originalSetup;
            }
            if (!String.IsNullOrEmpty(options.Setup)) {
                if (!File.Exists(options.Setup) || app.SaveLoadSetup.LoadSetup(Path.GetFullPath(options.Setup)) != ASaveLoadStatus.SUCCESS)
                    throw new InvalidOperationException("Could not load requested vendor setup");
                if (app.DataSource.DataSource != originalSource) throw new InvalidOperationException("Setup selected a different source");
            }
            context["source"] = originalSource;
            context["original_exposure_native"] = originalExposure;
            context["exposure_units"] = app.EGB.Units(EGBDesignator.EXPOSURE);
            context["original_auto_x"] = originalAutoX;
            ownsExposure = true;
            app.Calibration.DisableAutoX();
            if (app.Calibration.AutoXIsEnabled) throw new InvalidOperationException("AutoX disable readback failed");
            double minimum = app.EGB.RangeMin(EGBDesignator.EXPOSURE);
            if (Double.IsNaN(minimum) || Double.IsInfinity(minimum) || minimum <= 0
                || Double.IsNaN(originalExposure) || Double.IsInfinity(originalExposure))
                throw new InvalidOperationException("Exposure range or initial setting is invalid");
            app.EGB.Set(EGBDesignator.EXPOSURE, minimum);
            double setting = app.EGB.Get(EGBDesignator.EXPOSURE);
            if (Double.IsNaN(setting) || Double.IsInfinity(setting) || Math.Abs(setting - minimum) > Math.Max(1e-9, Math.Abs(minimum) * .005))
                throw new InvalidOperationException("Minimum exposure readback failed");
            context["exposure_setting_native"] = setting;
            context["auto_x_during_test"] = app.Calibration.AutoXIsEnabled;
            context["other_camera_settings_changed"] = false;
            context["egb_before"] = ReadEgb();
            expectedSettings = Enum.GetValues(typeof(EGBDesignator)).Cast<EGBDesignator>().ToDictionary(item => item, item => app.EGB.Get(item));
            processingSignature = Program.Json.Serialize(ReadProcessing());
            context["processing_fixed"] = ReadProcessing();
            frame = app.ResultsPriorityFrame;
            events = new AutomationFrameEvents(frame);
            events.OnNewFrame += OnFrame;
            // Establish dimensions before the timed experiment; no array getter here.
            var initial = new Phase { Mode = "events", Begin = 0, End = Int64.MaxValue };
            phase = initial;
            app.DataSource.Start();
            var wait = Stopwatch.StartNew();
            while (Interlocked.Read(ref initial.Events) < 3 && wait.Elapsed.TotalSeconds < 30) Thread.Sleep(20);
            phase = null; Drain();
            if (initial.Events < 3) throw new InvalidOperationException("Fewer than three new-frame events within 30 seconds");
            width = frame.Width; height = frame.Height;
            if ((originalWidth <= 0 || originalHeight <= 0) && String.IsNullOrEmpty(options.Setup)) { originalWidth = width; originalHeight = height; }
            if (width <= 0 || height <= 0 || (long)width * height > 50000000) throw new InvalidOperationException("Invalid dimensions");
            context["width"] = width; context["height"] = height;
            context["raw_array_bytes"] = (long)width * height * 4;
            context["double_array_bytes"] = (long)width * height * 8;
            context["original_width"] = originalWidth; context["original_height"] = originalHeight;
            context["baseline_calibrated_at_start"] = frame.IsBaselineCalibrated;
            context["conversion_semantics"] = "raw_copy_cast converts int32 values to exact doubles for cost isolation only; it does not claim vendor normalized DoubleData units. double_get/double_copy use actual vendor DoubleData.";
            Program.Save(Path.Combine(options.Output, "context.json"), context);
            currentLabel = options.Label;
            if (options.Session) return SessionLoop();
            string[] middle = { "raw_get", "raw_copy", "double_get", "double_copy", "raw_copy_cast", "raw_copy_cast_shm", "raw_copy_cast_shm_python" };
            if (!String.IsNullOrEmpty(options.Modes)) middle = ValidateModes(options.Modes);
            for (int round = 1; round <= options.Repeats; round++) {
                var order = round % 2 == 1 ? middle : middle.Reverse().ToArray();
                Measure("events", round);
                foreach (string mode in order) {
                    if (mode.EndsWith("_python") && String.IsNullOrEmpty(options.Python)) continue;
                    Measure(mode, round);
                }
                Measure("events", round);
            }
            phase = null; Drain();
            app.DataSource.Stop();
            context["source_after"] = app.DataSource.DataSource;
            context["exposure_after_native"] = app.EGB.Get(EGBDesignator.EXPOSURE);
            context["auto_x_after"] = app.Calibration.AutoXIsEnabled;
            context["egb_after"] = ReadEgb();
            context["settings_stable_at_end"] = (string)context["source_after"] == originalSource
                && Math.Abs((double)context["exposure_after_native"] - setting) <= Math.Max(1e-9, Math.Abs(setting) * .005)
                && !(bool)context["auto_x_after"];
            CheckSettings();
            context["status"] = "complete";
            SaveResults();
            Console.WriteLine("COMPLETE " + options.Output);
            return 0;
        }
        private void SaveResults() => Program.Save(Path.Combine(options.Output, "results.json"), new { context, stages = results });
        private object ReadProcessing() => new {
            blooming_enabled = app.BloomingCorrection.Enabled,
            blooming_wavelength_nm = app.BloomingCorrection.Wavelength,
            blooming_available = app.BloomingCorrection.CorrectionIsAvailable,
            averaging = app.Processor.Averaging, summing = app.Processor.Summing,
            ultracal_subtraction = app.Processor.UltracalSubtractionOn
        };
        private string[] ValidateModes(string value) {
            var allowed = new[] { "events", "raw_get", "raw_copy", "double_get", "double_copy", "raw_copy_cast", "raw_copy_cast_shm", "raw_copy_cast_shm_python", "raw_shm", "raw_shm_python" };
            var result = value.Split(',');
            if (result.Any(item => !allowed.Contains(item))) throw new ArgumentException("Unknown stage mode");
            return result;
        }
        private object RefreshDimensions() {
            phase = null; Drain(); app.DataSource.Stop();
            var watch = Stopwatch.StartNew();
            var setup = new Phase { Mode = "events", Begin = 0, End = Int64.MaxValue };
            phase = setup; app.DataSource.Start();
            while (Interlocked.Read(ref setup.Events) < 3 && watch.Elapsed.TotalSeconds < 30) Thread.Sleep(10);
            phase = null; Drain();
            if (setup.Events < 3) throw new TimeoutException("Fewer than three frame events after format switch");
            width = frame.Width; height = frame.Height;
            if (width <= 0 || height <= 0 || (long)width * height > 50000000) throw new InvalidOperationException("Invalid new dimensions");
            return new { width, height, original_bpp = frame.OriginalBpp, raw_bytes = (long)width * height * 4, first_three_events_ms = watch.Elapsed.TotalMilliseconds, processing = ReadProcessing(), egb = ReadEgb() };
        }
        private int SessionLoop() {
            phase = null; Drain(); app.DataSource.Stop();
            context["status"] = "session_ready";
            SaveResults();
            Program.Save(Path.Combine(options.Output, "session-ready.json"), new { context, width, height });
            long last = -1;
            int commandErrors = 0;
            while (true) {
                string commandPath = Path.Combine(options.Output, "command.json");
                if (!File.Exists(commandPath)) { Thread.Sleep(100); continue; }
                Dictionary<string, object> command;
                try { command = Program.Json.Deserialize<Dictionary<string, object>>(File.ReadAllText(commandPath)); }
                catch (IOException) { Thread.Sleep(100); continue; }
                catch (ArgumentException) { Thread.Sleep(100); continue; }
                long id = Convert.ToInt64(command["id"]);
                if (id == last) { Thread.Sleep(100); continue; }
                last = id;
                string method = Convert.ToString(command["method"]);
                try {
                    object reply;
                    if (method == "pause") { phase = null; Drain(); app.DataSource.Stop(); reply = new { paused = true }; }
                    else if (method == "status") reply = new { source = app.DataSource.DataSource, sources = app.DataSource.DataSourceList, width = frame.Width, height = frame.Height, original_bpp = frame.OriginalBpp, egb = ReadEgb(), auto_x = app.Calibration.AutoXIsEnabled, processing = ReadProcessing() };
                    else if (method == "refresh") reply = RefreshDimensions();
                    else if (method == "fix_settings") {
                        phase = null; Drain(); app.DataSource.Stop(); app.Calibration.DisableAutoX();
                        foreach (var item in expectedSettings) app.EGB.Set(item.Key, item.Value);
                        CheckSettings(); reply = new { fixed_settings = ReadEgb(), processing = ReadProcessing() };
                    }
                    else if (method == "save_setup") {
                        phase = null; Drain(); app.DataSource.Stop();
                        string name = Convert.ToString(command["name"]);
                        if (name != Path.GetFileName(name) || !name.EndsWith(".bgSetup")) throw new ArgumentException("A local setup filename is required");
                        string path = Path.Combine(options.Output, name);
                        var status = app.SaveLoadSetup.SaveSetup(path);
                        if (status != ASaveLoadStatus.SUCCESS) throw new InvalidOperationException("SaveSetup: " + status);
                        reply = new { path, status = status.ToString() };
                    }
                    else if (method == "load_setup") {
                        phase = null; Drain(); app.DataSource.Stop();
                        string name = Convert.ToString(command["name"]);
                        if (name != Path.GetFileName(name)) throw new ArgumentException("A local setup filename is required");
                        string path = Path.Combine(options.Output, name);
                        var watch = Stopwatch.StartNew();
                        if (!app.DataSource.DataSourceList.Contains(originalSource, StringComparer.Ordinal)) throw new InvalidOperationException("Original camera disconnected; refusing setup switch");
                        if (!File.Exists(path) || app.SaveLoadSetup.LoadSetup(path) != ASaveLoadStatus.SUCCESS) throw new InvalidOperationException("LoadSetup failed");
                        if (app.DataSource.DataSource != originalSource) throw new InvalidOperationException("Setup changed the selected camera; refusing acquisition");
                        app.Calibration.DisableAutoX();
                        foreach (var item in expectedSettings) app.EGB.Set(item.Key, item.Value);
                        CheckSettings(); var frameReady = RefreshDimensions();
                        reply = new { elapsed_ms = watch.Elapsed.TotalMilliseconds, frame_ready = frameReady };
                    }
                    else if (method == "benchmark") {
                        currentLabel = Convert.ToString(command["label"]);
                        object format = RefreshDimensions();
                        CheckSettings();
                        context["active_format"] = format;
                        foreach (string mode in ValidateModes(Convert.ToString(command["modes"]))) Measure(mode, 1);
                        phase = null; Drain(); app.DataSource.Stop();
                        reply = new { label = currentLabel, format, completed = true };
                    }
                    else if (method == "quit") {
                        try { CheckSettings(); context["settings_stable_at_end"] = true; }
                        catch (Exception error) { context["settings_stable_at_end"] = false; context["final_settings_error"] = error.GetBaseException().Message; }
                        context["command_errors"] = commandErrors;
                        context["status"] = commandErrors == 0 && (bool)context["settings_stable_at_end"] ? "session_complete" : "session_failed";
                        SaveResults();
                        Program.Save(Path.Combine(options.Output, "reply-" + id + ".json"), new { ok = true, quitting = true }); return 0;
                    }
                    else throw new ArgumentException("Unknown session command");
                    Program.Save(Path.Combine(options.Output, "reply-" + id + ".json"), new { ok = true, result = reply });
                } catch (Exception error) {
                    context["command_errors"] = ++commandErrors;
                    SaveResults();
                    Program.Save(Path.Combine(options.Output, "reply-" + id + ".json"), new { ok = false, error = error.GetBaseException().Message });
                }
            }
        }
        private Dictionary<string, object> ReadEgb() {
            var result = new Dictionary<string, object>();
            foreach (EGBDesignator item in Enum.GetValues(typeof(EGBDesignator))) {
                try { result[item.ToString()] = new { value = app.EGB.Get(item), units = app.EGB.Units(item) }; }
                catch (Exception error) { result[item.ToString()] = new { unavailable = error.GetBaseException().Message }; }
            }
            return result;
        }
        private object CheckSettings() {
            var current = Enum.GetValues(typeof(EGBDesignator)).Cast<EGBDesignator>().ToDictionary(item => item, item => app.EGB.Get(item));
            bool stable = app.DataSource.DataSource == originalSource && !app.Calibration.AutoXIsEnabled
                && Program.Json.Serialize(ReadProcessing()) == processingSignature
                && current.All(item => !Double.IsNaN(item.Value) && !Double.IsInfinity(item.Value)
                    && Math.Abs(item.Value - expectedSettings[item.Key]) <= Math.Max(1e-6, Math.Abs(expectedSettings[item.Key]) * 1e-6));
            if (!stable) {
                context["status"] = "failed_settings_changed";
                context["settings_stable_at_end"] = false;
                SaveResults();
                throw new InvalidOperationException("Camera source, AutoX or EGB settings changed during the isolation test; results are not a controlled comparison");
            }
            return ReadEgb();
        }
        private void Drain() {
            var wait = Stopwatch.StartNew();
            while (Volatile.Read(ref busy) != 0 && wait.Elapsed.TotalSeconds < 15) Thread.Sleep(1);
            if (Volatile.Read(ref busy) != 0) throw new TimeoutException("Callback did not drain; no resources disposed underneath it");
        }
        private void Measure(string mode, int round)
        {
            phase = null; Drain();
            object settingsBefore = CheckSettings();
            if (mode.Contains("_shm")) mapping = new Mapping(checked(width * height * (mode.StartsWith("raw_shm") ? 4 : 8)));
            if (mode.EndsWith("_python")) sink = new PythonSink(options, mapping, width, height, mode.StartsWith("raw_shm"));
            var p = new Phase { Mode = mode, Round = round };
            p.Begin = Stopwatch.GetTimestamp() + (long)(options.Warmup * Stopwatch.Frequency);
            p.End = p.Begin + (long)(options.Seconds * Stopwatch.Frequency);
            Console.WriteLine("START round=" + round + " mode=" + mode);
            int[] gcStart = Enumerable.Range(0, 3).Select(GC.CollectionCount).ToArray();
            phase = p;
            while (Stopwatch.GetTimestamp() < p.End) Thread.Sleep(20);
            phase = null; Drain();
            object settingsAfter = CheckSettings();
            object python = null;
            if (sink != null) { python = sink.Finish(p.Begin, p.End); sink.Dispose(); sink = null; }
            mapping?.Dispose(); mapping = null;
            Sample[] samples = p.Samples.Take(p.Count).ToArray();
            Sample[] finished = samples.Where(s => s.Finished <= p.End).ToArray();
            var result = new {
                mode, round, label = currentLabel, width, height, warmup_seconds = options.Warmup, measure_seconds = options.Seconds,
                settings_before = settingsBefore, settings_after = settingsAfter, settings_unchanged = true,
                event_notifications = p.Events, event_fps = p.Events / options.Seconds,
                successful_callbacks = finished.Length, completed_fps = finished.Length / options.Seconds,
                busy_skipped = p.Busy, errors = p.Errors, first_error = p.Error,
                gc_collections_including_warmup = Enumerable.Range(0, 3).Select(i => GC.CollectionCount(i) - gcStart[i]).ToArray(),
                getter_ms = Stats.Summary(samples.Select(s => s.Getter)),
                owned_copy_ms = Stats.Summary(samples.Select(s => s.Copy)),
                conversion_ms = Stats.Summary(samples.Select(s => s.Convert)),
                mapped_write_ms = Stats.Summary(samples.Select(s => s.Map)),
                pipe_write_ms = Stats.Summary(samples.Select(s => s.Pipe)),
                callback_ms = Stats.Summary(samples.Select(s => s.Total)),
                sample_count = samples.Length, expected_elements = width * height,
                observed_lengths = samples.Select(s => s.Length).Distinct().ToArray(), python
            };
            results.Add(result);
            Program.Save(Path.Combine(options.Output, "samples-" + round + "-" + results.Count + "-" + mode + ".json"), samples);
            SaveResults();
            Console.WriteLine("DONE " + Program.Json.Serialize(result));
            if (p.Errors > 0) throw new InvalidOperationException("Stage failed: " + p.Error);
        }
        private void OnFrame()
        {
            long started = Stopwatch.GetTimestamp();
            Phase p = phase;
            if (p == null || started >= p.End) return;
            bool timed = started >= p.Begin;
            if (timed) Interlocked.Increment(ref p.Events);
            if (Interlocked.CompareExchange(ref busy, 1, 0) != 0) {
                if (timed) Interlocked.Increment(ref p.Busy);
                return;
            }
            try {
                var s = new Sample { Started = started };
                if (p.Mode != "events") {
                    long step = Stopwatch.GetTimestamp();
                    bool vendorDouble = p.Mode.StartsWith("double_");
                    // Exactly one whole-array SDK getter per callback, no reflection.
                    Array pixels = vendorDouble ? (Array)frame.DoubleData : frame.FrameData;
                    long after = Stopwatch.GetTimestamp(); s.Getter = Program.Ms(after - step);
                    if (pixels == null || pixels.Length != width * height) throw new InvalidOperationException("Unexpected array length");
                    s.Length = pixels.Length;
                    if (p.Mode != "raw_get" && p.Mode != "double_get" && !p.Mode.StartsWith("raw_shm")) {
                        step = Stopwatch.GetTimestamp(); pixels = (Array)pixels.Clone();
                        after = Stopwatch.GetTimestamp(); s.Copy = Program.Ms(after - step);
                    }
                    if (p.Mode.StartsWith("raw_copy_cast")) {
                        step = Stopwatch.GetTimestamp();
                        var raw = (int[])pixels;
                        var converted = new double[raw.Length];
                        for (int i = 0; i < raw.Length; i++) converted[i] = raw[i];
                        pixels = converted;
                        after = Stopwatch.GetTimestamp(); s.Convert = Program.Ms(after - step);
                    }
                    if (mapping != null) {
                        step = Stopwatch.GetTimestamp();
                        long id = Interlocked.Add(ref sequence, 2);
                        long offset = mapping.Write(pixels, id);
                        after = Stopwatch.GetTimestamp(); s.Map = Program.Ms(after - step);
                        if (sink != null) {
                            step = Stopwatch.GetTimestamp();
                            if (pixels is double[] values)
                                sink.Offer(id, offset, values[0], values[values.Length / 2], values[values.Length - 1], started);
                            else {
                                var integers = (int[])pixels;
                                sink.Offer(id, offset, integers[0], integers[integers.Length / 2], integers[integers.Length - 1], started);
                            }
                            after = Stopwatch.GetTimestamp(); s.Pipe = Program.Ms(after - step);
                        }
                    }
                    GC.KeepAlive(pixels);
                }
                s.Finished = Stopwatch.GetTimestamp(); s.Total = Program.Ms(s.Finished - started);
                if (timed) {
                    if (p.Count >= p.Samples.Length) throw new InvalidOperationException("Timing buffer full");
                    p.Samples[p.Count++] = s;
                    Interlocked.Increment(ref p.Completed);
                }
            } catch (Exception error) {
                if (timed) { Interlocked.Increment(ref p.Errors); p.Error = error.GetBaseException().Message; }
            } finally { Volatile.Write(ref busy, 0); }
        }
        public void Dispose()
        {
            phase = null; Drain();
            sink?.Dispose(); mapping?.Dispose();
            if (app == null) return;
            try {
                app.DataSource.Stop();
                bool originalCameraAvailable = app.DataSource.DataSourceList.Contains(originalSource, StringComparer.Ordinal)
                    && app.DataSource.DataSource == originalSource;
                context["original_camera_available_at_restore"] = originalCameraAvailable;
                if (!originalCameraAvailable) {
                    context["restored"] = false;
                    context["restore_failure"] = "Original camera disconnected or selection changed; saved setup was not applied to a different camera";
                }
                if (originalCameraAvailable && !String.IsNullOrEmpty(originalSetup) && File.Exists(originalSetup)) {
                    var restore = app.SaveLoadSetup.LoadSetup(originalSetup);
                    context["original_setup_restore_status"] = restore.ToString();
                    context["original_setup_restore_success"] = restore == ASaveLoadStatus.SUCCESS;
                    if (restore == ASaveLoadStatus.SUCCESS && frame != null && expectedSettings != null) {
                        app.Calibration.DisableAutoX();
                        app.EGB.Set(EGBDesignator.EXPOSURE, expectedSettings[EGBDesignator.EXPOSURE]);
                        object recovered = RefreshDimensions(); app.DataSource.Stop();
                        context["restored_format_readback"] = recovered;
                        context["original_dimensions_restored"] = originalWidth > 0 && originalHeight > 0 ? (object)(width == originalWidth && height == originalHeight) : null;
                        context["baseline_calibrated_after_restore"] = frame.IsBaselineCalibrated;
                        context["original_setup_second_restore"] = app.SaveLoadSetup.LoadSetup(originalSetup).ToString();
                    }
                }
                if (ownsExposure && app.DataSource.DataSource == originalSource) {
                    app.Calibration.DisableAutoX();
                    foreach (var item in originalSettings) app.EGB.Set(item.Key, item.Value);
                    context["restore_egb_before_autox"] = ReadEgb();
                    context["restore_egb_verified_before_autox"] = originalSettings.All(item => Math.Abs(app.EGB.Get(item.Key) - item.Value) <= Math.Max(1e-6, Math.Abs(item.Value) * 1e-6));
                    if (originalAutoX) app.Calibration.EnableAutoX(); else app.Calibration.DisableAutoX();
                    context["restore_exposure_native"] = app.EGB.Get(EGBDesignator.EXPOSURE);
                    context["restore_auto_x"] = app.Calibration.AutoXIsEnabled;
                    context["restored"] = (bool)context["restore_egb_verified_before_autox"]
                        && Math.Abs((double)context["restore_exposure_native"] - originalExposure) <= Math.Max(1e-9, Math.Abs(originalExposure) * .005)
                        && (bool)context["restore_auto_x"] == originalAutoX;
                }
                if (events != null) events.OnNewFrame -= OnFrame;
            } finally {
                app.Instance.Shutdown();
                if (!String.IsNullOrEmpty(options.Output)) { Program.Save(Path.Combine(options.Output, "context.json"), context); if(results.Count>0) SaveResults(); }
            }
        }
    }

    internal sealed class Mapping : IDisposable
    {
        internal readonly string Name = "Local\\BeamicIsolated_" + Guid.NewGuid().ToString("N");
        internal readonly long SlotSpan, Capacity;
        private readonly MemoryMappedFile map;
        private readonly MemoryMappedViewAccessor view;
        private int slot = -1;
        internal Mapping(int bytes) {
            SlotSpan = 8L + bytes; Capacity = SlotSpan * 3;
            map = MemoryMappedFile.CreateNew(Name, Capacity); view = map.CreateViewAccessor();
        }
        internal unsafe long Write(Array pixels, long sequence) {
            long bytes = Buffer.ByteLength(pixels);
            if (bytes != SlotSpan - 8 || sequence <= 0 || sequence % 2 != 0) throw new ArgumentException("Invalid mapped packet");
            slot = (slot + 1) % 3; long offset = slot * SlotSpan;
            view.Write(offset, sequence - 1);
            byte* pointer = null;
            try {
                view.SafeMemoryMappedViewHandle.AcquirePointer(ref pointer);
                if (pixels is double[] doubles) {
                    fixed (double* source = doubles) Buffer.MemoryCopy(source, pointer + view.PointerOffset + offset + 8, SlotSpan - 8, bytes);
                } else if (pixels is int[] integers) {
                    fixed (int* source = integers) Buffer.MemoryCopy(source, pointer + view.PointerOffset + offset + 8, SlotSpan - 8, bytes);
                } else throw new ArgumentException("Only int32 and float64 transport is supported");
            } finally { if (pointer != null) view.SafeMemoryMappedViewHandle.ReleasePointer(); }
            Thread.MemoryBarrier(); view.Write(offset, sequence);
            return offset;
        }
        public void Dispose() { view.Dispose(); map.Dispose(); }
    }

    internal sealed class PythonSink : IDisposable
    {
        private readonly Process process;
        private readonly Thread reader;
        private readonly List<Dictionary<string, object>> replies = new List<Dictionary<string, object>>();
        private string error = "";
        private readonly bool integerPixels;
        internal PythonSink(Options options, Mapping map, int width, int height, bool integerPixels = false) {
            this.integerPixels = integerPixels;
            if (!File.Exists(options.Python) || !File.Exists(options.Receiver)) throw new FileNotFoundException("Python or receiver path missing");
            process = Process.Start(new ProcessStartInfo(options.Python, "-X utf8 \"" + options.Receiver + "\"") {
                UseShellExecute = false, CreateNoWindow = true, RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
                EnvironmentVariables = { ["OPENBLAS_NUM_THREADS"] = "1", ["OMP_NUM_THREADS"] = "1" }
            });
            process.StandardInput.WriteLine(Program.Json.Serialize(new { map = map.Name, size = map.Capacity, width, height, dtype = integerPixels ? "<i4" : "<f8" })); process.StandardInput.Flush();
            var ready = process.StandardOutput.ReadLineAsync();
            if (!ready.Wait(15000) || ready.Result != "ready") throw new InvalidOperationException("Python mapping handshake failed");
            reader = new Thread(() => {
                string line;
                while ((line = process.StandardOutput.ReadLine()) != null) {
                    try { lock (replies) replies.Add(Program.Json.Deserialize<Dictionary<string, object>>(line)); }
                    catch (Exception failure) { error = failure.Message; }
                }
            }) { IsBackground = true };
            reader.Start();
        }
        internal void Offer(long sequence, long offset, double first, double middle, double last, long started) {
            process.StandardInput.WriteLine(String.Join(" ", new[] { sequence.ToString(), offset.ToString(), first.ToString("R", CultureInfo.InvariantCulture), middle.ToString("R", CultureInfo.InvariantCulture), last.ToString("R", CultureInfo.InvariantCulture), started.ToString() }));
            process.StandardInput.Flush();
        }
        internal object Finish(long begin, long end) {
            process.StandardInput.Close();
            if (!process.WaitForExit(15000)) throw new TimeoutException("Python receiver did not drain");
            reader.Join(2000);
            string stderr = process.StandardError.ReadToEnd();
            if (process.ExitCode != 0 || error.Length > 0 || stderr.Length > 0) throw new InvalidOperationException("Python receiver failed: " + error + stderr);
            lock (replies) {
                var timed = replies.Where(r => Convert.ToInt64(r["started_ticks"]) >= begin && Convert.ToInt64(r["started_ticks"]) < end).ToArray();
                var good = timed.Where(r => Convert.ToBoolean(r["valid"])).ToArray();
                return new { packets = timed.Length, valid_copies = good.Length, invalid_or_replaced = timed.Length - good.Length,
                    copy_fps_for_packets_started_in_window = good.Length * Stopwatch.Frequency / (double)(end - begin),
                    owned_copy_ms = Stats.Summary(good.Select(r => Convert.ToDouble(r["copy_ms"]))),
                    dtype = integerPixels ? "<i4" : "<f8",
                    note = "Receiver copies the complete native-precision array and checks sequence before/after plus three pixel samples; no UI or fit. Completions may drain just after the measurement window." };
            }
        }
        public void Dispose() { if (!process.HasExited) { process.StandardInput.Close(); if(!process.WaitForExit(15000)) throw new TimeoutException("Receiver still running"); } process.Dispose(); }
    }

    internal static class Checks
    {
        internal static int Run() {
            if (Stats.Percentile(new double[] { 1, 3, 5 }, .5) != 3) throw new Exception("Median failed");
            if (Stats.Percentile(new double[] { 1, 3, 5 }, .95) != 4.8) throw new Exception("Percentile failed");
            var original = new[] { Int32.MinValue, -1, 0, 1, Int32.MaxValue };
            var owned = (int[])original.Clone(); original[1] = 99;
            if (owned[1] != -1 || (long)(double)owned[4] != Int32.MaxValue) throw new Exception("Owned copy/cast failed");
            using (var mapping = new Mapping(5 * 8)) {
                long offset = mapping.Write(owned.Select(v => (double)v).ToArray(), 2);
                using (var map = MemoryMappedFile.OpenExisting(mapping.Name))
                using (var view = map.CreateViewAccessor()) {
                    if (view.ReadInt64(offset) != 2 || view.ReadDouble(offset + 8) != Int32.MinValue || view.ReadDouble(offset + 40) != Int32.MaxValue)
                        throw new Exception("Mapped transport failed");
                }
                bool rejected = false;
                try { mapping.Write(new double[4], 4); } catch(ArgumentException) { rejected = true; }
                if (!rejected) throw new Exception("Bounds guard failed");
            }
            using (var mapping = new Mapping(5 * 4)) {
                long offset = mapping.Write(owned, 2);
                using (var map = MemoryMappedFile.OpenExisting(mapping.Name))
                using (var view = map.CreateViewAccessor()) {
                    if (view.ReadInt64(offset) != 2 || view.ReadInt32(offset + 8) != Int32.MinValue || view.ReadInt32(offset + 24) != Int32.MaxValue)
                        throw new Exception("Native int32 mapped transport failed");
                }
            }
            Console.WriteLine("Self checks passed: percentiles, owned integer copy, exact cast, mapped sequence/values/bounds");
            return 0;
        }
    }
}
