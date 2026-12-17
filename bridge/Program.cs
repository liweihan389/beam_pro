using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.IO.MemoryMappedFiles;
using System.Linq;
using System.Reflection;
using System.Security.Cryptography;
using System.Threading;
using System.Web.Script.Serialization;

namespace BeamicPro.Bridge
{
    // Vendor DLLs are loaded from the user's licensed BeamMic installation.
    // Reflection probes actual members rather than treating BeamGage examples as guarantees.
    internal sealed class DeviceProfile
    {
        public string beamMicDirectory { get; set; } = @"C:\Program Files\Spiricon\BeamMic";
        public string instanceName { get; set; } = "BeamicPro";
        public string sourceName { get; set; } = "";
        public bool showVendorGui { get; set; } = false;
        public string framePath { get; set; } = "ResultsPriorityFrame";
        public string imagePath { get; set; } = "ResultsPriorityFrame.DoubleData";
        public string widthPath { get; set; } = "ResultsPriorityFrame.Width";
        public string heightPath { get; set; } = "ResultsPriorityFrame.Height";
        public string idPath { get; set; } = "ResultsPriorityFrame.UniqueKey";
        // Unknown exposure/processing metadata must not prevent numerical preview.
        public string frameExposurePath { get; set; } = "";
        public string bitsPerPixelPath { get; set; } = "ResultsPriorityFrame.OriginalBpp";
        public string gammaPath { get; set; } = "";
        public bool frameIdentityVerified { get; set; } = false;
        public bool callbackSnapshotVerified { get; set; } = false;
        public bool liveSourceVerified { get; set; } = false;
        public bool threadModelVerified { get; set; } = false;
        public string[] coordinatePaths { get; set; } = new[] {
            "ResultsPriorityFrame.Width", "ResultsPriorityFrame.Height", "ResultsPriorityFrame.OriginalBpp",
            "ResultsPriorityFrame.IsBaselineCalibrated", "ResultsPriorityFrame.IsFrameCalibrated" };
        public double fullScale { get; set; } = 0;
        public bool saturationVerified { get; set; } = false;
        public bool frameExposureVerified { get; set; } = false;
        public string verifiedForAssemblyVersion { get; set; } = "";
        public string verifiedForSource { get; set; } = "";
        public int verifiedBitsPerPixel { get; set; } = 0;
        public double frameExposureToUs { get; set; } = 0;
        public double pixelPitchUm { get; set; } = 0;
        public string processingDescription { get; set; } = "unverified";
        // Optional, installed-version-specific optimization; never enables metrology.
        public bool losslessFrameData { get; set; } = false;
        public string losslessAssemblyVersion { get; set; } = "";
        public string losslessAutomationSha256 { get; set; } = "";
        public int losslessValidationFrames { get; set; } = 5;
        public string binningSetupPath { get; set; } = "";
        public string fullFrameSetupPath { get; set; } = "";
        public string formatSourcePrefix { get; set; } = "";
        public string formatStateDirectory { get; set; } = "";
        public int fullFrameWidth { get; set; } = 2048;
        public int fullFrameHeight { get; set; } = 1536;
        public int verifiedBinning { get; set; } = 1;
        public bool binningPresetVerified { get; set; } = false;
    }

    internal sealed class Bridge : IDisposable
    {
        private readonly DeviceProfile profile;
        private readonly JavaScriptSerializer json = new JavaScriptSerializer();
        private readonly object outputLock = new object();
        private readonly object sdkLock = new object();
        private readonly SnapshotGate gate = new SnapshotGate();
        private readonly SnapshotMailbox mailbox = new SnapshotMailbox();
        private readonly VendorAccess.Reader sdk = new VendorAccess.Reader();
        private readonly OwnedRasterPool rasterBuffers = new OwnedRasterPool();
        private readonly object reportLock = new object();
        private readonly AutoResetEvent newFrame = new AutoResetEvent(false);
        private readonly TextWriter output;
        private object app, frameEvents;
        private Delegate frameDelegate;
        private Thread reader;
        private volatile bool stopped;
        private volatile bool paused = true;
        private double fps = 20, unitToUs;
        private long epoch, sequence;
        private string lastVendorId;
        private readonly Queue<object> frameSamples = new Queue<object>();
        private long frameEventCount, duplicateFrames;
        private long controlGeneration, acceptedSnapshots, rateSkipped, gateSkipped, snapshotErrors, nextAcceptTicks;
        private string pendingError;
        private double? settingExposureUs;
        private double? previewMaximumSettingUs;
        private string settingReadUtc;
        private double lastCallbackMs, lastCopyMs, lastPublishMs;
        private string verifiedVersion;
        private MemoryMappedFile map;
        private MemoryMappedViewAccessor view;
        private string mapName;
        private int capacity, slot = -1;
        private long slotSpan;
        private readonly List<MemoryMappedFile> oldMaps = new List<MemoryMappedFile>();
        private readonly List<MemoryMappedViewAccessor> oldViews = new List<MemoryMappedViewAccessor>();
        private bool exposureControl;
        private bool manualExposureOwned;
        private bool previousAutoX;
        private bool canRestoreAutoX;
        private double originalExposure;
        private Dictionary<string, object> capabilities;
        private string originalSource;
        private bool numericReported;
        private bool losslessDisabled;
        private int losslessCompared;
        private string losslessFailure;
        private string automationSha256, losslessContext;
        private double rawGetMs, reconstructMs, scalarCheckMs, referenceCheckMs;
        private double rawGetterMs, rawOwnedCopyMs;
        private bool discoveryOnly;
        private bool normalizedIntegerTransport;
        private int? readNormalizationDivisor;
        private CameraFormats formats;

        public Bridge(DeviceProfile profile, TextWriter output) { this.profile = profile; this.output = output; }

        public void Emit(object value)
        {
            lock (outputLock) { output.WriteLine(json.Serialize(value)); output.Flush(); }
        }

        private object PathValue(string path)
        {
            return sdk.Value(app, path);
        }

        private object Invoke(object target, string name, params object[] arguments)
        {
            return sdk.Call(target, name, arguments);
        }

        private object Egb(string method, double? value = null)
        {
            var target = PathValue("EGB");
            var member = target.GetType().GetMethods().Concat(target.GetType().GetInterfaces().SelectMany(i => i.GetMethods()))
                .FirstOrDefault(m => m.Name == method && m.GetParameters().Length == (value.HasValue ? 2 : 1)
                                  && m.GetParameters()[0].ParameterType.IsEnum);
            if (member == null) throw new MissingMethodException("EGB", method);
            var exposure = Enum.Parse(member.GetParameters()[0].ParameterType, "EXPOSURE", true);
            return member.Invoke(target, value.HasValue ? new object[] { exposure, value.Value } : new[] { exposure });
        }

        private static double Number(object value) => Convert.ToDouble(value, CultureInfo.InvariantCulture);
        private bool Verified => IsVerified(PathValue);
        private bool IsVerified(Func<string, object> read) {
                try {
                    return profile.verifiedForAssemblyVersion == verifiedVersion && !String.IsNullOrEmpty(verifiedVersion)
                        && profile.verifiedBinning == (formats?.Factor ?? 1)
                        && !String.IsNullOrEmpty(profile.verifiedForSource)
                        && profile.verifiedForSource == Convert.ToString(read("DataSource.DataSource"), CultureInfo.InvariantCulture)
                        && profile.verifiedBitsPerPixel > 0
                        && profile.callbackSnapshotVerified && profile.liveSourceVerified && profile.threadModelVerified
                        && Convert.ToInt32(read(profile.bitsPerPixelPath)) == profile.verifiedBitsPerPixel
                        && !String.IsNullOrEmpty(profile.gammaPath)
                        && Math.Abs(Number(read(profile.gammaPath)) - 1) < 0.000001;
                } catch { return false; }
        }
        private static bool Finite(double value) => !Double.IsNaN(value) && !Double.IsInfinity(value);
        private static double UnitMultiplier(string value)
        {
            switch (value.Trim().ToLowerInvariant())
            {
                case "us": case "µs": case "μs": case "microseconds": return 1;
                case "ms": case "milliseconds": return 1000;
                case "s": case "seconds": return 1000000;
                default: throw new InvalidOperationException("Unverified exposure unit: " + value);
            }
        }

        public void Start(bool discoverOnly = false)
        {
            discoveryOnly = discoverOnly;
            var directory = profile.beamMicDirectory;
            if (!Directory.Exists(directory)) throw new DirectoryNotFoundException("BeamMic installation not found: " + directory);
            AppDomain.CurrentDomain.AssemblyResolve += (sender, args) => {
                var path = System.IO.Path.Combine(directory, new AssemblyName(args.Name).Name + ".dll");
                return File.Exists(path) ? Assembly.LoadFrom(path) : null;
            };
            var assemblies = new List<Assembly>();
            foreach (var name in new[] { "Spiricon.Automation.dll", "Spiricon.BeamMic.Automation.dll" })
                assemblies.Add(Assembly.LoadFrom(System.IO.Path.Combine(directory, name)));
            verifiedVersion = assemblies[1].GetName().Version.ToString();
            using (var hasher = SHA256.Create())
            using (var file = File.OpenRead(System.IO.Path.Combine(directory, "Spiricon.Automation.dll")))
                automationSha256 = BitConverter.ToString(hasher.ComputeHash(file)).Replace("-", "");
            var type = assemblies.SelectMany(a => a.GetTypes()).FirstOrDefault(t => t.Name == "AutomatedBeamMic");
            if (type == null) throw new TypeLoadException("AutomatedBeamMic is not exposed by these assemblies");
            var startup = Stopwatch.StartNew();
            app = Activator.CreateInstance(type,
                discoverOnly ? "BeamicDiscovery-" + Guid.NewGuid().ToString("N") : profile.instanceName,
                !discoverOnly && profile.showVendorGui);
            double instanceStartupMs = startup.Elapsed.TotalMilliseconds;
            if (discoverOnly) {
                Emit(new { type = "sources", source = SafeValue("DataSource.DataSource"),
                    available_sources = AvailableSources(), instance_startup_ms = instanceStartupMs });
                return; // No raster getter, start/stop, format or exposure access.
            }
            SelectConfiguredSource();
            formats = new CameraFormats(app, profile);
            // Before event subscription, establish a stable state for discovery.
            Invoke(PathValue("DataSource"), "Stop");
            var eventType = assemblies.SelectMany(a => a.GetTypes()).FirstOrDefault(t => t.Name == "AutomationFrameEvents");
            if (eventType == null) throw new TypeLoadException("AutomationFrameEvents is unavailable");
            frameEvents = Activator.CreateInstance(eventType, PathValue(profile.framePath));
            var eventInfo = eventType.GetEvent("OnNewFrame");
            if (eventInfo == null) throw new MissingMemberException("OnNewFrame");
            frameDelegate = Delegate.CreateDelegate(eventInfo.EventHandlerType, this,
                GetType().GetMethod(nameof(FrameReady), BindingFlags.NonPublic | BindingFlags.Instance));
            eventInfo.AddEventHandler(frameEvents, frameDelegate);
            var report = new Dictionary<string, object> {
                ["simulated"] = false, ["assembly_version"] = verifiedVersion,
                ["source"] = SafeValue("DataSource.DataSource"), ["frame_path"] = profile.framePath,
                ["available_sources"] = AvailableSources(),
                ["profile_verified"] = Verified, ["processing"] = profile.processingDescription,
                ["saturation_verified"] = Verified && profile.saturationVerified && profile.fullScale > 0,
                ["exposure_verified"] = Verified && profile.frameExposureVerified && profile.frameExposureToUs > 0,
                ["numeric_images"] = false, ["frame_ids"] = false, ["ready"] = false,
                ["members"] = DiscoverMembers(false), ["diagnostics"] = DiagnosticsCore(false),
                ["preview_only"] = true,
                ["wire_encodings"] = new[] { "identity", "fixed_point_int32_v1" },
                ["sdk_access_modes"] = new[] { "legacy_reflection", "cached_bindings_v1" },
                ["instance_startup_ms"] = instanceStartupMs, ["vendor_gui"] = profile.showVendorGui,
                ["camera_format"] = formats.Report(),
                ["note"] = "Snapshots are owned within callbacks. Software sequences are not hardware frame IDs; live provenance, callback and exposure contracts still require verification."
            };
            try
            {
                unitToUs = UnitMultiplier(Convert.ToString(Egb("Units"), CultureInfo.InvariantCulture));
                report["minimum_us"] = Number(Egb("RangeMin")) * unitToUs;
                report["maximum_us"] = Number(Egb("RangeMax")) * unitToUs;
                report["step_us"] = Math.Max(Number(Egb("Increment")) * unitToUs, 0.000001);
                originalExposure = Number(Egb("Get"));
                settingExposureUs = originalExposure * unitToUs;
                settingReadUtc = DateTime.UtcNow.ToString("o");
                report["current_exposure_setting_us"] = settingExposureUs;
                var egbType = PathValue("EGB").GetType();
                exposureControl = egbType.GetMethods().Concat(egbType.GetInterfaces().SelectMany(i => i.GetMethods()))
                    .Any(m => m.Name == "Set" && m.GetParameters().Length == 2);
                try { previousAutoX = Convert.ToBoolean(PathValue("Calibration.AutoXIsEnabled")); canRestoreAutoX = true; }
                catch { exposureControl = false; report["exposure_error"] = "AutoX state cannot be read; manual exposure ownership is unverified"; }
            }
            catch (Exception error) { report["exposure_error"] = error.GetBaseException().Message; }
            report["exposure_control"] = exposureControl;
            report["vendor_auto_x_enabled"] = canRestoreAutoX ? (object)previousAutoX : null;
            report["exposure_owned"] = manualExposureOwned;
            capabilities = report;
            Emit(new { type = "capabilities", report });
            reader = new Thread(ReadFrames) { IsBackground = true };
            reader.Start();
            // User selects their camera in the original application. Starting capture is explicit from the host.
        }

        private object SafeValue(string path) { try { return Convert.ToString(PathValue(path), CultureInfo.InvariantCulture); } catch { return null; } }
        private string[] AvailableSources() {
            try { return (string[])PathValue("DataSource.DataSourceList") ?? new string[0]; }
            catch { return new string[0]; }
        }
        private void SelectConfiguredSource() {
            if (String.IsNullOrWhiteSpace(profile.sourceName)) return;
            string current = Convert.ToString(PathValue("DataSource.DataSource"), CultureInfo.InvariantCulture);
            if (current == profile.sourceName) return;
            if (!String.IsNullOrEmpty(current))
                throw new InvalidOperationException("Selected camera differs from configured source; refusing to switch cameras");
            if (!AvailableSources().Contains(profile.sourceName, StringComparer.Ordinal))
                throw new InvalidOperationException("Configured camera is unavailable: " + profile.sourceName);
            object source = PathValue("DataSource");
            var type = source.GetType();
            var property = type.GetProperty("DataSource") ?? type.GetInterfaces().Select(i => i.GetProperty("DataSource")).FirstOrDefault(p => p != null);
            if (property == null || !property.CanWrite) throw new InvalidOperationException("Camera selection is unavailable");
            property.SetValue(source, profile.sourceName, null);
            if (!Equals(profile.sourceName, PathValue("DataSource.DataSource")))
                throw new InvalidOperationException("Camera selection readback differs from configured source");
        }
        private Dictionary<string, string[]> DiscoverMembers(bool includeRaster = true)
        {
            var result = new Dictionary<string, string[]>();
            foreach (var name in new[] { "", profile.framePath, "FrameInfoResults", "FrameBuffer", "EGB", "Calibration", "DataSource",
                "ResultsPriorityFrame.FrameData", "ResultsPriorityFrame.CalibratedData", "ResultsPriorityFrame.Calibration", "OpticalScale" })
            {
                if (!includeRaster && (name.EndsWith(".FrameData") || name.EndsWith(".CalibratedData"))) continue;
                try {
                    var target = name == "" ? app : PathValue(name);
                    result[name] = target.GetType().GetProperties().Concat(target.GetType().GetInterfaces().SelectMany(t => t.GetProperties()))
                        .Select(p => p.Name).Distinct().OrderBy(n => n).ToArray();
                } catch { result[name] = new string[0]; }
            }
            return result;
        }
        private object Diagnostics() => DiagnosticsCore(true);
        private object DiagnosticsCore(bool includeRaster)
        {
            var paths = new[] { profile.framePath, profile.imagePath, profile.widthPath, profile.heightPath,
                profile.idPath, profile.frameExposurePath, profile.bitsPerPixelPath, profile.gammaPath,
                "ResultsPriorityFrame.HasData", "ResultsPriorityFrame.CalibratedData", "ResultsPriorityFrame.FrameData", "ResultsPriorityFrame.BaseLineOffset",
                "Calibration.Status", "DataSource.Status" }.Concat(profile.coordinatePaths ?? new string[0]);
            if (!includeRaster) paths = paths.Where(p => p != profile.imagePath && !p.EndsWith(".FrameData") && !p.EndsWith(".CalibratedData"));
            return new {
                fields = VendorAccess.Describe(app, paths),
                methods = VendorAccess.Methods(app, new[] { profile.framePath, "FrameBuffer", "EGB", "DataSource", "Calibration" }),
                new_frame_events = Interlocked.Read(ref frameEventCount),
                duplicate_markers = duplicateFrames,
                snapshot_consistency = "callback ownership requires installed-version verification; UniqueKey is not an atomicity check",
                accepted_snapshots = acceptedSnapshots, rate_skipped = rateSkipped, gate_skipped = gateSkipped,
                replaced_pending = mailbox.Replaced, snapshot_errors = snapshotErrors,
                callback_ms = lastCallbackMs, copy_ms = lastCopyMs, publish_ms = lastPublishMs,
                sdk_access_mode = sdk.Optimized ? "cached_bindings_v1" : "legacy_reflection",
                owned_raster_buffers = rasterBuffers.Report(),
                lossless_frame_data = new { enabled = profile.losslessFrameData && !losslessDisabled,
                    full_frame_comparisons = losslessCompared, failure = losslessFailure,
                    automation_sha256 = automationSha256,
                    assurance = "bit-exact comparison to public DoubleData; not metrology verification" },
                control_generation = controlGeneration,
                probe_scope = "Frame getter diagnostics are collected with the data source stopped; a running source is resumed afterward",
                frame_samples = frameSamples.ToArray(), images_saved = false,
                missing_requirements = new[] {
                    !(profile.callbackSnapshotVerified && profile.liveSourceVerified && profile.threadModelVerified) ? "Callback consistency, live-frame provenance and SDK thread model unverified" : null,
                    !(Verified && profile.frameExposureVerified && profile.frameExposureToUs > 0) ? "Frame-associated exposure unverified" : null,
                    !(Verified && profile.saturationVerified && profile.fullScale > 0) ? "Linear image stage and saturation scale unverified" : null
                }.Where(v => v != null).ToArray()
            };
        }
        private object FrameValue(object frame, string path) {
            string prefix = profile.framePath + ".";
            return path.StartsWith(prefix, StringComparison.Ordinal) ? sdk.Value(frame, path.Substring(prefix.Length)) : PathValue(path);
        }

        private Array ReadPixels(object frame, Func<string, object> readFrame, int width, int height, string sourceName, out bool owned, out RasterLease lease) {
            owned = false;
            lease = null;
            readNormalizationDivisor = null;
            rawGetMs = rawGetterMs = rawOwnedCopyMs = reconstructMs = scalarCheckMs = referenceCheckMs = 0;
            if (!profile.losslessFrameData || losslessDisabled || profile.imagePath != profile.framePath + ".DoubleData"
                || profile.losslessAssemblyVersion != verifiedVersion || String.IsNullOrEmpty(profile.losslessAutomationSha256)
                || !String.Equals(profile.losslessAutomationSha256, automationSha256, StringComparison.OrdinalIgnoreCase))
                return readFrame(profile.imagePath) as Array;
            RasterLease rented = null;
            try {
                long started = Stopwatch.GetTimestamp();
                string context = sourceName + "|" + width + "x" + height + "|" + Interlocked.Read(ref controlGeneration);
                if (context != losslessContext) { losslessContext = context; losslessCompared = 0; }
                // Public SDK methods only. Copy the exact integer buffer within the callback.
                var source = readFrame(profile.framePath + ".FrameData") as int[];
                long getterFinished = Stopwatch.GetTimestamp();
                int[] raw;
                if (sdk.Optimized) { rented = rasterBuffers.Copy(source, width, height); raw = rented.Pixels; }
                else raw = (int[])NativeRaster.Own(source, width, height);
                long rawReady = Stopwatch.GetTimestamp();
                rawGetterMs = NativeRaster.Ms(getterFinished - started);
                rawOwnedCopyMs = NativeRaster.Ms(rawReady - getterFinished);
                rawGetMs = NativeRaster.Ms(rawReady - started);
                int index = Array.FindIndex(raw, value => value != 0);
                if (index < 0) return readFrame(profile.imagePath) as Array;
                Func<int, double> sample = i => Number(Invoke(frame, "SingleDoubleData", (uint)(i % width), (uint)(i / width)));
                double firstSample = sample(index);
                int divisor = NativeRaster.NormalizationDivisor(raw, index, firstSample);
                bool compare = losslessCompared < Math.Max(5, profile.losslessValidationFrames);
                // With a negotiated decoder, retain the callback-owned integers.
                // Expand only for the initial full-array comparisons or legacy hosts.
                var reconstructed = compare || !normalizedIntegerTransport
                    ? NativeRaster.Reconstruct(raw, index, firstSample, out divisor) : null;
                long reconstructedAt = Stopwatch.GetTimestamp();
                reconstructMs = NativeRaster.Ms(reconstructedAt - rawReady);
                foreach (int i in new[] { raw.Length / 2, raw.Length - 1 })
                    if (BitConverter.DoubleToInt64Bits((double)raw[i] / divisor) != BitConverter.DoubleToInt64Bits(sample(i)))
                        throw new InvalidOperationException("Public frame samples changed or normalization differs");
                long checkedAt = Stopwatch.GetTimestamp();
                scalarCheckMs = NativeRaster.Ms(checkedAt - reconstructedAt);
                if (compare) {
                    var reference = readFrame(profile.imagePath) as double[];
                    if (!NativeRaster.ExactlyEqual(reconstructed, reference))
                        throw new InvalidOperationException("Reconstruction differs from DoubleData; full-array comparison failed");
                    losslessCompared++;
                }
                referenceCheckMs = NativeRaster.Ms(Stopwatch.GetTimestamp() - checkedAt);
                owned = true;
                if (normalizedIntegerTransport) {
                    readNormalizationDivisor = divisor;
                    lease = rented; rented = null;
                    return raw;
                }
                return reconstructed;
            } catch (Exception error) {
                losslessDisabled = true;
                losslessFailure = error.GetBaseException().Message;
                // Never turn an optimization failure into missing or lower-precision data.
                return readFrame(profile.imagePath) as Array;
            } finally { rented?.Dispose(); }
        }

        private void FrameReady()
        {
            long eventId = Interlocked.Increment(ref frameEventCount);
            if (stopped || paused || !gate.TryEnter()) { Interlocked.Increment(ref gateSkipped); return; }
            long started = Stopwatch.GetTimestamp();
            RasterLease lease = null;
            try {
                long due = Interlocked.Read(ref nextAcceptTicks);
                if (started < due) { Interlocked.Increment(ref rateSkipped); return; }
                long period = (long)(Stopwatch.Frequency / fps);
                // Keep an accumulated deadline. Resetting from every event rounds a
                // 20 FPS request down to 18.6 FPS on a 55.8 Hz camera.
                Interlocked.Exchange(ref nextAcceptTicks, due == 0 ? started + period :
                    Math.Max(due + period, started + Math.Min(period, Stopwatch.Frequency / 1000)));
                long generation = Interlocked.Read(ref controlGeneration);
                // Read all frame fields from one captured object, before returning to the vendor.
                object frame = PathValue(profile.framePath);
                long frameObtained = Stopwatch.GetTimestamp();
                var scope = sdk.Optimized ? new VendorAccess.ReadScope(sdk, app) : null;
                if (scope != null) scope.Seed(profile.framePath, frame);
                Func<string, object> readRoot = scope != null ? scope.Value : (Func<string, object>)PathValue;
                var values = new Dictionary<string, object>();
                Func<string, object> readFrame = path => {
                    if (!values.TryGetValue(path, out var value)) values[path] = value = scope != null ? scope.Value(path) : FrameValue(frame, path);
                    return value;
                };
                int width = Convert.ToInt32(readFrame(profile.widthPath));
                int height = Convert.ToInt32(readFrame(profile.heightPath));
                long dimensionsObtained = Stopwatch.GetTimestamp();
                string source = Convert.ToString(readRoot("DataSource.DataSource"), CultureInfo.InvariantCulture);
                if (formats != null && !formats.AcceptDimensions(width, height)) return;
                bool alreadyOwned;
                Array vendorPixels = ReadPixels(frame, readFrame, width, height, source, out alreadyOwned, out lease);
                long copyStarted = Stopwatch.GetTimestamp();
                Array owned = alreadyOwned ? vendorPixels : NativeRaster.Own(vendorPixels, width, height);
                double copyMs = NativeRaster.Ms(Stopwatch.GetTimestamp() - copyStarted);
                string marker = null;
                try { marker = VendorAccess.Token(readFrame(profile.idPath)); } catch { }
                if (marker != null && marker == lastVendorId) Interlocked.Increment(ref duplicateFrames);
                lastVendorId = marker; // Diagnostic only. Identical pixels/keys do not suppress events.
                string status = Convert.ToString(readRoot("DataSource.Status"), CultureInfo.InvariantCulture);
                bool complete = true;
                var coordinates = new List<string> { "source=" + source, "image=" + profile.imagePath, "width=" + width, "height=" + height,
                    "binning=" + (formats?.Factor ?? 1) };
                foreach (string path in profile.coordinatePaths ?? new string[0]) {
                    try { coordinates.Add(path + "=" + Convert.ToString(readFrame(path), CultureInfo.InvariantCulture)); }
                    catch { complete = false; coordinates.Add(path + "=?"); }
                }
                double? exposure = null;
                if (!String.IsNullOrWhiteSpace(profile.frameExposurePath) && profile.frameExposureToUs > 0) {
                    try {
                        double value = Number(readFrame(profile.frameExposurePath)) * profile.frameExposureToUs;
                        if (Finite(value) && value > 0) exposure = value;
                    } catch { }
                }
                bool verified = IsVerified(readRoot);
                double? previewCeiling = null;
                int? originalBits = null;
                try {
                    originalBits = Convert.ToInt32(readFrame(profile.bitsPerPixelPath));
                    previewCeiling = NativeRaster.PreviewCeiling(originalBits.Value,
                        Convert.ToBoolean(readFrame(profile.framePath + ".IsBaselineCalibrated")),
                        Convert.ToBoolean(readFrame(profile.framePath + ".IsFrameCalibrated")),
                        Number(readFrame(profile.framePath + ".BaseLineOffset")),
                        Convert.ToInt32(readRoot("Processor.Summing")));
                } catch { } // Unknown scale stops preview auto-exposure, not numeric preview.
                bool quantitative = verified && complete && String.Equals(status, "RUNNING", StringComparison.OrdinalIgnoreCase)
                    && exposure.HasValue && profile.frameExposureVerified && profile.saturationVerified
                    && Finite(profile.fullScale) && profile.fullScale > 0;
                long identity = Interlocked.Increment(ref acceptedSnapshots);
                double callbackMs = NativeRaster.Ms(Stopwatch.GetTimestamp() - started);
                var snapshot = new NativeSnapshot {
                    Pixels = owned, Width = width, Height = height, EventId = eventId, SnapshotId = identity,
                    Generation = generation, CopyMs = copyMs, CallbackMs = callbackMs, Marker = marker,
                    Source = source, Status = status, Coordinate = String.Join("|", coordinates),
                    Quantitative = quantitative, ExposureUs = exposure, ExposureEpoch = epoch,
                    NormalizationDivisor = readNormalizationDivisor,
                    Metadata = new Dictionary<string, object> {
                        ["assembly_version"] = verifiedVersion, ["processing"] = profile.processingDescription,
                        ["vendor_frame_id"] = marker, ["event_id"] = eventId, ["snapshot_id"] = identity,
                        ["control_generation"] = generation, ["source"] = source, ["source_status"] = status,
                        ["frame_identity_verified"] = quantitative, ["software_sequence_is_hardware_id"] = false,
                        ["provenance"] = quantitative ? "verified_live_callback" : "unverified_vendor_callback",
                        ["callback_ms"] = callbackMs, ["copy_ms"] = copyMs,
                        ["sdk_frame_ms"] = NativeRaster.Ms(frameObtained - started),
                        ["sdk_dimensions_ms"] = NativeRaster.Ms(dimensionsObtained - frameObtained),
                        ["sdk_array_ms"] = NativeRaster.Ms(copyStarted - dimensionsObtained),
                        ["sdk_metadata_ms"] = callbackMs - NativeRaster.Ms(copyStarted - started) - copyMs,
                        ["raster_path"] = alreadyOwned ? (readNormalizationDivisor.HasValue
                            ? "public_FrameData_exact_normalized_int32_wire" : "public_FrameData_exact_double_reconstruction") : "DoubleData",
                        ["lossless_full_frame_comparisons"] = losslessCompared,
                        ["lossless_fallback_reason"] = losslessFailure,
                        ["raw_get_copy_ms"] = rawGetMs, ["reconstruct_ms"] = reconstructMs,
                        ["raw_getter_ms"] = rawGetterMs, ["raw_owned_copy_ms"] = rawOwnedCopyMs,
                        ["sdk_access_mode"] = sdk.Optimized ? "cached_bindings_v1" : "legacy_reflection",
                        ["sdk_scope_property_reads"] = scope != null ? (object)scope.PropertyReads : null,
                        ["sdk_scope_cache_hits"] = scope != null ? (object)scope.CacheHits : null,
                        ["owned_raster_buffer_reuse"] = lease != null,
                        ["owned_raster_buffers"] = rasterBuffers.Report(),
                        ["scalar_check_ms"] = scalarCheckMs, ["reference_check_ms"] = referenceCheckMs,
                        ["callback_started_utc"] = DateTime.UtcNow.AddMilliseconds(-callbackMs).ToString("o"),
                        ["callback_started_unix_ms"] = (DateTime.UtcNow.AddMilliseconds(-callbackMs) - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalMilliseconds,
                        ["callback_started_ticks"] = started, ["callback_clock_frequency"] = Stopwatch.Frequency,
                        ["exposure_setting_us"] = settingExposureUs, ["exposure_setting_read_utc"] = settingReadUtc,
                        ["exposure_setting_source"] = "last_control_query; not frame-associated exposure",
                        ["original_bits_per_pixel"] = originalBits,
                        ["preview_nominal_ceiling"] = previewCeiling,
                        ["preview_ceiling_verified"] = false,
                        ["preview_ceiling_basis"] = "2^OriginalBpp-1 for uncalibrated, zero-offset, unsummed raster; nominal preview reference only",
                        ["preview_only"] = !quantitative, ["simulated"] = false,
                        ["binning"] = formats?.Factor ?? 1, ["acquisition_format"] = formats?.Mode ?? "unchanged",
                        ["camera_format"] = formats?.Report()
                    }
                };
                if (generation != Interlocked.Read(ref controlGeneration) || stopped || paused) return;
                snapshot.Lease = lease; lease = null;
                mailbox.Put(snapshot);
                newFrame.Set();
            } catch (Exception error) {
                Interlocked.Increment(ref snapshotErrors);
                Interlocked.Exchange(ref pendingError, error.GetBaseException().Message);
                newFrame.Set(); // Only the worker reports errors; never write pipes from a callback.
            } finally { lease?.Dispose(); gate.Leave(); }
        }

        private void ReadFrames()
        {
            while (!stopped) {
                newFrame.WaitOne(500);
                string error = Interlocked.Exchange(ref pendingError, null);
                if (error != null) Emit(new { type = "error", message = error, fatal = false });
                NativeSnapshot snapshot = mailbox.Take();
                if (snapshot == null) continue;
                try {
                    if (snapshot.Generation != Interlocked.Read(ref controlGeneration) || paused) continue;
                    long started = Stopwatch.GetTimestamp();
                    double[] range = NativeRaster.Range(snapshot.Pixels, snapshot.NormalizationDivisor);
                    long rangeFinished = Stopwatch.GetTimestamp();
                    int bytes = Buffer.ByteLength(snapshot.Pixels);
                    if (map == null || bytes > capacity) Allocate(bytes);
                    slot = (slot + 1) % 3;
                    long offset = slot * slotSpan;
                    sequence += 2;
                    view.Write(offset, sequence - 1);
                    Thread.MemoryBarrier();
                    NativeRaster.Write(view, offset + 8, snapshot.Pixels);
                    Thread.MemoryBarrier();
                    view.Write(offset, sequence);
                    snapshot.Metadata["wire_dtype"] = NativeRaster.Dtype(snapshot.Pixels.GetType().GetElementType());
                    snapshot.Metadata["publish_ms"] = NativeRaster.Ms(Stopwatch.GetTimestamp() - started);
                    snapshot.Metadata["range_ms"] = NativeRaster.Ms(rangeFinished - started);
                    snapshot.Metadata["shared_memory_write_ms"] = NativeRaster.Ms(Stopwatch.GetTimestamp() - rangeFinished);
                    snapshot.Metadata["pixel_minimum"] = range[0];
                    snapshot.Metadata["pixel_maximum"] = range[1];
                    var descriptor = new Dictionary<string, object> {
                        ["map_name"] = mapName, ["map_size"] = 3L * slotSpan,
                        ["offset"] = offset, ["sequence"] = sequence, ["shape"] = new[] { snapshot.Height, snapshot.Width },
                        ["dtype"] = snapshot.Metadata["wire_dtype"], ["control_generation"] = snapshot.Generation,
                        ["preview_only"] = !snapshot.Quantitative,
                        ["frame"] = new Dictionary<string, object> {
                            ["frame_id"] = snapshot.SnapshotId, ["received_ns"] = 0,
                            ["exposure_us"] = snapshot.Quantitative ? (object)snapshot.ExposureUs.Value : null,
                            ["exposure_epoch"] = snapshot.ExposureEpoch, ["coordinate_key"] = snapshot.Coordinate,
                            ["full_scale"] = snapshot.Quantitative ? (object)profile.fullScale : null,
                            ["pixel_pitch_um"] = snapshot.Quantitative && profile.pixelPitchUm > 0 ? (object)(profile.pixelPitchUm * (formats?.Factor ?? 1)) : null,
                            ["timestamp_source"] = "host_transport_receive_only",
                            ["exposure_verified"] = snapshot.Quantitative, ["saturation_verified"] = snapshot.Quantitative,
                            ["metadata"] = snapshot.Metadata
                        }
                    };
                    if (snapshot.NormalizationDivisor.HasValue) {
                        descriptor["wire_encoding"] = "fixed_point_int32_v1";
                        descriptor["normalization_divisor"] = snapshot.NormalizationDivisor.Value;
                    }
                    Dictionary<string, object> changedCapabilities = null;
                    lock (reportLock) {
                        bool changed = !numericReported || !Equals(capabilities["preview_only"], !snapshot.Quantitative)
                            || !Equals(capabilities["ready"], snapshot.Quantitative && manualExposureOwned);
                        frameSamples.Enqueue(new { event_id = snapshot.EventId, snapshot_id = snapshot.SnapshotId,
                            marker = snapshot.Marker, width = snapshot.Width, height = snapshot.Height, source_status = snapshot.Status,
                            control_generation = snapshot.Generation,
                            minimum = range[0], maximum = range[1], callback_ms = snapshot.CallbackMs, copy_ms = snapshot.CopyMs,
                            frame_exposure_us = snapshot.ExposureUs, preview_only = !snapshot.Quantitative });
                        while (frameSamples.Count > 20) frameSamples.Dequeue();
                        lastCallbackMs = snapshot.CallbackMs; lastCopyMs = snapshot.CopyMs;
                        lastPublishMs = NativeRaster.Ms(Stopwatch.GetTimestamp() - started);
                        numericReported = true;
                        capabilities["numeric_images"] = true;
                        capabilities["preview_only"] = !snapshot.Quantitative;
                        capabilities["profile_verified"] = snapshot.Quantitative;
                        capabilities["exposure_verified"] = snapshot.Quantitative;
                        capabilities["saturation_verified"] = snapshot.Quantitative;
                        capabilities["frame_ids"] = snapshot.Quantitative;
                        capabilities["hardware_frame_ids"] = false;
                        capabilities["ready"] = snapshot.Quantitative && manualExposureOwned;
                        if (snapshot.Metadata["camera_format"] != null) capabilities["camera_format"] = snapshot.Metadata["camera_format"];
                        if (changed) changedCapabilities = new Dictionary<string, object>(capabilities);
                    }
                    // No SDK access in this worker. Metadata belongs to the completed callback.
                    if (snapshot.Generation != Interlocked.Read(ref controlGeneration) || paused) continue;
                    if (changedCapabilities != null) Emit(new { type = "capabilities", report = changedCapabilities });
                    Emit(new { type = "frame", descriptor });
                } catch (Exception failure) {
                    Emit(new { type = "error", message = failure.GetBaseException().Message, fatal = false });
                } finally { snapshot.ReleasePixels(); }
            }
        }

        private void Allocate(int bytes)
        {
            if (map != null) { view.Dispose(); map.Dispose(); }
            capacity = bytes;
            slotSpan = 8L + ((bytes + 7L) / 8) * 8;
            mapName = "Local\\BeamicPro_" + Guid.NewGuid().ToString("N");
            map = MemoryMappedFile.CreateNew(mapName, 3L * slotSpan);
            view = map.CreateViewAccessor();
            slot = -1;
        }

        public object Command(Dictionary<string, object> command)
        {
            string method = Convert.ToString(command["method"]);
            if (method == "set_rate") return CommandCore(command);
            if (method == "clock") return new { ticks = Stopwatch.GetTimestamp(), frequency = Stopwatch.Frequency, high_resolution = Stopwatch.IsHighResolution };
            lock (sdkLock) {
                bool wasPaused = paused;
                paused = true;
                long generation = Interlocked.Increment(ref controlGeneration);
                mailbox.Clear();
                Emit(new { type = "control_state", generation, phase = "transition", reason = method });
                gate.Close();
                bool resume = !wasPaused;
                try {
                    // Probe raster getters only while stopped, as required by official examples.
                    if (method == "probe" && resume) Invoke(PathValue("DataSource"), "Stop");
                    object result;
                    lock (reportLock) {
                        result = CommandCore(command);
                        if (ReferenceEquals(result, capabilities)) result = new Dictionary<string, object>(capabilities);
                    }
                    if ((method == "probe" || method == "set_format") && resume) Invoke(PathValue("DataSource"), "Start");
                    if (method != "start" && method != "stop" && method != "shutdown") paused = wasPaused;
                    return result;
                } catch {
                    paused = true;
                    throw;
                } finally {
                    Interlocked.Exchange(ref nextAcceptTicks, 0);
                    Emit(new { type = "control_state", generation, phase = paused || stopped ? "paused" : "accepting", reason = method });
                    if (!paused && !stopped) gate.Open();
                }
            }
        }

        private object CommandCore(Dictionary<string, object> command)
        {
            string method = Convert.ToString(command["method"]);
            if (method == "set_rate") {
                double value = Number(command["fps"]);
                if (!Finite(value) || value < 1 || value > 500) throw new ArgumentOutOfRangeException("fps");
                fps = value;
                return new { fps, controls = "bridge_fetch_rate", camera_rate_control = false };
            }
            if (method == "shutdown") { stopped = true; newFrame.Set(); return new { stopped = true }; }
            lock (sdkLock)
            {
                if (method == "set_sdk_access") {
                    string mode = Convert.ToString(command["mode"]);
                    if (mode != "legacy_reflection" && mode != "cached_bindings_v1")
                        throw new ArgumentException("Unsupported SDK access mode");
                    sdk.Optimized = mode == "cached_bindings_v1";
                    losslessCompared = 0; losslessContext = null;
                    return new { mode, metrology_changed = false, full_array_reads_unchanged = true };
                }
                if (method == "set_transport") {
                    string encoding = Convert.ToString(command["encoding"]);
                    if (encoding != "identity" && encoding != "fixed_point_int32_v1")
                        throw new ArgumentException("Unsupported lossless wire encoding");
                    normalizedIntegerTransport = encoding == "fixed_point_int32_v1";
                    losslessCompared = 0; losslessContext = null;
                    return new { encoding, precision = "exact_float64_after_decode", metrology_changed = false };
                }
                if (method == "set_format") {
                    if (formats == null) throw new InvalidOperationException("Camera formats are unavailable");
                    object state = formats.Apply(Convert.ToString(command["format"]));
                    epoch++;
                    losslessCompared = 0; losslessContext = null;
                    capabilities["camera_format"] = state;
                    capabilities["ready"] = false;
                    capabilities["preview_only"] = true;
                    capabilities["profile_verified"] = false;
                    capabilities["exposure_verified"] = false;
                    capabilities["saturation_verified"] = false;
                    Emit(new { type = "capabilities", report = capabilities });
                    return state;
                }
                if (method == "format_status") return formats?.Report();
                if (method == "probe") {
                    try {
                        unitToUs = UnitMultiplier(Convert.ToString(Egb("Units"), CultureInfo.InvariantCulture));
                        capabilities["minimum_us"] = Number(Egb("RangeMin")) * unitToUs;
                        capabilities["maximum_us"] = Number(Egb("RangeMax")) * unitToUs;
                        capabilities["step_us"] = Math.Max(Number(Egb("Increment")) * unitToUs, 0.000001);
                        if (!manualExposureOwned) {
                            originalExposure = Number(Egb("Get"));
                            previousAutoX = Convert.ToBoolean(PathValue("Calibration.AutoXIsEnabled"));
                        }
                        canRestoreAutoX = true;
                        var egbType = PathValue("EGB").GetType();
                        exposureControl = egbType.GetMethods().Concat(egbType.GetInterfaces().SelectMany(i => i.GetMethods()))
                            .Any(m => m.Name == "Set" && m.GetParameters().Length == 2);
                    } catch (Exception error) { exposureControl = false; capabilities["exposure_error"] = error.GetBaseException().Message; }
                    capabilities["exposure_control"] = exposureControl;
                    capabilities["vendor_auto_x_enabled"] = canRestoreAutoX ? (object)Convert.ToBoolean(PathValue("Calibration.AutoXIsEnabled")) : null;
                    capabilities["exposure_owned"] = manualExposureOwned;
                    capabilities["source"] = SafeValue("DataSource.DataSource");
                    capabilities["available_sources"] = AvailableSources();
                    capabilities["profile_verified"] = Verified;
                    bool quantitative = numericReported && !(bool)capabilities["preview_only"] && Verified;
                    capabilities["frame_ids"] = quantitative && profile.frameIdentityVerified;
                    capabilities["saturation_verified"] = quantitative && profile.saturationVerified;
                    capabilities["exposure_verified"] = quantitative && profile.frameExposureVerified;
                    capabilities["ready"] = quantitative && exposureControl && manualExposureOwned;
                    capabilities["members"] = DiscoverMembers();
                    capabilities["numeric_images"] = numericReported;
                    lock (reportLock) { capabilities["diagnostics"] = Diagnostics(); }
                    try {
                        settingExposureUs = Number(Egb("Get")) * unitToUs;
                        settingReadUtc = DateTime.UtcNow.ToString("o");
                        capabilities["current_exposure_setting_us"] = settingExposureUs;
                        capabilities["exposure_setting_note"] = "Current setting only; not frame-associated exposure";
                    } catch { capabilities["current_exposure_setting_us"] = null; }
                    Emit(new { type = "capabilities", report = capabilities });
                    return capabilities;
                }
                if (method == "claim_exposure") {
                    if (!Verified || !profile.frameExposureVerified || !profile.saturationVerified || !exposureControl)
                        throw new InvalidOperationException("Exposure ownership requires a verified device profile and a selected camera");
                    if (!manualExposureOwned) {
                        originalExposure = Number(Egb("Get"));
                        originalSource = SafeValue("DataSource.DataSource") as string;
                        previousAutoX = Convert.ToBoolean(PathValue("Calibration.AutoXIsEnabled"));
                    }
                    if (Convert.ToBoolean(PathValue("Calibration.AutoXIsEnabled"))) Invoke(PathValue("Calibration"), "AutoX");
                    manualExposureOwned = true;
                    capabilities["exposure_owned"] = true;
                    Emit(new { type = "capabilities", report = capabilities });
                    return new { exposure_owned = true };
                }
                if (method == "set_preview_exposure") {
                    // Explicit setting adjustment for an unverified preview. This never
                    // claims frame-associated exposure or enables quantitative recording.
                    if (!command.ContainsKey("purpose") || Convert.ToString(command["purpose"]) != "preview")
                        throw new InvalidOperationException("Preview exposure requires an explicit preview purpose");
                    if (!exposureControl || !canRestoreAutoX || !Finite(unitToUs) || unitToUs <= 0)
                        throw new InvalidOperationException("Exposure setting interface or units are unavailable");
                    double minimum = Number(Egb("RangeMin")) * unitToUs;
                    double maximum = Number(Egb("RangeMax")) * unitToUs;
                    double requested = Number(command["exposure_us"]);
                    if (requested == 0) requested = minimum;
                    if (!Finite(requested) || minimum <= 0 || maximum < minimum || requested < minimum || requested > maximum)
                        throw new ArgumentOutOfRangeException("exposure_us");
                    if (!manualExposureOwned) {
                        originalExposure = Number(Egb("Get"));
                        originalSource = SafeValue("DataSource.DataSource") as string;
                        previousAutoX = Convert.ToBoolean(PathValue("Calibration.AutoXIsEnabled"));
                    }
                    if (String.IsNullOrEmpty(originalSource)) throw new InvalidOperationException("No selected camera");
                    if (!Equals(originalSource, SafeValue("DataSource.DataSource"))) throw new InvalidOperationException("Camera changed; reconnect before changing exposure");
                    manualExposureOwned = true; // Also ensures restoration if Set fails.
                    if (Convert.ToBoolean(PathValue("Calibration.AutoXIsEnabled"))) Invoke(PathValue("Calibration"), "DisableAutoX");
                    bool autoXEnabled = Convert.ToBoolean(PathValue("Calibration.AutoXIsEnabled"));
                    if (autoXEnabled) throw new InvalidOperationException("AutoX remains enabled; refusing manual preview exposure");
                    capabilities["vendor_auto_x_enabled"] = autoXEnabled;
                    double roundingTolerance = NativeRaster.PreviewExposureTolerance(requested, minimum,
                        Math.Max(Number(Egb("Increment")) * unitToUs, .000001));
                    double appliedRequest = requested;
                    int boundaryRetries = 0;
                    bool correctedUpperBoundary = false;
                    while (true) {
                        Egb("Set", appliedRequest / unitToUs);
                        settingExposureUs = Number(Egb("Get")) * unitToUs;
                        settingReadUtc = DateTime.UtcNow.ToString("o");
                        if (settingExposureUs.HasValue && Finite(settingExposureUs.Value)
                            && settingExposureUs.Value >= minimum && settingExposureUs.Value <= maximum) break;
                        double actual = settingExposureUs ?? Double.NaN;
                        var retry = NativeRaster.PreviewExposureInwardRetry(appliedRequest, actual, minimum, maximum, roundingTolerance);
                        if (boundaryRetries >= 2 || !retry.HasValue)
                            throw new InvalidOperationException("Exposure readback is invalid: requested_us=" + requested.ToString("R", CultureInfo.InvariantCulture)
                                + " actual_us=" + actual.ToString("R", CultureInfo.InvariantCulture)
                                + " range_us=[" + minimum.ToString("R", CultureInfo.InvariantCulture) + "," + maximum.ToString("R", CultureInfo.InvariantCulture) + "]");
                        correctedUpperBoundary |= actual > maximum;
                        appliedRequest = retry.Value;
                        boundaryRetries++;
                    }
                    if (Math.Abs(settingExposureUs.Value - requested) > roundingTolerance)
                        throw new InvalidOperationException("Exposure readback differs from the requested setting");
                    if (correctedUpperBoundary) {
                        previewMaximumSettingUs = Math.Min(previewMaximumSettingUs ?? maximum, settingExposureUs.Value);
                        capabilities["preview_maximum_setting_us"] = previewMaximumSettingUs;
                    }
                    epoch++;
                    capabilities["current_exposure_setting_us"] = settingExposureUs;
                    capabilities["preview_exposure_owned"] = true;
                    capabilities["exposure_setting_note"] = "Explicit preview setting; frame association and saturation remain unverified";
                    Emit(new { type = "capabilities", report = capabilities });
                    return new { requested_us = requested, exposure_setting_us = settingExposureUs, preview_only = true,
                        frame_exposure_verified = false, exposure_epoch = epoch, control_generation = controlGeneration,
                        readback_tolerance_us = roundingTolerance, applied_request_us = appliedRequest,
                        boundary_retry_count = boundaryRetries, effective_maximum_us = previewMaximumSettingUs };
                }
                if (method == "start") {
                    if (Verified && profile.frameExposureVerified && profile.saturationVerified && exposureControl) {
                        if (!manualExposureOwned) {
                            originalExposure = Number(Egb("Get"));
                            originalSource = SafeValue("DataSource.DataSource") as string;
                            previousAutoX = Convert.ToBoolean(PathValue("Calibration.AutoXIsEnabled"));
                        }
                        if (Convert.ToBoolean(PathValue("Calibration.AutoXIsEnabled"))) Invoke(PathValue("Calibration"), "AutoX");
                        manualExposureOwned = true;
                        capabilities["exposure_owned"] = true;
                    }
                    paused = false;
                    try { Invoke(PathValue("DataSource"), "Start"); } catch { paused = true; throw; }
                    return new { started = true };
                }
                if (method == "stop") { paused = true; Invoke(PathValue("DataSource"), "Stop"); return new { stopped = true }; }
                if (method == "set_exposure")
                {
                    if (!Verified || !profile.frameExposureVerified || !profile.saturationVerified || !exposureControl)
                        throw new InvalidOperationException("Device profile has not passed metrology verification");
                    double requested = Number(command["exposure_us"]);
                    if (!Finite(requested) || requested <= 0) throw new ArgumentOutOfRangeException("exposure_us");
                    double native = requested / unitToUs;
                    double low = Number(Egb("RangeMin")), high = Number(Egb("RangeMax")), step = Number(Egb("Increment"));
                    if (step > 0) native = low + Math.Round((native - low) / step) * step;
                    native = Math.Max(low, Math.Min(high, native));
                    if (native <= 0) throw new InvalidOperationException("No positive exposure is representable at this increment");
                    if (!manualExposureOwned) {
                        originalExposure = Number(Egb("Get"));
                        originalSource = SafeValue("DataSource.DataSource") as string;
                        previousAutoX = Convert.ToBoolean(PathValue("Calibration.AutoXIsEnabled"));
                    }
                    if (Convert.ToBoolean(PathValue("Calibration.AutoXIsEnabled"))) Invoke(PathValue("Calibration"), "AutoX");
                    manualExposureOwned = true;
                    Egb("Set", native);
                    epoch++;
                    settingExposureUs = Number(Egb("Get")) * unitToUs;
                    settingReadUtc = DateTime.UtcNow.ToString("o");
                    return new { exposure_us = Number(Egb("Get")) * unitToUs, epoch };
                }
            }
            throw new InvalidOperationException("Unsupported method: " + method);
        }

        public void Dispose()
        {
            paused = true;
            gate.Close(); // Timeout throws before touching resources that a callback may still use.
            stopped = true;
            mailbox.Clear();
            newFrame.Set();
            if (reader != null && !reader.Join(3000)) throw new TimeoutException("Snapshot publisher did not stop; bridge isolated");
            if (frameEvents != null && frameDelegate != null) {
                frameEvents.GetType().GetEvent("OnNewFrame")?.RemoveEventHandler(frameEvents, frameDelegate);
            }
            lock (sdkLock)
            {
                if (app != null) {
                    if (!discoveryOnly) {
                    try { Invoke(PathValue("DataSource"), "Stop"); } catch { }
                    try {
                        object formatRestore = null;
                        if (formats != null) {
                            try { formatRestore = formats.Restore(); Emit(new { type = "format_restore", report = formatRestore }); }
                            catch (Exception error) { Emit(new { type = "format_restore", report = new { restored = false, error = error.GetBaseException().Message } }); }
                        }
                        if (manualExposureOwned && Equals(originalSource, SafeValue("DataSource.DataSource"))) Egb("Set", originalExposure);
                        if (canRestoreAutoX && Equals(originalSource, SafeValue("DataSource.DataSource")) && Convert.ToBoolean(PathValue("Calibration.AutoXIsEnabled")) != previousAutoX)
                            Invoke(PathValue("Calibration"), previousAutoX ? "EnableAutoX" : "DisableAutoX");
                        bool sourceMatch = Equals(originalSource, SafeValue("DataSource.DataSource"));
                        double exposureAfter = Number(Egb("Get"));
                        bool autoAfter = Convert.ToBoolean(PathValue("Calibration.AutoXIsEnabled"));
                        bool manualRestored = !manualExposureOwned || (sourceMatch && autoAfter == previousAutoX
                            && Math.Abs(exposureAfter - originalExposure) <= Math.Max(1e-6, Math.Abs(originalExposure) * .005));
                        bool formatRestored = formats == null || (formatRestore != null && Convert.ToBoolean(VendorAccess.Value(formatRestore, "restored")));
                        Emit(new { type = "settings_restore", report = new { restored = manualRestored && formatRestored,
                            source = SafeValue("DataSource.DataSource"), auto_x = autoAfter, exposure_native = exposureAfter,
                            manual_exposure_restored = manualRestored, format_restored = formatRestored } });
                    } catch (Exception error) { Console.Error.WriteLine("Restore settings: " + error.GetBaseException().Message); }
                    }
                    // This bridge owns the named BeamMic instance it created.
                    try { Invoke(PathValue("Instance"), "Shutdown"); } catch { }
                    if (app is IDisposable disposable) disposable.Dispose();
                }
            }
            view?.Dispose(); map?.Dispose();
            foreach (var item in oldViews) item.Dispose();
            foreach (var item in oldMaps) item.Dispose();
            newFrame.Dispose();
        }
    }

    internal static class Program
    {
        private static int Main(string[] args)
        {
            Console.OutputEncoding = new System.Text.UTF8Encoding(false);
            Console.InputEncoding = new System.Text.UTF8Encoding(false);
            var protocol = Console.Out;
            Console.SetOut(Console.Error);
            var json = new JavaScriptSerializer();
            Bridge bridge = null;
            try
            {
                var profile = new DeviceProfile();
                int index = Array.IndexOf(args, "--profile");
                if (index >= 0) profile = json.Deserialize<DeviceProfile>(File.ReadAllText(args[index + 1]));
                bridge = new Bridge(profile, protocol);
                bool listSources = Array.IndexOf(args, "--list-sources") >= 0;
                bridge.Start(listSources);
                if (listSources) return 0;
                string line;
                while ((line = Console.ReadLine()) != null)
                {
                    var command = json.Deserialize<Dictionary<string, object>>(line);
                    object id = command.ContainsKey("id") ? command["id"] : 0;
                    try {
                        var result = bridge.Command(command);
                        bridge.Emit(new { type = "reply", id, ok = true, result });
                        if (Convert.ToString(command["method"]) == "shutdown") break;
                    } catch (Exception error) { bridge.Emit(new { type = "reply", id, ok = false, error = error.GetBaseException().Message }); }
                }
                return 0;
            }
            catch (Exception error)
            {
                lock (protocol) { protocol.WriteLine(json.Serialize(new { type = "error", fatal = true, message = error.GetBaseException().Message })); protocol.Flush(); }
                return 1;
            }
            finally { bridge?.Dispose(); }
        }
    }
}

