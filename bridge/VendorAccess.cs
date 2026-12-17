using System;
using System.Collections.Generic;
using System.Collections.Concurrent;
using System.Globalization;
using System.Linq;
using System.Reflection;
using System.Linq.Expressions;

namespace BeamicPro.Bridge
{
    // This adapter is also exercised against a fake BeamMic-shaped API, without vendor DLLs.
    internal static class VendorAccess
    {
        // Cache executable public-member bindings, never vendor objects or
        // values. The caller still supplies the current frame on every read.
        internal sealed class Reader
        {
            private sealed class Bindings {
                public readonly ConcurrentDictionary<string, Func<object, object>> Getters = new ConcurrentDictionary<string, Func<object, object>>();
                public readonly ConcurrentDictionary<string, Func<object, object[], object>> Methods = new ConcurrentDictionary<string, Func<object, object[], object>>();
            }
            private static readonly ConcurrentDictionary<Type, Bindings> bindings = new ConcurrentDictionary<Type, Bindings>();
            public bool Optimized = true;

            internal object Get(object target, string name) {
                var type = target.GetType();
                var members = bindings.GetOrAdd(type, _ => new Bindings());
                return members.Getters.GetOrAdd(name, _ => BindGetter(type, name))(target);
            }

            private static Func<object, object> BindGetter(Type type, string name) {
                var property = type.GetProperty(name) ?? type.GetInterfaces().Select(i => i.GetProperty(name)).FirstOrDefault(p => p != null);
                if (property == null) throw new MissingMemberException(type.FullName, name);
                try {
                    var target = Expression.Parameter(typeof(object), "target");
                    var get = Expression.Property(Expression.Convert(target, property.DeclaringType), property);
                    return Expression.Lambda<Func<object, object>>(Expression.Convert(get, typeof(object)), target).Compile();
                } catch {
                    // Some installed proxy types may not support a compiled
                    // call. Reuse the public metadata with normal reflection.
                    return target => property.GetValue(target, null);
                }
            }

            public object Value(object root, string path) {
                if (!Optimized) return VendorAccess.Value(root, path);
                if (String.IsNullOrWhiteSpace(path)) throw new InvalidOperationException("No member path configured");
                object value = root;
                foreach (string name in path.Split('.')) {
                    if (value == null) throw new InvalidOperationException("Null at " + path);
                    value = Get(value, name);
                }
                return value;
            }

            public object Call(object target, string name, params object[] arguments) {
                if (!Optimized) return VendorAccess.Call(target, name, arguments);
                var type = target.GetType();
                var members = bindings.GetOrAdd(type, _ => new Bindings());
                string key = name + "/" + arguments.Length;
                return members.Methods.GetOrAdd(key, _ => BindMethod(type, name, arguments.Length))(target, arguments);
            }

            private static Func<object, object[], object> BindMethod(Type type, string name, int count) {
                var method = type.GetMethods().Concat(type.GetInterfaces().SelectMany(i => i.GetMethods()))
                    .FirstOrDefault(m => m.Name == name && m.GetParameters().Length == count);
                if (method == null) throw new MissingMethodException(type.FullName, name);
                try {
                    var target = Expression.Parameter(typeof(object), "target");
                    var args = Expression.Parameter(typeof(object[]), "arguments");
                    var parameters = method.GetParameters();
                    var call = Expression.Call(Expression.Convert(target, method.DeclaringType), method,
                        parameters.Select((p, i) => Expression.Convert(Expression.ArrayIndex(args, Expression.Constant(i)), p.ParameterType)));
                    Expression body = method.ReturnType == typeof(void)
                        ? (Expression)Expression.Block(call, Expression.Constant(null, typeof(object)))
                        : Expression.Convert(call, typeof(object));
                    return Expression.Lambda<Func<object, object[], object>>(body, target, args).Compile();
                } catch {
                    return (target, args) => method.Invoke(target, args);
                }
            }
        }

        // Lifetime is one accepted callback. Intermediate SDK objects and
        // values cannot leak into another frame, source or control generation.
        internal sealed class ReadScope
        {
            private readonly Reader reader;
            private readonly object root;
            private readonly Dictionary<string, object> values = new Dictionary<string, object>();
            public int PropertyReads, CacheHits;
            public ReadScope(Reader reader, object root) { this.reader = reader; this.root = root; }
            public void Seed(string path, object value) { values[path] = value; }
            public object Value(string path) {
                if (String.IsNullOrWhiteSpace(path)) throw new InvalidOperationException("No member path configured");
                object value = root;
                string prefix = "";
                foreach (string name in path.Split('.')) {
                    prefix = prefix.Length == 0 ? name : prefix + "." + name;
                    if (values.TryGetValue(prefix, out var cached)) { value = cached; CacheHits++; }
                    else {
                        if (value == null) throw new InvalidOperationException("Null at " + path);
                        value = reader.Get(value, name);
                        values[prefix] = value;
                        PropertyReads++;
                    }
                }
                return value;
            }
        }

        public static object Call(object target, string name, params object[] arguments) {
            var method = target.GetType().GetMethods().Concat(target.GetType().GetInterfaces().SelectMany(i => i.GetMethods()))
                .FirstOrDefault(m => m.Name == name && m.GetParameters().Length == arguments.Length);
            if (method == null) throw new MissingMethodException(target.GetType().FullName, name);
            return method.Invoke(target, arguments);
        }
        public static void Set(object root, string path, object value) {
            int dot = path.LastIndexOf('.');
            object target = dot < 0 ? root : Value(root, path.Substring(0, dot));
            string name = dot < 0 ? path : path.Substring(dot + 1);
            var type = target.GetType();
            var property = type.GetProperty(name) ?? type.GetInterfaces().Select(i => i.GetProperty(name)).FirstOrDefault(p => p != null);
            if (property == null || !property.CanWrite) throw new MissingMemberException(type.FullName, name);
            property.SetValue(target, Convert.ChangeType(value, property.PropertyType, CultureInfo.InvariantCulture), null);
        }
        public static object Value(object root, string path)
        {
            if (String.IsNullOrWhiteSpace(path)) throw new InvalidOperationException("No member path configured");
            object value = root;
            foreach (var name in path.Split('.')) {
                if (value == null) throw new InvalidOperationException("Null at " + path);
                var type = value.GetType();
                var property = type.GetProperty(name) ?? type.GetInterfaces().Select(i => i.GetProperty(name)).FirstOrDefault(p => p != null);
                if (property == null) throw new MissingMemberException(type.FullName, name);
                value = property.GetValue(value, null);
            }
            return value;
        }

        public static string Token(object value)
        {
            if (value == null) throw new InvalidOperationException("Null frame marker");
            var type = value.GetType();
            if (!(value is Guid || value is string || value is byte || value is sbyte || value is short || value is ushort
                  || value is int || value is uint || value is long || value is ulong))
                throw new InvalidOperationException("Unsupported frame marker type: " + type.FullName);
            var text = Convert.ToString(value, CultureInfo.InvariantCulture);
            if (String.IsNullOrWhiteSpace(text)) throw new InvalidOperationException("Empty frame marker");
            return type.FullName + ":" + text;
        }

        public static Dictionary<string, object> Describe(object root, IEnumerable<string> paths)
        {
            var result = new Dictionary<string, object>();
            foreach (var path in paths.Where(p => !String.IsNullOrWhiteSpace(p)).Distinct()) {
                try {
                    var value = Value(root, path);
                    object summary;
                    if (value is Array array) {
                        // Never serialize raster data into diagnostic reports.
                        summary = new { rank = array.Rank, length = array.Length,
                            dimensions = Enumerable.Range(0, array.Rank).Select(array.GetLength).ToArray(),
                            element_type = array.GetType().GetElementType().FullName };
                    } else if (value == null || value is string || value is bool || value is Guid || value.GetType().IsEnum
                               || value.GetType().IsPrimitive || value is decimal) {
                        summary = value == null ? null : Convert.ToString(value, CultureInfo.InvariantCulture);
                    } else { summary = "object; properties/methods listed separately"; }
                    result[path] = new { available = true, type = value?.GetType().FullName, value = summary };
                } catch (Exception error) {
                    result[path] = new { available = false, error = error.GetBaseException().Message };
                }
            }
            return result;
        }

        public static Dictionary<string, string[]> Methods(object root, IEnumerable<string> paths)
        {
            var result = new Dictionary<string, string[]>();
            foreach (var path in paths.Distinct()) {
                try {
                    var type = Value(root, path).GetType();
                    result[path] = type.GetMethods().Concat(type.GetInterfaces().SelectMany(i => i.GetMethods()))
                        .Where(m => !m.IsSpecialName && m.DeclaringType != typeof(object))
                        .Select(m => m.ReturnType.FullName + " " + m.Name + "(" + String.Join(", ",
                            m.GetParameters().Select(p => p.ParameterType.FullName + " " + p.Name)) + ")")
                        .Distinct().OrderBy(s => s).ToArray();
                } catch { result[path] = new string[0]; }
            }
            return result;
        }

        public static float[] Raster(Array array, int width, int height)
        {
            if (width <= 0 || height <= 0 || (long)width * height > 50000000)
                throw new InvalidOperationException("Invalid numeric image dimensions");
            if (array == null || array.Length != (long)width * height || array.Rank < 1 || array.Rank > 2
                || (array.Rank == 2 && (array.GetLength(0) != height || array.GetLength(1) != width)))
                throw new InvalidOperationException("Image array shape does not match Height x Width; orientation must be verified");
            var type = array.GetType().GetElementType();
            if (!(type == typeof(double) || type == typeof(float) || type == typeof(byte) || type == typeof(sbyte)
                  || type == typeof(short) || type == typeof(ushort) || type == typeof(int) || type == typeof(uint)
                  || type == typeof(long) || type == typeof(ulong)))
                throw new InvalidOperationException("Image member is not a numeric raster");
            var values = new float[array.Length];
            // Optimized common SDK cases, with finite checks after float conversion.
            if (array is double[] doubles) {
                for (int i = 0; i < values.Length; i++) values[i] = (float)doubles[i];
            } else if (array is float[] floats) {
                Array.Copy(floats, values, values.Length);
            } else {
                int i = 0;
                foreach (var item in array) values[i++] = Convert.ToSingle(item, CultureInfo.InvariantCulture);
            }
            if (values.Any(v => Single.IsNaN(v) || Single.IsInfinity(v)))
                throw new InvalidOperationException("Nonfinite or overflowing pixels");
            return values;
        }
    }
}
