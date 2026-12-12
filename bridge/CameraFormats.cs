using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;

namespace BeamicPro.Bridge
{
    // Public SaveLoadSetup only. Presets are created by the licensed vendor UI,
    // stored locally, and bound to a camera family and explicit dimensions.
    internal sealed class CameraFormats
    {
        private readonly object app;
        private readonly DeviceProfile profile;
        private string source, originalSetup;
        private Dictionary<object, double> originalEgb;
        private Dictionary<string, object> originalProcessing;
        private bool originalAutoX;
        private double lastSwitchMs;
        public string Mode { get; private set; } = "unchanged";
        public int Factor => Mode == "binning" ? 2 : 1;
        public bool DimensionsVerified { get; private set; }
        public CameraFormats(object app, DeviceProfile profile) { this.app = app; this.profile = profile; Configured = CheckConfiguration(); }
        private object Read(string path) => VendorAccess.Value(app, path);
        private string Source => Convert.ToString(Read("DataSource.DataSource"), CultureInfo.InvariantCulture);
        public bool Configured { get; private set; }
        private bool CheckConfiguration() => profile.binningPresetVerified && !String.IsNullOrWhiteSpace(profile.formatSourcePrefix)
            && (Source ?? "").StartsWith(profile.formatSourcePrefix, StringComparison.Ordinal)
            && File.Exists(profile.binningSetupPath) && File.Exists(profile.fullFrameSetupPath)
            && profile.fullFrameWidth > 0 && profile.fullFrameHeight > 0
            && profile.fullFrameWidth % 2 == 0 && profile.fullFrameHeight % 2 == 0;
        private Dictionary<object, double> Egb() {
            object target = Read("EGB");
            var method = target.GetType().GetMethods().Concat(target.GetType().GetInterfaces().SelectMany(i => i.GetMethods()))
                .First(m => m.Name == "Get" && m.GetParameters().Length == 1 && m.GetParameters()[0].ParameterType.IsEnum);
            return Enum.GetValues(method.GetParameters()[0].ParameterType).Cast<object>()
                .ToDictionary(kind => kind, kind => Convert.ToDouble(method.Invoke(target, new[] { kind }), CultureInfo.InvariantCulture));
        }
        private void RestoreEgb(Dictionary<object, double> settings, bool autoX) {
            if (Source != source) throw new InvalidOperationException("Camera changed before EGB restoration");
            object calibration = Read("Calibration");
            VendorAccess.Call(calibration, "DisableAutoX");
            try {
                foreach (var value in settings) VendorAccess.Call(Read("EGB"), "Set", value.Key, value.Value);
                var current = Egb();
                foreach (var value in settings) {
                    double tolerance = Math.Max(1e-6, Math.Abs(value.Value) * 1e-6);
                    try {
                        double increment = Math.Abs(Convert.ToDouble(VendorAccess.Call(Read("EGB"), "Increment", value.Key)));
                        if (!Double.IsNaN(increment) && !Double.IsInfinity(increment)) tolerance = Math.Max(tolerance, increment);
                    } catch { }
                    if (Double.IsNaN(current[value.Key]) || Double.IsInfinity(current[value.Key]) || Math.Abs(current[value.Key] - value.Value) > tolerance)
                        throw new InvalidOperationException("Format EGB readback differs: " + value.Key + " requested=" + value.Value.ToString("R", CultureInfo.InvariantCulture)
                            + " actual=" + current[value.Key].ToString("R", CultureInfo.InvariantCulture) + " tolerance=" + tolerance.ToString("R", CultureInfo.InvariantCulture));
                }
            } finally {
                if (Source == source) VendorAccess.Call(calibration, autoX ? "EnableAutoX" : "DisableAutoX");
            }
            if (Convert.ToBoolean(Read("Calibration.AutoXIsEnabled")) != autoX) throw new InvalidOperationException("AutoX restoration failed");
        }
        private void Load(string path) {
            object status = VendorAccess.Call(Read("SaveLoadSetup"), "LoadSetup", Path.GetFullPath(path));
            if (!String.Equals(Convert.ToString(status), "SUCCESS", StringComparison.OrdinalIgnoreCase))
                throw new InvalidOperationException("Vendor LoadSetup failed: " + status);
            if (Source != source) throw new InvalidOperationException("Camera changed while loading format; acquisition remains paused");
            VendorAccess.Call(Read("DataSource"), "Stop");
        }
        public object Apply(string mode) {
            if (mode != "binning" && mode != "full") throw new ArgumentException("Format must be binning or full");
            Configured = CheckConfiguration();
            if (!Configured) throw new InvalidOperationException("当前相机缺少已核对的全幅/2×2 binning原生预设，请在设备配置中设置路径和相机型号。");
            if (source != null && Source != source) throw new InvalidOperationException("Selected camera changed; reconnect before switching format");
            if (mode == Mode) return Report();
            source = Source;
            if (!((string[])Read("DataSource.DataSourceList")).Contains(source, StringComparer.Ordinal))
                throw new InvalidOperationException("Selected camera disconnected; refusing format switch");
            VendorAccess.Call(Read("DataSource"), "Stop");
            bool autoX = Convert.ToBoolean(Read("Calibration.AutoXIsEnabled"));
            var settings = Egb();
            var processing = new Dictionary<string, object>();
            foreach (string path in new[] { "BloomingCorrection.Enabled", "Processor.Averaging", "Processor.Summing" }) {
                try { processing[path] = Read(path); } catch { }
            }
            if (originalSetup == null) {
                string directory = String.IsNullOrWhiteSpace(profile.formatStateDirectory)
                    ? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "beamic-pro", "camera-formats")
                    : profile.formatStateDirectory;
                Directory.CreateDirectory(directory);
                string path = Path.Combine(directory, "original-" + Guid.NewGuid().ToString("N") + ".bgSetup");
                var status = VendorAccess.Call(Read("SaveLoadSetup"), "SaveSetup", path);
                if (Convert.ToString(status) != "SUCCESS" || !File.Exists(path)) throw new InvalidOperationException("Could not save original vendor setup");
                originalSetup = path; originalEgb = settings; originalAutoX = autoX; originalProcessing = processing;
            }
            var watch = Stopwatch.StartNew();
            try {
                VendorAccess.Call(Read("Calibration"), "DisableAutoX");
                Load(mode == "binning" ? profile.binningSetupPath : profile.fullFrameSetupPath);
                foreach (var item in processing) {
                    if (!Equals(Read(item.Key), item.Value)) VendorAccess.Set(app, item.Key, item.Value);
                    if (!Equals(Read(item.Key), item.Value)) throw new InvalidOperationException("Processing changed at " + item.Key);
                }
                // Do not re-enable Ultracal after a resolution change: its calibration
                // is invalidated by the vendor and must be independently revalidated.
                RestoreEgb(settings, autoX);
                Mode = mode; DimensionsVerified = false;
                lastSwitchMs = watch.Elapsed.TotalMilliseconds;
                return Report();
            } catch {
                if (Source == source) { try { RestoreEgb(settings, autoX); } catch { } }
                throw;
            }
        }
        public bool AcceptDimensions(int width, int height) {
            if (Mode == "unchanged") return true;
            bool match = width == profile.fullFrameWidth / Factor && height == profile.fullFrameHeight / Factor;
            DimensionsVerified = match;
            return match;
        }
        public object Report() => new {
            configured = Configured, mode = Mode, binning = Factor,
            expected_width = Mode == "unchanged" ? 0 : profile.fullFrameWidth / Factor,
            expected_height = Mode == "unchanged" ? 0 : profile.fullFrameHeight / Factor,
            dimensions_verified = DimensionsVerified, full_field_of_view = Mode != "unchanged",
            switch_settings_ms = lastSwitchMs, original_setup = originalSetup,
            calibration_note = "Resolution changes require matching metrology verification and calibration"
        };
        public object Restore() {
            if (originalSetup == null) return new { restored = true, changed = false };
            if (Source != source || !((string[])Read("DataSource.DataSourceList")).Contains(source, StringComparer.Ordinal))
                return new { restored = false, reason = "Original camera disconnected or selection changed; setup not applied to another camera" };
            Load(originalSetup);
            foreach (var item in originalProcessing)
                if (!Equals(Read(item.Key), item.Value)) VendorAccess.Set(app, item.Key, item.Value);
            RestoreEgb(originalEgb, originalAutoX);
            return new { restored = true, changed = true, source, original_setup = originalSetup, auto_x = originalAutoX };
        }
    }
}
