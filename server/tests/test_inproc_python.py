"""In-process CPython contracts; native Script Editor execution needs live Rhino 8."""

from __future__ import annotations

import json
import os
import re
import sys
import textwrap
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parent.parent.parent / "plugin"

# Skip comments and raw strings before matching ordinary C# strings. Preserve
# offsets so findings identify the original source line, including indirect calls.
_CS_PART = re.compile(
    r'(?P<raw>\$*""".*?"""(?!"))|(?P<string>\$?@"(?:""|[^"])*"|\$?"(?:\\.|[^"\\])*")'
    r'|(?P<comment>//[^\n]*|/\*.*?\*/)',
    re.DOTALL,
)


def scan_run_script_literals(source: str) -> list[tuple[int, str]]:
    """Check literal command/option words, following local string/var assignments.

    Quoted paths, interpolation data and numeric arguments are not Rhino tokens.
    Caller-provided macros (RunCommand's p["command"]) have no static literal.
    """
    parts = list(_CS_PART.finditer(source))
    masked = list(source)
    strings = {}
    for part in parts:
        if part.lastgroup in ("string", "raw"):
            strings[part.start()] = part.group()
        masked[part.start():part.end()] = " " * (part.end() - part.start())
    code = "".join(masked)
    findings = []
    for call in re.finditer(r"\bRunScript\s*\(", code):
        start = call.end()
        while source[start].isspace():
            start += 1
        if start not in strings:
            name = re.match(r"[A-Za-z_]\w*", source[start:])
            if not name:
                continue
            assignments = list(re.finditer(
                rf"\b(?:string|var)\s+{re.escape(name[0])}\s*=\s*", code[:call.start()]
            ))
            if not assignments:
                continue
            start = assignments[-1].start()
            start = source.index("=", start) + 1
            while source[start].isspace():
                start += 1
        if start not in strings:
            continue
        # Include literal fragments concatenated with a runtime path variable.
        end = code.find(";", start)
        fragments = [literal for pos, literal in strings.items() if start <= pos < end]
        macro = ""
        for literal in fragments:
            if '"""' in literal[:6]:
                value = textwrap.dedent(literal.lstrip("$")[3:-3].strip("\n"))
            elif literal.startswith(('@"', '$@"')):
                value = literal[literal.index('"') + 1:-1].replace('""', '"')
            else:
                value = json.loads(literal.removeprefix("$"))
            if literal.startswith("$"):
                value = re.sub(r"\{[^{}]*\}", "<data>", value)
            macro += value
        for token in re.findall(r'"[^"]*"|[^\s]+', macro):
            if token.startswith(('"', "<")) or not re.match(r"[!_-]*[A-Za-z_]", token):
                continue
            if not token.lstrip("!").startswith("_"):
                findings.append((source.count("\n", 0, start) + 1, token))
    return findings


@pytest.mark.parametrize("macro, expected", [
    ('-ScriptEditor Run "C:/a b/run.py"', ["-ScriptEditor", "Run"]),
    ('_-Export "C:/a b/model.3dm" Enter _Yes', ["Enter"]),
    ('-_Export "C:/model.3dm" _Enter', ["-_Export"]),
    ('_-ScriptEditor _Run "C:/a b/run.py"', []),
    ('_SelNone _-Export "C:/model.3dm" _Enter _Yes', []),
])
def test_locale_scanner_detects_unprefixed_commands_and_options(macro, expected):
    literal = json.dumps(macro)
    for source in (
        f"RhinoApp.RunScript({literal}, false);",
        f"string cmd = {literal};\nRhinoApp.RunScript(cmd, false);",
        f"var script = ${literal};\nRhinoApp.RunScript(script, false);",
        f'RhinoApp.RunScript("""{macro}""", false);',
        'RhinoApp.RunScript(@"' + macro.replace('"', '""') + '", false);',
    ):
        assert [token for _, token in scan_run_script_literals(source)] == expected


def test_all_plugin_run_script_literals_use_english_tokens():
    findings = []
    for path in sorted(PLUGIN.glob("*.cs")):
        for line, token in scan_run_script_literals(path.read_text(encoding="utf-8")):
            findings.append(f"{path.name}:{line}: {token}")
    assert not findings, "Locale-dependent RunScript tokens: " + ", ".join(findings)


def _source() -> str:
    return (PLUGIN / "CommandHandler.cs").read_text(encoding="utf-8")


def test_python3_is_registered_as_a_mutating_developer_command():
    source = _source()
    dispatch = source.split("_commands = new Dictionary", 1)[1].split("\n            };", 1)[0]
    assert '["run_python3"] = W(RunPython3)' in dispatch
    readonly = source.split("HashSet<string> ReadOnlyCommands", 1)[1].split("};", 1)[0]
    assert '"run_python3"' not in readonly
    guarded = source.split("HashSet<string> CodeExecCommands", 1)[1].split("};", 1)[0]
    assert '"run_python3"' in guarded


def test_python3_runs_synchronously_and_requires_a_result_file():
    body = _source().split("JObject RunPython3(", 1)[1].split("JObject ExecuteScript(", 1)[0]
    assert 'RhinoApp.RunScript("_-ScriptEditor _Run \\"" + runnerPath + "\\"", false)' in body
    assert "UiDispatcher.Invoke" not in body
    assert 'new UTF8Encoding(false)' in body
    assert 'File.WriteAllText(runnerPath, Python3Runner(userPath, resultPath), utf8)' in body
    missing = body.split("if (!File.Exists(resultPath))", 1)[1].split("\n                else", 1)[0]
    assert '"PY3_NO_RESULT"' in missing and '"command_window"' in missing
    assert "CommandWindowCaptureEnabled = true" in body
    assert "finally { RhinoApp.CommandWindowCaptureEnabled = wasCapturing; }" in body
    assert ".TakeLast(40)" in body
    assert '"CPython 3 (in-process)"' in body and '"PY3_SCRIPT_ERROR"' in body
    assert "outputCap = 50_000" in body and 'result["output_truncated"] = true' in body
    assert 'if (!keep)' in body and 'Directory.Delete(work, true)' in body
    assert 'result["script_path"] = userPath' in body


def _runner(user: Path, result: Path) -> str:
    template = _source().split('static string Python3Runner', 1)[1].split('$$"""\n', 1)[1]
    template = textwrap.dedent(template.split('\n            """;', 1)[0])
    assert template.splitlines()[0] == "#! python3"
    assert "tb_next" in template and "os.replace" in template
    assert "finally:\n    sys.stdout = " in template
    for param, value in (("userPath", user), ("resultPath", result)):
        template = template.replace(
            "{{JsonConvert.SerializeObject(" + param + ")}}",
            json.dumps(str(value), ensure_ascii=False),
        )
    return template


@pytest.mark.parametrize("code, ok, exit_code, error", [
    ('import sys\nprint("hello")\nprint("warning", file=sys.stderr)', True, None, None),
    ('assert __name__ == "__main__"\nprint(__file__)', True, None, None),
    ('raise SystemExit(0)', True, 0, None),
    ('raise SystemExit(None)', True, None, None),
    ('raise SystemExit(7)', False, 7, "SystemExit: 7"),
    ('raise SystemExit("stop")', False, "stop", "SystemExit: 'stop'"),
    ('def fail():\n    raise ValueError("bad")\nfail()', False, None, "ValueError: bad"),
    ('if:', False, None, "SyntaxError"),
    ('raise KeyboardInterrupt()', False, None, "KeyboardInterrupt"),
])
def test_embedded_harness_semantics(tmp_path, monkeypatch, code, ok, exit_code, error):
    work = tmp_path / "apostrophe's space café"
    work.mkdir()
    user, result = work / "script.py", work / "result.json"
    user.write_text(code, encoding="utf-8")
    runner = _runner(user, result)
    replace = os.replace
    replaced = []

    def atomic_replace(src, dst):
        assert src == str(result) + ".tmp" and dst == str(result)
        assert not result.exists()
        assert json.loads(Path(src).read_text(encoding="utf-8"))["ok"] == ok
        replaced.append(True)
        replace(src, dst)

    monkeypatch.setattr(os, "replace", atomic_replace)
    saved = (sys.stdout, sys.stderr)
    exec(compile(runner, str(work / "run.py"), "exec"), {})
    assert (sys.stdout, sys.stderr) == saved
    assert replaced == [True] and not Path(str(result) + ".tmp").exists()
    record = json.loads(result.read_text(encoding="utf-8"))
    assert record["ok"] == ok and record["exit_code"] == exit_code
    if error:
        assert error in record["traceback"]
        assert str(work / "run.py") not in record["traceback"]
    else:
        assert record["traceback"] is None
    if 'print("hello")' in code:
        assert record["stdout"] == "hello\n" and record["stderr"] == "warning\n"
    if "print(__file__)" in code:
        assert record["stdout"] == str(user) + "\n"
