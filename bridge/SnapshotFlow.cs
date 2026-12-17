using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO.MemoryMappedFiles;
using System.Runtime.InteropServices;
using System.Threading;

namespace BeamicPro.Bridge
{
    // No lock here is held while calling vendor code or waiting for a callback.
    internal sealed class SnapshotGate
    {
        private readonly object sync = new object();
        private readonly ManualResetEventSlim idle = new ManualResetEventSlim(true);
        private bool open;
        private bool active;
        public bool TryEnter() {
            lock (sync) {
                if (!open || active) return false;
                active = true; idle.Reset(); return true;
            }
        }
        public void Leave() { lock (sync) { active = false; idle.Set(); } }
        public void Close(int timeoutMs = 3000) {
            lock (sync) { open = false; }
            if (!idle.Wait(timeoutMs)) throw new TimeoutException("Callback did not finish; bridge must be isolated, not disposed under a live callback");
        }
        public void Open() { lock (sync) { open = true; } }
    }

    internal sealed class NativeSnapshot
    {
        public Array Pixels;
        public int Width, Height;
        public long EventId, SnapshotId, Generation;
        public double CopyMs, CallbackMs;
        public string Marker, Coordinate, Source, Status;
        public bool Quantitative;
        public double? ExposureUs;
        public long ExposureEpoch;
        public int? NormalizationDivisor;
        public Dictionary<string, object> Metadata;
        public RasterLease Lease;
        public void ReleasePixels() {
            Interlocked.Exchange(ref Lease, null)?.Dispose();
            Pixels = null;
        }
    }

    internal sealed class SnapshotMailbox
    {
        private NativeSnapshot pending;
        public long Replaced;
        public void Put(NativeSnapshot value) {
            var old = Interlocked.Exchange(ref pending, value);
            if (old != null) { Interlocked.Increment(ref Replaced); old.ReleasePixels(); }
        }
        public NativeSnapshot Take() => Interlocked.Exchange(ref pending, null);
        public void Clear() { Interlocked.Exchange(ref pending, null)?.ReleasePixels(); }
    }

    internal sealed class RasterLease : IDisposable
    {
        private OwnedRasterPool pool;
        public readonly int[] Pixels;
        internal RasterLease(OwnedRasterPool pool, int[] pixels) { this.pool = pool; Pixels = pixels; }
        public void Dispose() { Interlocked.Exchange(ref pool, null)?.Return(Pixels); }
    }

    // Only callback-owned copies enter this pool. SDK-returned arrays are
    // never retained/reused, and publishers own their lease until completion.
    internal sealed class OwnedRasterPool
    {
        private readonly object sync = new object();
        private readonly Stack<int[]> available = new Stack<int[]>();
        private int length, inUse;
        private long allocated, reused;
        public RasterLease Copy(int[] source, int width, int height) {
            NativeRaster.Validate(source, width, height);
            int[] target;
            lock (sync) {
                if (length != source.Length) { available.Clear(); length = source.Length; }
                if (available.Count > 0) { target = available.Pop(); reused++; }
                else { target = new int[length]; allocated++; }
                inUse++;
            }
            var lease = new RasterLease(this, target);
            try { Buffer.BlockCopy(source, 0, target, 0, Buffer.ByteLength(source)); }
            catch { lease.Dispose(); throw; }
            return lease;
        }
        internal void Return(int[] pixels) {
            lock (sync) {
                inUse--;
                if (pixels.Length == length && available.Count < 3) available.Push(pixels);
            }
        }
        public object Report() {
            lock (sync) { return new { allocated, reused, in_use = inUse, retained = available.Count,
                                      retained_limit = 3, raster_length = length }; }
        }
    }

    internal static class NativeRaster
    {
        // EGB.Increment is a UI increment, not a proven hardware lattice.
        // Only the preview setter tolerates small device rounding; it returns
        // the actual readback and never certifies exposure/frame association.
        public static double PreviewExposureTolerance(double requested, double minimum, double increment) {
            return Math.Max(Math.Max(.001, requested * .005), Math.Min(increment / 2, minimum));
        }
        // A setting at RangeMax may round to the next physical camera step.
        // Do not accept an out-of-range readback. Probe inward by a bounded
        // amount, then validate the actual setting again with the same limits.
        public static double? PreviewExposureInwardRetry(double request, double actual, double minimum, double maximum, double tolerance) {
            if (Double.IsNaN(actual) || Double.IsInfinity(actual) || actual <= 0) return null;
            double next;
            if (actual > maximum && actual - maximum <= tolerance)
                next = Math.Max(minimum, request - Math.Max(10, actual - maximum + 1));
            else if (actual < minimum && minimum - actual <= tolerance)
                next = Math.Min(maximum, request + Math.Max(10, minimum - actual + 1));
            else return null;
            return Math.Abs(next - request) > .000001 ? (double?)next : null;
        }
        // Nominal ADC reference for preview control only, never metrology.
        public static double? PreviewCeiling(int bits, bool baselineCalibrated, bool frameCalibrated,
                                              double baselineOffset, int summing) {
            if (bits < 1 || bits > 24 || baselineCalibrated || frameCalibrated
                || baselineOffset != 0 || summing < 0 || summing > 1) return null;
            return Math.Pow(2, bits) - 1;
        }
        public static int NormalizationDivisor(int[] raw, int sampleIndex, double sample) {
            if (sampleIndex < 0 || sampleIndex >= raw.Length || raw[sampleIndex] == 0
                || Double.IsNaN(sample) || Double.IsInfinity(sample) || sample == 0)
                throw new InvalidOperationException("A nonzero public double sample is required");
            for (int shift = 0; shift < 32; shift++) {
                int candidate = 1 << shift;
                if ((double)raw[sampleIndex] / candidate == sample) return candidate;
            }
            throw new InvalidOperationException("Frame normalization is not an exact supported power of two");
        }
        public static double[] Reconstruct(int[] raw, int sampleIndex, double sample, out int divisor) {
            divisor = NormalizationDivisor(raw, sampleIndex, sample);
            var result = new double[raw.Length];
            for (int i = 0; i < raw.Length; i++) result[i] = (double)raw[i] / divisor;
            return result;
        }
        public static bool ExactlyEqual(double[] first, double[] second) {
            if (first == null || second == null || first.Length != second.Length) return false;
            for (int i = 0; i < first.Length; i++)
                if (BitConverter.DoubleToInt64Bits(first[i]) != BitConverter.DoubleToInt64Bits(second[i])) return false;
            return true;
        }
        public static void Validate(Array source, int width, int height) {
            if (source == null || width <= 0 || height <= 0 || (long)width * height > 50000000
                || source.Length != (long)width * height || source.Rank < 1 || source.Rank > 2
                || (source.Rank == 2 && (source.GetLength(0) != height || source.GetLength(1) != width)))
                throw new InvalidOperationException("Invalid Height x Width raster; layout needs verification");
            Dtype(source.GetType().GetElementType()); // Reject nonnumeric/object arrays before copying.
        }
        public static Array Own(Array source, int width, int height) {
            Validate(source, width, height);
            return (Array)source.Clone();
        }
        public static string Dtype(Type type) {
            if (type == typeof(double)) return "<f8";
            if (type == typeof(float)) return "<f4";
            if (type == typeof(int)) return "<i4";
            if (type == typeof(uint)) return "<u4";
            if (type == typeof(short)) return "<i2";
            if (type == typeof(ushort)) return "<u2";
            if (type == typeof(byte)) return "|u1";
            if (type == typeof(sbyte)) return "|i1";
            if (type == typeof(long)) return "<i8";
            if (type == typeof(ulong)) return "<u8";
            throw new InvalidOperationException("Unsupported numeric element type: " + type.FullName);
        }
        public static double[] Range(Array array, int? normalizationDivisor = null) {
            double minimum = Double.PositiveInfinity, maximum = Double.NegativeInfinity;
            if (array is int[] integers) {
                // Avoid boxing every pixel on the compact transport path.
                int low = Int32.MaxValue, high = Int32.MinValue;
                for (int i = 0; i < integers.Length; i++) {
                    int value = integers[i];
                    if (value < low) low = value;
                    if (value > high) high = value;
                }
                int divisor = normalizationDivisor ?? 1;
                if (divisor == 0) throw new InvalidOperationException("Zero normalization divisor");
                double first = (double)low / divisor, last = (double)high / divisor;
                minimum = Math.Min(first, last); maximum = Math.Max(first, last);
            } else if (array is double[] doubles) {
                if (normalizationDivisor.HasValue) throw new InvalidOperationException("Normalization requires an int32 raster");
                for (int i = 0; i < doubles.Length; i++) {
                    double value = doubles[i];
                    if (Double.IsNaN(value) || Double.IsInfinity(value)) throw new InvalidOperationException("Nonfinite pixels");
                    if (value < minimum) minimum = value;
                    if (value > maximum) maximum = value;
                }
            } else {
                foreach (var item in array) {
                    double value = Convert.ToDouble(item);
                    if (Double.IsNaN(value) || Double.IsInfinity(value)) throw new InvalidOperationException("Nonfinite pixels");
                    minimum = Math.Min(minimum, value); maximum = Math.Max(maximum, value);
                }
            }
            return new[] { minimum, maximum };
        }
        // Copy the owned primitive raster directly, retaining its exact dtype and bits.
        // The handle and pin are held only for the duration of this bounded copy.
        public static unsafe void Write(MemoryMappedViewAccessor target, long offset, Array pixels) {
            Dtype(pixels.GetType().GetElementType());
            long bytes = Buffer.ByteLength(pixels);
            if (offset < 0 || offset > target.Capacity - bytes) throw new ArgumentOutOfRangeException(nameof(offset));
            var pinned = GCHandle.Alloc(pixels, GCHandleType.Pinned);
            byte* destination = null;
            try {
                target.SafeMemoryMappedViewHandle.AcquirePointer(ref destination);
                Buffer.MemoryCopy(pinned.AddrOfPinnedObject().ToPointer(),
                    destination + target.PointerOffset + offset, target.Capacity - offset, bytes);
            } finally {
                if (destination != null) target.SafeMemoryMappedViewHandle.ReleasePointer();
                pinned.Free();
            }
        }
        public static double Ms(long ticks) => ticks * 1000.0 / Stopwatch.Frequency;
    }
}
