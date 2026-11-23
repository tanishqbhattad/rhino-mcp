using System;
using System.Linq;
using Newtonsoft.Json.Linq;

namespace RhinoAIBridge
{
    // Dispatch is called on Rhino's UI thread. Each nested batch dispatch gets a
    // separate scope and restores its parent, including when a handler throws.
    public sealed class AdjustmentCollector : IDisposable
    {
        [ThreadStatic] private static AdjustmentCollector _current;
        private readonly AdjustmentCollector _parent;
        private readonly JArray _items = new JArray();
        private readonly JObject _supplied;
        private readonly JArray _warnings = new JArray();
        private readonly JArray _alternatives = new JArray();

        public static void Warn(string message, JArray alternatives)
        {
            if (_current == null) return;
            if (!_current._warnings.Any(x => x.ToString() == message)) _current._warnings.Add(message);
            foreach (var path in alternatives)
                if (!_current._alternatives.Any(x => JToken.DeepEquals(x, path))) _current._alternatives.Add(path.DeepClone());
        }

        private AdjustmentCollector(JObject supplied)
        {
            _parent = _current;
            _supplied = supplied ?? new JObject();
            _current = this;
        }

        public static AdjustmentCollector Begin(JObject supplied) => new AdjustmentCollector(supplied);
        public void Dispose() => _current = _parent;

        public static T Record<T>(string param, object requested, T used, string reason)
        {
            var before = requested == null ? JValue.CreateNull() : JToken.FromObject(requested);
            var after = used == null ? JValue.CreateNull() : JToken.FromObject(used);
            bool numeric = (before.Type == JTokenType.Integer || before.Type == JTokenType.Float)
                && (after.Type == JTokenType.Integer || after.Type == JTokenType.Float);
            bool equal = numeric ? before.ToObject<double>().Equals(after.ToObject<double>()) : JToken.DeepEquals(before, after);
            if (before.Type == JTokenType.String && after.Type == JTokenType.String)
                equal = string.Equals(before.ToString().Trim(), after.ToString().Trim(), StringComparison.OrdinalIgnoreCase);
            if (_current != null && !equal)
            {
                var item = new JObject { ["param"] = param, ["requested"] = before,
                    ["used"] = after, ["reason"] = reason };
                var prior = _current._items.OfType<JObject>().LastOrDefault(x =>
                    x["param"]?.ToString() == param && JToken.DeepEquals(x["requested"], before));
                if (prior == null) _current._items.Add(item);
                else if (!JToken.DeepEquals(prior["used"], after))
                {
                    prior["used"] = after;
                    prior["reason"] = prior["reason"] + "; " + reason;
                }
            }
            return used;
        }

        public static T Supplied<T>(JObject p, string name, T used, string reason)
        {
            if (p?[name] != null && p[name].Type != JTokenType.Null)
                return Record(name, p[name], used, reason);
            return used;
        }

        public static int ClampParam(JObject p, string name, int fallback, int min, int max) =>
            Supplied(p, name, ClampValue(p?[name]?.ToObject<int>() ?? fallback, min, max), "Clamped to supported range");
        public static double ClampParam(JObject p, string name, double fallback, double min, double max) =>
            Supplied(p, name, Math.Clamp(p?[name]?.ToObject<double>() ?? fallback, min, max), "Clamped to supported range");
        public static int ClampValue(int value, int min, int max) => Math.Clamp(value, min, max);

        public static int IntParam(JObject p, string name, int fallback) =>
            Supplied(p, name, p?[name]?.ToObject<int>() ?? fallback, "Rounded/coerced to an integer");
        public static int? NullableIntParam(JObject p, string name) =>
            p?[name] == null ? null : (int?)IntParam(p, name, 0);

        public JObject Complete(JObject result)
        {
            if (result == null) return result;
            foreach (var field in new[] { "warnings", "alternatives" })
            {
                var items = result[field] as JArray ?? new JArray();
                foreach (var item in field == "warnings" ? _warnings : _alternatives)
                    if (!items.Any(x => JToken.DeepEquals(x, item))) items.Add(item.DeepClone());
                if (items.Count > 0) result[field] = items;
            }
            // Only caller values are eligible, even if an internal helper constructs p.
            var eligible = _items.Where(item => HasValue(_supplied, item["param"]?.ToString(), item["requested"])).ToList();
            var merged = result["adjusted"] as JArray ?? new JArray();
            foreach (var item in eligible)
                if (!merged.Any(x => JToken.DeepEquals(x, item))) merged.Add(item);
            if (merged.Count > 0) result["adjusted"] = merged;
            return result;
        }

        private static bool HasValue(JToken root, string name, JToken value)
        {
            if (root is JObject obj)
            {
                if (obj[name] != null && JToken.DeepEquals(obj[name], value)) return true;
                return obj.Properties().Any(p => HasValue(p.Value, name, value));
            }
            return root is JArray arr && arr.Any(t => HasValue(t, name, value));
        }
    }
}
