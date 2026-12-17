using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Threading;
#if NETFRAMEWORK
using System.IO.MemoryMappedFiles;
using System.Web.Script.Serialization;
#endif

namespace BeamicPro.Bridge
{
    internal interface IFakeFrame { object UniqueKey { get; } }
    internal sealed class FakeFrame : IFakeFrame
    {
        public object Marker = Guid.NewGuid();
        public bool Changing = false;
        object IFakeFrame.UniqueKey => Changing ? Guid.NewGuid() : Marker;
        public int Width => 3;
        public int Height => 2;
        public int OriginalBpp => 12;
        private Array doubleData = new double[] { 0, 1, 2, 3, 4, 5 };
        public int DoubleReads, RawReads, ScalarReads;
        public Array DoubleData { get { DoubleReads++; return doubleData; } set { doubleData = value; } }
        public bool IsBaselineCalibrated => false;
        public bool IsFrameCalibrated => false;
        public double BaseLineOffset => 0;
        public int RawDivisor = 256;
        public int[] FrameData { get { RawReads++; return ((double[])doubleData).Select(v => (int)Math.Round(v * RawDivisor)).ToArray(); } }
        public double SingleDoubleData(uint x, uint y) { ScalarReads++; return ((double[])doubleData)[y * Width + x]; }
    }
    internal sealed class FakeInfo { public string Comment => "fake"; public string[] PartitionNames => new string[0]; }
    internal sealed class FakeSource {
        public string DataSource { get; set; } = "Fake camera";
        public string[] DataSourceList { get; set; } = new[] { "Fake camera" };
        public string Status => "RUNNING";
        public Action DuringControl;
        public void Start() { DuringControl?.Invoke(); }
        public void Stop() { DuringControl?.Invoke(); }
    }
    internal enum FakeEgbDesignator { EXPOSURE, GAIN, BLACKLEVEL }
    internal sealed class FakeEgb {
        public double Exposure = 10006;
        public double Gain = 3, BlackLevel = 17;
        public double ExposureStep, ExposureReadbackError;
        public double? UiExposureIncrement;
        public double Get(FakeEgbDesignator kind) => kind == FakeEgbDesignator.EXPOSURE ? Exposure : kind == FakeEgbDesignator.GAIN ? Gain : BlackLevel;
        public double RangeMin(FakeEgbDesignator kind) => 14;
        public double RangeMax(FakeEgbDesignator kind) => 400000;
        public double Increment(FakeEgbDesignator kind) => kind == FakeEgbDesignator.EXPOSURE ? (UiExposureIncrement ?? ExposureStep) : 0;
        public void Set(FakeEgbDesignator kind, double value) {
            if (kind == FakeEgbDesignator.EXPOSURE) Exposure = (ExposureStep > 0 ? Math.Floor(value / ExposureStep) * ExposureStep : value) + ExposureReadbackError;
            else if (kind == FakeEgbDesignator.GAIN) Gain = value;
            else BlackLevel = value;
        }
    }
    internal sealed class FakeCalibration {
        public bool AutoXIsEnabled { get; set; } = true;
        public void DisableAutoX() { AutoXIsEnabled = false; }
        public void EnableAutoX() { AutoXIsEnabled = true; }
    }
    internal sealed class FakeApp
    {
        public FakeFrame ResultsPriorityFrame { get; } = new FakeFrame();
        public FakeInfo FrameInfoResults { get; } = new FakeInfo();
        private readonly FakeSource source = new FakeSource();
        public int SourceReads;
        public FakeSource DataSource { get { SourceReads++; return source; } }
        public FakeEgb EGB { get; } = new FakeEgb();
        public FakeCalibration Calibration { get; } = new FakeCalibration();
        public FakeSetup SaveLoadSetup { get; }
        public FakeProcessor Processor { get; } = new FakeProcessor();
        public FakeApp() { SaveLoadSetup = new FakeSetup(this); }
    }
    internal sealed class FakeProcessor { public int Averaging { get; set; } = 2; public int Summing { get; set; } = 1; }
    public sealed class FakeRemoteFrame : MarshalByRefObject {
        private int pixel = 256;
        public int[] FrameData => new[] { pixel, pixel+1 };
        public double SingleDoubleData(uint x, uint y) => (pixel+x)/256.0;
        public void SetPixel(int value) { pixel = value; }
    }
    internal sealed class FakeSetup {
        private readonly FakeApp app;
        public int Loads;
        public bool ChangeSource;
        public FakeSetup(FakeApp app) { this.app = app; }
        public string SaveSetup(string path) { File.WriteAllText(path, "opaque mock setup"); return "SUCCESS"; }
        public string LoadSetup(string path) {
            Loads++;
            app.EGB.Exposure = 200; app.EGB.Gain = 25; app.EGB.BlackLevel = 0;
            app.Processor.Averaging = 4;
            if (ChangeSource) app.DataSource.DataSource = "Other camera";
            return "SUCCESS";
        }
    }

    internal static class AdapterTests
    {
        private static int assertions;
        private static void Check(bool value, string message) {
            assertions++;
            if (!value) throw new Exception(message);
        }
        private static void Reject(Action action, string message) {
            bool rejected = false;
            try { action(); } catch { rejected = true; }
            Check(rejected, message);
        }
        public static int Main()
        {
            try {
                var app = new FakeApp();
                Check((int)VendorAccess.Value(app, "ResultsPriorityFrame.Width") == 3, "Width is on the frame object");
                ExerciseCachedReader(app);
                Check(VendorAccess.Value(app, "ResultsPriorityFrame.UniqueKey") is Guid, "Explicit interface properties must resolve");
                Reject(() => VendorAccess.Value(app, "FrameInfoResults.ID"), "Missing old ID must be reported");
                Check(VendorAccess.Token(ulong.MaxValue).Contains("18446744073709551615"), "Unsigned IDs must not overflow Int64");
                Check(VendorAccess.Token(Guid.NewGuid()).StartsWith("System.Guid:"), "Guid markers supported");
                Check(VendorAccess.Token("frame-a") != VendorAccess.Token("frame-b"), "String markers supported");
                Check(VendorAccess.Token(1) != VendorAccess.Token("1"), "Marker type is part of identity");
                Reject(() => VendorAccess.Token(null), "Null marker rejected");
                Reject(() => VendorAccess.Token(new object()), "Object identity is not a frame ID");
                Check(VendorAccess.Raster(new double[] { 0, 1, 2, 3, 4, 5 }, 3, 2).SequenceEqual(new float[] { 0, 1, 2, 3, 4, 5 }), "1D raster order");
                Check(VendorAccess.Raster(new ushort[,] { { 0, 1, 2 }, { 3, 4, 5 } }, 3, 2)[4] == 4, "2D Height x Width raster order");
                Reject(() => VendorAccess.Raster(new double[3, 2], 3, 2), "Do not silently transpose an unknown layout");
                Reject(() => VendorAccess.Raster(new double[] { Double.MaxValue }, 1, 1), "Float overflow rejected");
                Reject(() => VendorAccess.Raster(new double[] { Double.NaN }, 1, 1), "NaN rejected");
                Reject(() => VendorAccess.Raster(new string[] { "1" }, 1, 1), "String raster rejected");
                Reject(() => VendorAccess.Raster(new double[2], 3, 2), "Mismatched dimensions rejected");
                var fields = VendorAccess.Describe(app, new[] { "ResultsPriorityFrame.DoubleData", "FrameInfoResults.ID" });
                Check(fields.Count == 2, "Diagnostics retain successful and missing fields");
                var rasterDescription = fields["ResultsPriorityFrame.DoubleData"];
                var summary = rasterDescription.GetType().GetProperty("value").GetValue(rasterDescription, null);
                Check(summary.GetType().GetProperty("length").GetValue(summary, null).Equals(6), "Diagnostics describe array length without pixels");
                var source = new double[] { 1.00000000000001, 2, 3, 4, 5, 6 };
                var owned = NativeRaster.Own(source, 3, 2);
                source[0] = 999;
                Check(((double[])owned)[0] == 1.00000000000001, "Snapshot owns original precision before callback returns");
                var range = NativeRaster.Range(new double[] { -12.25, 0, 1.00000000000001, 9000 });
                Check(range[0] == -12.25 && range[1] == 9000, "Range retains corrected negative and fractional doubles");
                Reject(() => NativeRaster.Range(new double[] { 1, Double.NaN }), "Range rejects NaN");
                Reject(() => NativeRaster.Range(new double[] { Double.PositiveInfinity }), "Range rejects infinity");
                var fixedPoint = new int[] { -1234567, 0, 1, Int32.MaxValue, Int32.MinValue };
                foreach (int shift in new[] { 0, 1, 16, 30, 31 }) {
                    int factor = 1 << shift;
                    var expected = fixedPoint.Select(v => (double)v / factor).ToArray();
                    var reconstructed = NativeRaster.Reconstruct(fixedPoint, 0, expected[0], out var recoveredFactor);
                    Check(recoveredFactor == factor && NativeRaster.ExactlyEqual(reconstructed, expected),
                        "Public-sample reconstruction preserves signed, fractional, zero and extreme values at shift " + shift);
                    var encodedRange = NativeRaster.Range(fixedPoint, factor);
                    var decodedRange = NativeRaster.Range(expected);
                    Check(NativeRaster.ExactlyEqual(encodedRange, decodedRange), "Compact integer range has decoded double units and signs");
                }
                Reject(() => NativeRaster.Reconstruct(fixedPoint, 0, 1.23, out var _), "Unknown normalization must fall back");
                Check(!NativeRaster.ExactlyEqual(new[] { 0.0 }, new[] { -0.0 }), "Exact raster comparison detects signed zero differences");
                var mailbox = new SnapshotMailbox();
                ExerciseOwnedRasterPool();
                ExercisePoolConcurrency();
                mailbox.Put(new NativeSnapshot { SnapshotId = 1 });
                mailbox.Put(new NativeSnapshot { SnapshotId = 2 });
                Check(mailbox.Replaced == 1 && mailbox.Take().SnapshotId == 2 && mailbox.Take() == null, "Latest snapshot mailbox is bounded");
                var gate = new SnapshotGate();
                Check(!gate.TryEnter(), "Closed gate never enters");
                gate.Open();
                Check(gate.TryEnter() && !gate.TryEnter(), "Reentrant callback skipped instead of waiting");
                Reject(() => gate.Close(5), "Control timeout never disposes a live callback");
                gate.Leave(); gate.Close(); gate.Open();
                Check(gate.TryEnter(), "Gate resumes after control"); gate.Leave();
#if NETFRAMEWORK
                ExerciseRemoteReader();
                ExerciseSdkSwitch();
                ExercisePublisherFailureRelease();
                using (var mapping = MemoryMappedFile.CreateNew(null, 64))
                using (var view = mapping.CreateViewAccessor()) {
                    var exact = new double[,] { { -12.25, 1.00000000000001 }, { 9, 1234.56789012345 } };
                    NativeRaster.Write(view, 8, exact);
                    var recovered = new double[4];
                    view.ReadArray(8, recovered, 0, 4);
                    Check(recovered.SequenceEqual(exact.Cast<double>()), "Direct mapped write preserves double precision and 2D raster order");
                    Reject(() => NativeRaster.Write(view, view.Capacity - 24, exact), "Direct mapped write enforces view bounds");
                }
                ExerciseLosslessFallback();
                ExercisePreviewExposure();
                ExerciseSourceSelection();
                ExerciseCameraFormats();
                ExerciseBridge(app);
#endif
                Console.WriteLine("Bridge adapter checks passed: " + assertions);
                return 0;
            } catch (Exception error) { Console.Error.WriteLine(error); return 1; }
        }

        private static void ExerciseCachedReader(FakeApp app) {
            var reader = new VendorAccess.Reader();
            Check((Guid)reader.Value(app, "ResultsPriorityFrame.UniqueKey") == (Guid)app.ResultsPriorityFrame.Marker,
                "Compiled getters support explicit public interface members");
            foreach (bool enabled in new[] { false, true }) {
                reader.Optimized = enabled;
                var first = new FakeFrame { DoubleData = new double[] { -1, 2, 3, 4, 5, 6 } };
                var second = new FakeFrame { DoubleData = new double[] { 9, 2, 3, 4, 5, 6 } };
                Check((double)reader.Call(first, "SingleDoubleData", (uint)0, (uint)0) == -1
                      && (double)reader.Call(second, "SingleDoubleData", (uint)0, (uint)0) == 9,
                    "Member bindings invoke each current frame; no target or pixel value is cached");
                Reject(() => reader.Value(first, "Missing"), "Missing properties are not fabricated by binding cache");
                Reject(() => reader.Call(first, "Missing"), "Missing methods are not fabricated by binding cache");
            }
            reader.Optimized = true;
            int before = app.SourceReads;
            var scope = new VendorAccess.ReadScope(reader, app);
            Check((string)scope.Value("DataSource.DataSource") == "Fake camera" && (string)scope.Value("DataSource.Status") == "RUNNING"
                  && app.SourceReads == before+1, "One callback reuses the DataSource handle without suppressing its status read");
            app.DataSource.DataSource = "Changed camera";
            var next = new VendorAccess.ReadScope(reader, app);
            Check((string)next.Value("DataSource.DataSource") == "Changed camera", "A new callback observes a changed source name");
            app.DataSource.DataSource = "Fake camera";
            var captured = new FakeFrame { DoubleData = new double[] { 7, 8, 9, 10, 11, 12 } };
            next.Seed("ResultsPriorityFrame", captured);
            Check((double)reader.Call(next.Value("ResultsPriorityFrame"), "SingleDoubleData", (uint)0, (uint)0) == 7,
                "Frame scope preserves the object captured at callback entry");
        }

        private static int InUse(OwnedRasterPool pool) {
            var report = pool.Report();
            return (int)report.GetType().GetProperty("in_use").GetValue(report, null);
        }

        private static void ExerciseOwnedRasterPool() {
            var pool = new OwnedRasterPool();
            int[] source = { Int32.MinValue, Int32.MaxValue };
            var a = pool.Copy(source, 2, 1);
            source[0] = 999;
            Check(a.Pixels[0] == Int32.MinValue && a.Pixels[1] == Int32.MaxValue,
                "Pooled copies own every exact pixel independently of vendor array mutation");
            var mailbox = new SnapshotMailbox();
            mailbox.Put(new NativeSnapshot { Pixels=a.Pixels, Lease=a });
            var publishing = mailbox.Take();
            var b = pool.Copy(new[] { 3, 4 }, 2, 1);
            int[] bArray = b.Pixels;
            mailbox.Put(new NativeSnapshot { Pixels=b.Pixels, Lease=b });
            var c = pool.Copy(new[] { 5, 6 }, 2, 1);
            mailbox.Put(new NativeSnapshot { Pixels=c.Pixels, Lease=c });
            var d = pool.Copy(new[] { 7, 8 }, 2, 1);
            Check(Object.ReferenceEquals(d.Pixels, bArray) && publishing.Pixels.GetValue(0).Equals(Int32.MinValue)
                  && c.Pixels[0] == 5, "Only a replaced pending lease is reused; publisher and newest snapshot stay immutable");
            d.Dispose(); d.Dispose();
            mailbox.Clear(); publishing.ReleasePixels();
            Check(InUse(pool)==0, "Drop, clear, publish completion and duplicate disposal return leases exactly once");
            var oldSize = pool.Copy(new[] { 1, 2 }, 2, 1);
            var newSize = pool.Copy(new[] { 8, 9, 10 }, 3, 1);
            oldSize.Dispose(); newSize.Dispose();
            using (var fresh = pool.Copy(new[] { 11, 12, 13 }, 3, 1))
                Check(fresh.Pixels.SequenceEqual(new[] { 11, 12, 13 }), "Size changes never reuse incompatible raster storage");
            Reject(() => pool.Copy(new[] { 1, 2 }, 3, 1), "Pooled copies retain raster shape checks");
            Check(InUse(pool)==0, "Invalid shape does not leak an active buffer lease");
        }

        private static void ExercisePoolConcurrency() {
            var pool = new OwnedRasterPool();
            var mailbox = new SnapshotMailbox();
            bool done = false;
            Exception failure = null;
            var consumer = new Thread(() => {
                try {
                    while (true) {
                        var snapshot = mailbox.Take();
                        if (snapshot == null) {
                            if (Volatile.Read(ref done)) break;
                            Thread.Yield(); continue;
                        }
                        try {
                            var pixels = (int[])snapshot.Pixels;
                            for (int i=0; i<pixels.Length; i++) {
                                if (pixels[i] != snapshot.SnapshotId) throw new Exception("In-flight raster overwritten");
                                if (i==pixels.Length/2) Thread.Yield();
                            }
                        } finally { snapshot.ReleasePixels(); }
                    }
                } catch (Exception error) { failure = error; }
            });
            consumer.Start();
            for (int id=1; id<=500; id++) {
                var lease = pool.Copy(Enumerable.Repeat(id,512).ToArray(), 512, 1);
                mailbox.Put(new NativeSnapshot { Pixels=lease.Pixels, Lease=lease, SnapshotId=id });
                Thread.Yield();
            }
            Volatile.Write(ref done, true);
            Check(consumer.Join(5000) && failure==null, "Concurrent slow publishing never observes a reused in-flight buffer");
            mailbox.Clear();
            var report = pool.Report();
            Check(InUse(pool)==0 && (long)report.GetType().GetProperty("allocated").GetValue(report,null)<=3,
                "One producer and bounded mailbox need at most three buffers and return every lease");
        }

#if NETFRAMEWORK
        private static void ExercisePublisherFailureRelease() {
            var bridge = new Bridge(new DeviceProfile(), TextWriter.Null);
            var pool = new OwnedRasterPool();
            var lease = pool.Copy(new[] { 1, 2 }, 2, 1);
            var mailbox = (SnapshotMailbox)typeof(Bridge).GetField("mailbox",Private).GetValue(bridge);
            Set(bridge,"paused",false);
            // Missing metadata forces a publisher error after the pixel write.
            mailbox.Put(new NativeSnapshot { Pixels=lease.Pixels,Lease=lease,Width=2,Height=1 });
            var thread = new Thread(() => Call(bridge,"ReadFrames"));
            Set(bridge,"reader",thread);
            try {
                thread.Start();
                var deadline = DateTime.UtcNow.AddSeconds(3);
                while (InUse(pool)>0 && DateTime.UtcNow<deadline) Thread.Sleep(5);
                Check(InUse(pool)==0, "Publisher exceptions release owned buffers in finally");
            } finally { bridge.Dispose(); }
        }
        private static void ExerciseSdkSwitch() {
            using (var bridge = new Bridge(new DeviceProfile(), TextWriter.Null)) {
                Set(bridge, "losslessCompared", 5); Set(bridge, "losslessContext", "old");
                var reader = (VendorAccess.Reader)typeof(Bridge).GetField("sdk", Private).GetValue(bridge);
                bridge.Command(new Dictionary<string, object> { ["method"]="set_sdk_access", ["mode"]="legacy_reflection" });
                Check(!reader.Optimized && (int)typeof(Bridge).GetField("losslessCompared", Private).GetValue(bridge)==0,
                    "SDK access switch revalidates full-array comparisons inside its control boundary");
                bridge.Command(new Dictionary<string, object> { ["method"]="set_sdk_access", ["mode"]="cached_bindings_v1" });
                Check(reader.Optimized && (long)typeof(Bridge).GetField("controlGeneration", Private).GetValue(bridge)==2,
                    "SDK access mode changes cannot mix control generations");
                Reject(() => bridge.Command(new Dictionary<string, object> { ["method"]="set_sdk_access", ["mode"]="unknown" }),
                    "Unknown SDK access mode rejected");
            }
        }
        private static void ExerciseRemoteReader() {
            var domain = AppDomain.CreateDomain("beamic-public-proxy-check");
            try {
                var remote = (FakeRemoteFrame)domain.CreateInstanceAndUnwrap(typeof(FakeRemoteFrame).Assembly.FullName, typeof(FakeRemoteFrame).FullName);
                var reader = new VendorAccess.Reader();
                Check((double)reader.Call(remote, "SingleDoubleData", (uint)0, (uint)0) == 1,
                    "Compiled method invocation works on a transparent remoting proxy");
                reader.Call(remote, "SetPixel", 512);
                var data = (int[])reader.Value(remote, "FrameData");
                Check(data[0] == 512 && (double)reader.Call(remote, "SingleDoubleData", (uint)0, (uint)0) == 2,
                    "Proxy bindings observe newly changed remote numerical data");
                data[0] = -999;
                Check(((int[])reader.Value(remote, "FrameData"))[0] == 512, "Binding cache never retains previously returned image arrays");
            } finally { AppDomain.Unload(domain); }
        }
        private static void ExerciseCameraFormats() {
            string directory = Path.Combine(Path.GetTempPath(), "beamic-format-test-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(directory);
            try {
                var app = new FakeApp();
                string bin = Path.Combine(directory, "bin.bgSetup"), full = Path.Combine(directory, "full.bgSetup");
                File.WriteAllText(bin, "binning preset"); File.WriteAllText(full, "full preset");
                var profile = new DeviceProfile { binningSetupPath = bin, fullFrameSetupPath = full,
                    fullFrameWidth = 6, fullFrameHeight = 4, formatSourcePrefix = "Fake ", formatStateDirectory = directory, binningPresetVerified = true };
                var formats = new CameraFormats(app, profile);
                formats.Apply("binning");
                Check(formats.Factor == 2 && formats.Mode == "binning", "Binning policy applied through public setup API");
                Check(app.EGB.Exposure == 10006 && app.EGB.Gain == 3 && app.EGB.BlackLevel == 17 && app.Calibration.AutoXIsEnabled,
                    "Preset loading preserves exposure, gain, black level and AutoX");
                Check(app.Processor.Averaging == 2, "Preset loading preserves processing settings");
                Check(!formats.AcceptDimensions(6, 4) && formats.AcceptDimensions(3, 2), "Old dimensions cannot pass the binning gate");
                formats.Apply("binning");
                Check(app.SaveLoadSetup.Loads == 1, "Already active format does not reload a vendor setup");
                formats.Apply("full");
                Check(formats.AcceptDimensions(6, 4) && !formats.AcceptDimensions(3, 2), "Full format rejects old binned dimensions");
                formats.Restore();
                Check(app.EGB.Gain == 3 && app.EGB.BlackLevel == 17 && app.Calibration.AutoXIsEnabled, "Close restores original EGB and AutoX");
                Check(app.Processor.Averaging == 2, "Close restores the original processing settings");
                app.DataSource.DataSource = "Other camera";
                int loads = app.SaveLoadSetup.Loads;
                Reject(() => formats.Apply("binning"), "Changed source cannot receive the original camera presets");
                var failedRestore = new JavaScriptSerializer().Serialize(formats.Restore());
                Check(app.SaveLoadSetup.Loads == loads && failedRestore.Contains("\"restored\":false"), "Disconnected camera restoration never loads onto another camera");
                app.DataSource.DataSource = "Fake camera";
                app.SaveLoadSetup.ChangeSource = true;
                Reject(() => formats.Apply("binning"), "Source fallback during LoadSetup must reject acquisition");
                var stepped = new FakeApp();
                stepped.EGB.ExposureStep = 13;
                var quantized = new CameraFormats(stepped, profile);
                quantized.Apply("binning");
                Check(Math.Abs(stepped.EGB.Exposure - 10006) <= 13 && stepped.Calibration.AutoXIsEnabled,
                    "One reported hardware increment is accepted and AutoX is preserved");
                stepped.EGB.ExposureReadbackError = 1000;
                Reject(() => quantized.Apply("full"), "A readback mismatch larger than hardware increment is rejected");
                Check(stepped.Calibration.AutoXIsEnabled, "Failed readback validation still restores the original AutoX state");
            } finally { Directory.Delete(directory, true); }
        }
        private static readonly BindingFlags Private = BindingFlags.Instance | BindingFlags.NonPublic;
        private static void Set(Bridge bridge, string name, object value) => typeof(Bridge).GetField(name, Private).SetValue(bridge, value);
        private static object Call(Bridge bridge, string name) => typeof(Bridge).GetMethod(name, Private).Invoke(bridge, null);
        private static void ExerciseSourceSelection() {
            var app = new FakeApp();
            var profile = new DeviceProfile();
            using (var bridge = new Bridge(profile, TextWriter.Null)) {
                Set(bridge, "app", app);
                Call(bridge, "SelectConfiguredSource");
                Check(app.DataSource.DataSource == "Fake camera", "Default profile preserves selected camera");
                profile.sourceName = "Other camera";
                Reject(() => Call(bridge, "SelectConfiguredSource"), "Configured source cannot replace a different selected camera");
                app.DataSource.DataSource = "";
                Reject(() => Call(bridge, "SelectConfiguredSource"), "Configured source must occur in the public source list");
                Check(app.DataSource.DataSource == "", "Missing configured camera leaves selection unchanged");
                profile.sourceName = "Fake camera";
                Call(bridge, "SelectConfiguredSource");
                Check(app.DataSource.DataSource == "Fake camera", "Empty instance reconnects only the explicitly configured camera");
                Call(bridge, "SelectConfiguredSource");
                Check(app.DataSource.DataSource == "Fake camera", "An already matching camera stays selected");
            }
        }
        private static void ExerciseLosslessFallback() {
            var profile = new DeviceProfile { losslessFrameData = true, losslessAssemblyVersion = "test", losslessAutomationSha256 = "abc" };
            using (var bridge = new Bridge(profile, TextWriter.Null)) {
                Set(bridge, "verifiedVersion", "test"); Set(bridge, "automationSha256", "abc");
                var frame = new FakeFrame { DoubleData = new double[] { -1, 0, .5, 1.75, 2.5, 3 } };
                Func<string, object> read = path => VendorAccess.Value(frame, path.Substring("ResultsPriorityFrame.".Length));
                var method = typeof(Bridge).GetMethod("ReadPixels", Private);
                var arguments = new object[] { frame, read, 3, 2, "Fake", false, null };
                Func<Array> readPixels = () => {
                    (arguments[6] as IDisposable)?.Dispose(); arguments[6] = null;
                    return (Array)method.Invoke(bridge, arguments);
                };
                var result = (double[])readPixels();
                Check((bool)arguments[5] && NativeRaster.ExactlyEqual(result, (double[])frame.DoubleData), "Public API fast path is bit-exact on its validation frame");
                Check((int)typeof(Bridge).GetField("losslessCompared", Private).GetValue(bridge) == 1, "Fast path records full frame verification");
                Set(bridge, "normalizedIntegerTransport", true);
                for (int n = 0; n < 5; n++) readPixels();
                int comparisons = frame.DoubleReads;
                int scalarReads = frame.ScalarReads;
                var encoded = (int[])readPixels();
                Check((bool)arguments[5] && encoded[0] == -256 && frame.DoubleReads == comparisons,
                    "Negotiated compact path retains owned integers without another full double allocation/read after validation");
                Check(frame.ScalarReads == scalarReads+3, "All three public scalar checks still run after full validation");
                Check((int?)typeof(Bridge).GetField("readNormalizationDivisor", Private).GetValue(bridge) == 256,
                    "Each compact frame carries its public-sample normalization divisor");
                frame.RawDivisor = 128;
                encoded = (int[])readPixels();
                Check(encoded[0] == -128 && (int?)typeof(Bridge).GetField("readNormalizationDivisor", Private).GetValue(bridge) == 128,
                    "Normalization is checked on each frame, not cached across scaling changes");
                Set(bridge, "controlGeneration", 1L);
                readPixels();
                Check(frame.DoubleReads > comparisons, "Control generation changes repeat full-frame comparison");
                frame.DoubleData = new double[] { 1.23, 0, .5, 1.75, 2.5, 3 };
                arguments[5] = false;
                result = (double[])readPixels();
                Check(!(bool)arguments[5] && Object.ReferenceEquals(result, frame.DoubleData), "Unknown sample scaling falls back to original DoubleData");
                Check((bool)typeof(Bridge).GetField("losslessDisabled", Private).GetValue(bridge), "Failed optimization stays disabled for the connection");
                Check(typeof(Bridge).GetField("readNormalizationDivisor", Private).GetValue(bridge) == null,
                    "Fallback cannot reuse a previous frame's integer normalization");
                Check(InUse((OwnedRasterPool)typeof(Bridge).GetField("rasterBuffers", Private).GetValue(bridge))==0,
                    "Failed reconstruction returns its pooled copy before falling back");
            }
        }
        private static void ExercisePreviewExposure() {
            var app = new FakeApp();
            using (var bridge = new Bridge(new DeviceProfile(), TextWriter.Null)) {
                Set(bridge, "app", app); Set(bridge, "exposureControl", true);
                Set(bridge, "canRestoreAutoX", true); Set(bridge, "unitToUs", 1.0);
                var capabilities = new Dictionary<string, object> { ["preview_only"] = true, ["exposure_verified"] = false, ["ready"] = false };
                Set(bridge, "capabilities", capabilities);
                Reject(() => bridge.Command(new Dictionary<string, object> { ["method"] = "set_preview_exposure", ["exposure_us"] = 14 }), "Preview setting needs explicit purpose");
                bridge.Command(new Dictionary<string, object> { ["method"] = "set_preview_exposure", ["purpose"] = "preview", ["exposure_us"] = 0 });
                Check(app.EGB.Exposure == 14 && !app.Calibration.AutoXIsEnabled, "Preview changes only exposure and explicitly disables AutoX");
                Check((bool)capabilities["preview_only"] && !(bool)capabilities["ready"] && !(bool)capabilities["exposure_verified"], "Preview exposure never promotes metrology readiness");
                Check(!(bool)capabilities["vendor_auto_x_enabled"], "Preview capabilities report the read-back AutoX state");
                Reject(() => bridge.Command(new Dictionary<string, object> { ["method"] = "set_preview_exposure", ["purpose"] = "preview", ["exposure_us"] = 1 }), "Preview exposure enforces device limits");
            }
            Check(app.EGB.Exposure == 10006 && app.Calibration.AutoXIsEnabled, "Preview session restores original exposure and AutoX");
            app = new FakeApp();
            using (var bridge = new Bridge(new DeviceProfile(), TextWriter.Null)) {
                Set(bridge, "app", app); Set(bridge, "exposureControl", true);
                Set(bridge, "canRestoreAutoX", true); Set(bridge, "unitToUs", 1.0);
                Set(bridge, "capabilities", new Dictionary<string, object>());
                Set(bridge, "paused", false);
                app.EGB.UiExposureIncrement = 391; // Same UI increment as the SP932U.
                app.EGB.ExposureReadbackError = 5;
                var reply = bridge.Command(new Dictionary<string, object> { ["method"] = "set_preview_exposure", ["purpose"] = "preview", ["exposure_us"] = 400000 });
                Check(app.EGB.Exposure == 399995, "Upper boundary rounding is corrected inward, not accepted out of range");
                Check(Convert.ToInt32(VendorAccess.Value(reply, "boundary_retry_count")) == 1, "Boundary correction uses one bounded retry");
                Check(Convert.ToDouble(VendorAccess.Value(reply, "effective_maximum_us")) == 399995, "Read-back usable ceiling is returned for the preview controller");
                Check(!(bool)typeof(Bridge).GetField("paused", Private).GetValue(bridge), "A corrected exposure keeps acquisition accepting");
                app.EGB.ExposureReadbackError = -5;
                bridge.Command(new Dictionary<string, object> { ["method"] = "set_preview_exposure", ["purpose"] = "preview", ["exposure_us"] = 0 });
                Check(app.EGB.Exposure == 19, "Lower boundary rounding is also corrected inside the original range");
                app.EGB.ExposureReadbackError = 10000;
                Reject(() => bridge.Command(new Dictionary<string, object> { ["method"] = "set_preview_exposure", ["purpose"] = "preview", ["exposure_us"] = 400000 }), "Large readback errors remain rejected");
                Check((bool)typeof(Bridge).GetField("paused", Private).GetValue(bridge), "An uncorrectable control error remains explicitly paused");
                app.EGB.ExposureReadbackError = 0;
            }
        }
        private static void Until(Func<bool> condition) {
            var deadline = DateTime.UtcNow.AddSeconds(5);
            while (!condition()) {
                if (DateTime.UtcNow > deadline) throw new Exception("Bridge test timed out");
                Thread.Sleep(10);
            }
        }
        private static void ExerciseBridge(FakeApp app)
        {
            var writer = new StringWriter();
            var sync = TextWriter.Synchronized(writer);
            var profile = new DeviceProfile();
            var bridge = new Bridge(profile, sync);
            Set(bridge, "app", app); Set(bridge, "verifiedVersion", "2.0.0.0");
            Set(bridge, "capabilities", new Dictionary<string, object> { ["preview_only"] = true });
            Set(bridge, "paused", false);
            var gate = (SnapshotGate)typeof(Bridge).GetField("gate", Private).GetValue(bridge);
            gate.Open();
            var thread = new Thread(() => Call(bridge, "ReadFrames")) { IsBackground = true };
            Set(bridge, "reader", thread);
            Func<string> output = () => { lock (sync) { return writer.ToString(); } };
            Func<int> count = () => output().Split('\n').Count(l => l.Contains("\"type\":\"frame\""));
            try {
                // Capture before the worker starts, then mutate the vendor array immediately.
                Call(bridge, "FrameReady");
                ((double[])app.ResultsPriorityFrame.DoubleData)[4] = 999;
                thread.Start();
                Until(() => count() == 1);
                var json = new JavaScriptSerializer();
                long controlBefore = (long)typeof(Bridge).GetField("controlGeneration", Private).GetValue(bridge);
                object clock = bridge.Command(new Dictionary<string, object> { ["method"] = "clock" });
                Check(Convert.ToInt64(VendorAccess.Value(clock, "frequency")) > 0 && controlBefore == (long)typeof(Bridge).GetField("controlGeneration", Private).GetValue(bridge),
                    "Clock synchronization is read-only and never creates a frame-control transition");
                var message = output().Split('\n').Where(l => l.Contains("\"type\":\"frame\""))
                    .Select(l => json.Deserialize<Dictionary<string, object>>(l)).First();
                var descriptor = (Dictionary<string, object>)message["descriptor"];
                var frame = (Dictionary<string, object>)descriptor["frame"];
                Check((bool)descriptor["preview_only"], "Default profile remains preview only");
                Check((string)descriptor["dtype"] == "<f8", "Raw transport keeps original SDK precision");
                Check(frame["exposure_us"] == null && frame["full_scale"] == null, "Unknown exposure/scale remain null");
                var metadata = (Dictionary<string, object>)frame["metadata"];
                Check(Convert.ToDouble(metadata["preview_nominal_ceiling"]) == 4095 && !(bool)metadata["preview_ceiling_verified"],
                    "Nominal ADC reference is explicitly preview-only");
                Check(NativeRaster.PreviewExposureTolerance(56, 14, 391) == 14,
                      "Preview accepts small device readback rounding at short exposures");
                Check(NativeRaster.PreviewExposureTolerance(50000, 14, 391) == 250,
                      "Preview rounding retains the relative readback bound at long exposures");
                Check(NativeRaster.PreviewCeiling(12, true, false, 0, 1) == null
                      && NativeRaster.PreviewCeiling(12, false, true, 0, 1) == null
                      && NativeRaster.PreviewCeiling(12, false, false, 1, 1) == null
                      && NativeRaster.PreviewCeiling(12, false, false, 0, 2) == null,
                    "Calibration, offset and summation cannot masquerade as a nominal ADC raster");
                using (var map = MemoryMappedFile.OpenExisting((string)descriptor["map_name"]))
                using (var view = map.CreateViewAccessor()) {
                    var offset = Convert.ToInt64(descriptor["offset"]);
                    Check(view.ReadInt64(offset) == Convert.ToInt64(descriptor["sequence"]), "Shared memory sequence matches");
                    Check(view.ReadDouble(offset + 8 + 8 * 4) == 4, "Callback owned pixels before vendor mutated them");
                }
                Thread.Sleep(60); Call(bridge, "FrameReady"); Until(() => count() == 2);
                Check(Convert.ToInt64(typeof(Bridge).GetField("duplicateFrames", Private).GetValue(bridge)) >= 1, "Constant key counted diagnostically, not rejected");
                profile.frameIdentityVerified = true; // Obsolete flag must not resurrect key-based deduplication.
                Thread.Sleep(60); Call(bridge, "FrameReady"); Until(() => count() == 3);
                app.ResultsPriorityFrame.Changing = true;
                Thread.Sleep(60); Call(bridge, "FrameReady"); Until(() => count() == 4);
                Check(count() == 4, "UniqueKey is not used as a snapshot lock");
                // Simulate synchronous vendor callback from Start/Stop while a command is running.
                app.DataSource.DuringControl = () => Call(bridge, "FrameReady");
                bridge.Command(new Dictionary<string, object> { ["method"] = "start" });
                Check(count() == 4, "Control callback returns without taking the command lock or publishing");
                Thread.Sleep(60); Call(bridge, "FrameReady"); Until(() => count() == 5);
                Check(output().Contains("\"type\":\"control_state\""), "Control boundary emitted for host invalidation");
                profile.losslessFrameData = true; profile.losslessAssemblyVersion = "2.0.0.0";
                profile.losslessAutomationSha256 = "abc"; Set(bridge, "automationSha256", "abc");
                bridge.Command(new Dictionary<string, object> { ["method"] = "set_transport", ["encoding"] = "fixed_point_int32_v1" });
                Thread.Sleep(60); Call(bridge, "FrameReady"); Until(() => count() == 6);
                var compact = output().Split('\n').Where(l => l.Contains("\"type\":\"frame\""))
                    .Select(l => json.Deserialize<Dictionary<string, object>>(l)).Last();
                var compactDescriptor = (Dictionary<string, object>)compact["descriptor"];
                Check((string)compactDescriptor["wire_encoding"] == "fixed_point_int32_v1"
                    && (string)compactDescriptor["dtype"] == "<i4" && Convert.ToInt32(compactDescriptor["normalization_divisor"]) == 256,
                    "Transport negotiation publishes an explicit lossless int32 descriptor");
                var compactFrame = (Dictionary<string, object>)compactDescriptor["frame"];
                var compactMetadata = (Dictionary<string, object>)compactFrame["metadata"];
                Check((bool)compactDescriptor["preview_only"] && compactFrame["exposure_us"] == null
                    && Convert.ToDouble(compactMetadata["pixel_maximum"]) == 999,
                    "Compact transport retains normalized range and cannot promote preview validity");
                using (var compactMap = MemoryMappedFile.OpenExisting((string)compactDescriptor["map_name"]))
                using (var compactView = compactMap.CreateViewAccessor())
                    Check(compactView.ReadInt32(Convert.ToInt64(compactDescriptor["offset"]) + 8 + 4 * 4) == 999 * 256,
                        "Compact shared-memory pixels contain owned raw integers");
                int doubleReads = app.ResultsPriorityFrame.DoubleReads, rawReads = app.ResultsPriorityFrame.RawReads;
                typeof(Bridge).GetMethod("DiagnosticsCore", BindingFlags.NonPublic | BindingFlags.Instance)
                    .Invoke(bridge, new object[] { false });
                Check(app.ResultsPriorityFrame.DoubleReads == doubleReads && app.ResultsPriorityFrame.RawReads == rawReads,
                    "Startup metadata diagnostics never read a raster before the camera has frames");
                var diagnostic = json.Serialize(Call(bridge, "Diagnostics"));
                Check(diagnostic.Contains("accepted_snapshots") && !diagnostic.Contains("\"pixels\""), "Bounded pixel-free diagnostics");
            } finally { bridge.Dispose(); }
        }

#endif
    }
}
