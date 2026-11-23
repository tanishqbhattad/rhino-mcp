using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;

namespace RhinoAIBridge
{
    public static class ResultSuggestions
    {
        // Pure edit distance, shared by layer, plugin command and Rhino command suggestions.
        public static int Distance(string a, string b)
        {
            a = (a ?? "").ToLowerInvariant(); b = (b ?? "").ToLowerInvariant();
            var row = Enumerable.Range(0, b.Length + 1).ToArray();
            for (int i = 1; i <= a.Length; i++)
            {
                int previous = row[0]; row[0] = i;
                for (int j = 1; j <= b.Length; j++)
                {
                    int saved = row[j];
                    row[j] = Math.Min(Math.Min(row[j] + 1, row[j - 1] + 1), previous + (a[i - 1] == b[j - 1] ? 0 : 1));
                    previous = saved;
                }
            }
            return row[b.Length];
        }

        private static string Leaf(string s)
        {
            return (s ?? "").Split(new[] { "::" }, StringSplitOptions.None).Last();
        }

        public static JArray Closest(string requested, IEnumerable<string> choices, bool layers = false)
        {
            return new JArray(choices.Distinct(StringComparer.OrdinalIgnoreCase)
                .OrderBy(s => layers ? Math.Min(Distance(requested, s), Distance(Leaf(requested), Leaf(s))) : Distance(requested, s))
                .ThenBy(s => Distance(requested, s)).ThenBy(s => s, StringComparer.OrdinalIgnoreCase).Take(5));
        }

        public static JArray CloseLayers(string requested, IEnumerable<string> choices)
        {
            // One edit only; changing a numbered layer (Layer 01 -> Layer 02) is intentional.
            if (string.IsNullOrWhiteSpace(requested) || requested.Trim().Length < 4) return new JArray();
            string digits = new string(requested.Where(char.IsDigit).ToArray());
            return new JArray(Closest(requested, choices, layers: true).Where(path =>
                Distance(requested, path.ToString()) == 1 &&
                new string(path.ToString().Where(char.IsDigit).ToArray()) == digits));
        }

        public static void Section(JObject result, JArray warnings, string name, Func<JToken> read)
        {
            try { result[name] = read(); }
            catch (Exception e) { warnings.Add(name + ": " + e.Message); }
        }
    }
}
