"""Install packages (.yak, .mcpb) and the double-install diagnosis. No Rhino, node or network."""
import importlib.util
import json
import re
import struct
from pathlib import Path

import pytest

from rhino_architect import doctor


ROOT = Path(__file__).resolve().parents[2]
PACKAGING = ROOT / "packaging"
VERSION = (ROOT / "VERSION").read_text(encoding="utf-8-sig").strip()
SERVER_SOURCE = "".join(
    p.read_text(encoding="utf-8-sig") for p in (ROOT / "server/src/rhino_architect").glob("*.py")
)
BUILD_SCRIPT = (ROOT / "scripts/build_packages.ps1").read_bytes()


def _template(relative):
    raw = (PACKAGING / relative).read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{relative} has a BOM"
    text = raw.decode("utf-8").replace("\r\n", "\n")  # autocrlf checkouts
    assert "{{VERSION}}" in text, f"{relative} must take its version from VERSION"
    return text.replace("{{VERSION}}", VERSION)


def _mcpb_manifest():
    return json.loads(_template("mcpb/manifest.template.json"))


def _launcher():
    spec = importlib.util.spec_from_file_location("mcpb_launch", PACKAGING / "mcpb/launch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_mcpb_manifest():
    manifest = _mcpb_manifest()
    assert manifest["version"] == VERSION
    assert manifest["name"] == "rhino-architect"
    assert manifest["server"]["type"] == "uv"
    assert (PACKAGING / "mcpb" / manifest["server"]["entry_point"]).is_file()
    assert (PACKAGING / "mcpb" / manifest["icon"]).is_file()
    assert manifest["compatibility"]["platforms"] == ["win32"]
    pyproject = (ROOT / "server/pyproject.toml").read_text(encoding="utf-8-sig")
    assert f'requires-python = "{manifest["compatibility"]["runtimes"]["python"]}"' in pyproject
    assert f'version = "{VERSION}"' in pyproject


def test_mcpb_settings_reach_variables_the_server_reads():
    manifest = _mcpb_manifest()
    env = manifest["server"]["mcp_config"]["env"]
    used = set()
    for name, value in env.items():
        assert re.search(rf"environ\.get\(\s*['\"]{name}['\"]", SERVER_SOURCE), name
        used.add(re.fullmatch(r"\$\{user_config\.(\w+)\}", value).group(1))
    assert used == set(manifest["user_config"])
    for setting in manifest["user_config"].values():
        assert setting["title"] and setting["description"] and "default" in setting


@pytest.mark.parametrize("given,expected", [
    ({"RHINO_AUTO_THUMBNAIL": "true"}, {"RHINO_AUTO_THUMBNAIL": "1"}),
    ({"RHINO_AUTO_THUMBNAIL": "false"}, {"RHINO_AUTO_THUMBNAIL": "0"}),
    ({"RHINO_CONFIRM_DELETE_OVER": "25.0"}, {"RHINO_CONFIRM_DELETE_OVER": "25"}),
    ({"RHINO_CONFIRM_DELETE_OVER": "0"}, {"RHINO_CONFIRM_DELETE_OVER": "0"}),
    ({"RHINO_CONFIRM_DELETE_OVER": "many"}, {}),
    ({"RHINO_TOOLS": " lean "}, {"RHINO_TOOLS": "lean"}),
    ({"RHINO_TOOLS": "${user_config.tool_profile}", "RHINO_AUTO_THUMBNAIL": ""}, {}),
])
def test_launcher_normalises_settings(given, expected):
    env = dict(given)
    _launcher().normalise(env)
    assert env == expected


def test_yak_manifest():
    text = _template("yak/manifest.template.yml")
    assert re.search(r"(?m)^name: rhino-architect$", text)
    assert re.search(rf"(?m)^version: {re.escape(VERSION)}$", text)
    assert re.search(r"(?m)^authors:\n- Tanishq Bhattad$", text)
    assert re.search(r"(?m)^url: https://github\.com/tanishqbhattad/rhino-mcp$", text)
    assert (PACKAGING / "yak" / re.search(r"(?m)^icon: (\S+)$", text).group(1)).is_file()
    # the guid keyword lets Rhino match the package to the plug-in
    guid = re.search(
        r'Guid\("([0-9A-Fa-f-]{36})"\)',
        (ROOT / "plugin/Properties/AssemblyInfo.cs").read_text(encoding="utf-8-sig"),
    ).group(1)
    assert f"- guid:{guid.lower()}" in text


def test_nothing_forbidden_is_packaged():
    files = {
        p.relative_to(PACKAGING).as_posix()
        for p in PACKAGING.rglob("*") if p.is_file() and "__pycache__" not in p.parts
    }
    assert files == {
        "mcpb/.python-version", "mcpb/icon.png", "mcpb/launch.py", "mcpb/manifest.template.json",
        "yak/icon.png", "yak/manifest.template.yml",
    }
    # What the build copies from the repository: only these sources, never whole server/.
    script = BUILD_SCRIPT.decode("utf-8")
    copied = set(re.findall(r"Join-Path \$RepoRoot '((?:server|dist)\\[^']+)'", script))
    assert copied == {
        r"server\pyproject.toml", r"server\uv.lock", r"server\src\rhino_architect\*.py",
        r"dist\plugin\*",
    }
    for text in (script, json.dumps(_mcpb_manifest())):
        assert not re.search(r"[\w.+-]+@[\w-]+\.(com|org|net)\b", text)


def test_build_script_is_crlf_and_checks_dist_first():
    assert b"\n" not in BUILD_SCRIPT.replace(b"\r\n", b"")
    assert BUILD_SCRIPT.index(b"check_dist_current.ps1") < BUILD_SCRIPT.index(b"yak build")


# --- doctor: two installs of one plug-in ---------------------------------------

def _rhp(folder, version):
    folder.mkdir(parents=True)
    major, minor, build = (int(part) for part in version.split("."))
    (folder / "RhinoAIBridge.rhp").write_bytes(
        b"MZ\0\0" + struct.pack("<IIII", 0xFEEF04BD, 0x10000, major << 16 | minor, build << 16)
    )
    (folder / "Newtonsoft.Json.dll").write_bytes(b"")


def _manual(appdata, version):
    _rhp(appdata / "McNeel/Rhinoceros/8.0/Plug-ins/RhinoAIBridge", version)


def _package(appdata, version):
    _rhp(appdata / "McNeel/Rhinoceros/packages/8.0/rhino-architect" / version, version)


def test_reads_the_version_of_the_shipped_plugin():
    assert doctor.rhp_version(ROOT / "dist/plugin/RhinoAIBridge.rhp") == VERSION


def test_doctor_warns_about_a_double_install(tmp_path, capsys):
    _manual(tmp_path, "4.15.0")
    _package(tmp_path, "5.0.1")
    found = doctor.find_plugin_installs(tmp_path)
    assert [(i["source"], i["version"]) for i in found] == [
        ("INSTALL.bat", "4.15.0"), ("Package Manager", "5.0.1"),
    ]
    doctor.check_plugin_files(tmp_path)
    out = capsys.readouterr().out
    assert "installed TWICE" in out and "Delete the folder" in out
    assert "4.15.0" in out and "5.0.1" in out


@pytest.mark.parametrize("install", [_manual, _package])
def test_doctor_accepts_a_single_install(tmp_path, capsys, install):
    install(tmp_path, "5.0.1")
    doctor.check_plugin_files(tmp_path)
    out = capsys.readouterr().out
    assert "version 5.0.1" in out and "TWICE" not in out


def test_doctor_reports_the_active_package_version_only(tmp_path):
    _package(tmp_path, "5.0.0")
    _package(tmp_path, "5.0.1")
    (tmp_path / "McNeel/Rhinoceros/packages/8.0/rhino-architect/manifest.txt").write_text("5.0.1\n")
    assert [i["version"] for i in doctor.find_plugin_installs(tmp_path)] == ["5.0.1"]


def test_doctor_reports_a_missing_plugin(tmp_path, capsys):
    assert doctor.find_plugin_installs(tmp_path) == []
    doctor.check_plugin_files(tmp_path)
    assert "PackageManager" in capsys.readouterr().out
