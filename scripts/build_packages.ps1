<#
.SYNOPSIS
    Build the Rhino Package Manager package (.yak) and the Claude Desktop bundle (.mcpb) into out/.

.DESCRIPTION
    Stops if dist/plugin is stale. Both packages are assembled in out/.staging and moved
    into out/ only when both succeeded, so a failed run never leaves a partial result.
    Nothing is published or installed. Needs Yak.exe and Node.js (npx).

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\build_packages.ps1
#>
[CmdletBinding()]
param(
    [string]$RepoRoot,
    [string]$YakExe
)

$ErrorActionPreference = 'Stop'

# $PSScriptRoot is not reliably bound inside a param() default under Windows PowerShell 5.1.
if (-not $RepoRoot) {
    $here = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path $MyInvocation.MyCommand.Path -Parent }
    $RepoRoot = Split-Path $here -Parent
}
$RepoRoot = (Resolve-Path $RepoRoot).Path

if (-not $YakExe) { $YakExe = $env:YAK_EXE }
if (-not $YakExe) { $YakExe = Join-Path $env:ProgramFiles 'Rhino 8\System\Yak.exe' }

$out     = Join-Path $RepoRoot 'out'
$staging = Join-Path $out '.staging'
$utf8    = New-Object System.Text.UTF8Encoding($false)   # no BOM: it breaks YAML/JSON parsers

function Invoke-Native([string]$Label, [scriptblock]$Command) {
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "$Label failed with exit code $LASTEXITCODE" }
}

function Write-Template([string]$Template, [string]$Destination, [string]$Version) {
    $text = [System.IO.File]::ReadAllText($Template).Replace('{{VERSION}}', $Version)
    [System.IO.File]::WriteAllText($Destination, $text, $utf8)
}

# Remove earlier outputs first, so a failed run cannot be mistaken for a fresh one.
if (Test-Path $staging) { Remove-Item -Recurse -Force $staging }
if (Test-Path $out) {
    Get-ChildItem $out -File | Where-Object { $_.Extension -in '.yak', '.mcpb' } | Remove-Item -Force
}

# --- 0. preconditions -----------------------------------------------------
# Run in a child process so a failure there is reported through its exit code.
$shell = (Get-Process -Id $PID).Path
Invoke-Native 'dist/plugin staleness check' {
    & $shell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $RepoRoot 'scripts\check_dist_current.ps1') -RepoRoot $RepoRoot
}

$version = [System.IO.File]::ReadAllText((Join-Path $RepoRoot 'VERSION')).Trim()
if ($version -notmatch '^\d+\.\d+\.\d+$') { throw "VERSION is not MAJOR.MINOR.PATCH: '$version'" }

$pyproject = [System.IO.File]::ReadAllText((Join-Path $RepoRoot 'server\pyproject.toml'))
if ($pyproject -notmatch ('(?m)^version\s*=\s*"' + [regex]::Escape($version) + '"')) {
    throw "server/pyproject.toml version does not match VERSION $version"
}
$csproj = [System.IO.File]::ReadAllText((Join-Path $RepoRoot 'plugin\RhinoAIBridge.csproj'))
if ($csproj -notmatch ('<Version>' + [regex]::Escape($version) + '</Version>')) {
    throw "plugin version does not match VERSION $version"
}
if ($csproj -notmatch 'Include="RhinoCommon"\s+Version="(\d+)\.(\d+)\.') {
    throw 'Could not read the RhinoCommon version from the csproj'
}
$expectedTag = "rh$($Matches[1])_$($Matches[2])-win"

if (-not (Test-Path $YakExe)) { throw "yak.exe not found at '$YakExe' (pass -YakExe or set YAK_EXE)" }
if (-not (Get-Command npx.cmd -ErrorAction SilentlyContinue)) { throw 'npx not found: install Node.js' }

try {
    # --- 1. Yak package ---------------------------------------------------
    $yakStage = Join-Path $staging 'yak'
    New-Item -ItemType Directory -Force (Join-Path $yakStage 'misc') | Out-Null
    Copy-Item -Recurse -Force (Join-Path $RepoRoot 'dist\plugin\*') $yakStage
    Copy-Item (Join-Path $RepoRoot 'packaging\yak\icon.png') $yakStage
    Copy-Item (Join-Path $RepoRoot 'LICENSE') (Join-Path $yakStage 'misc\LICENSE.txt')
    Write-Template (Join-Path $RepoRoot 'packaging\yak\manifest.template.yml') (Join-Path $yakStage 'manifest.yml') $version

    Push-Location $yakStage
    try { Invoke-Native 'yak build' { & $YakExe build --platform win } }
    finally { Pop-Location }

    $yak = @(Get-ChildItem $yakStage -Filter '*.yak' -File)
    if ($yak.Count -ne 1) { throw "Expected one .yak, found $($yak.Count)" }
    # The tag decides which Rhinos are offered the package; it must follow RhinoCommon.
    $expectedName = "rhino-architect-$version-$expectedTag.yak"
    if ($yak[0].Name -ne $expectedName) { throw "Expected $expectedName but yak built $($yak[0].Name)" }

    # --- 2. Claude Desktop bundle ----------------------------------------
    $mcpbStage = Join-Path $staging 'mcpb'
    $pkg = Join-Path $mcpbStage 'src\rhino_architect'
    New-Item -ItemType Directory -Force $pkg | Out-Null
    # An explicit file list: no tests, caches, virtualenv, chat.py or plugin binaries.
    Copy-Item (Join-Path $RepoRoot 'server\src\rhino_architect\*.py') $pkg
    Copy-Item (Join-Path $RepoRoot 'server\pyproject.toml') $mcpbStage
    Copy-Item (Join-Path $RepoRoot 'server\uv.lock') $mcpbStage
    Copy-Item (Join-Path $RepoRoot 'LICENSE') $mcpbStage
    foreach ($name in 'launch.py', 'icon.png', '.python-version') {
        Copy-Item (Join-Path $RepoRoot "packaging\mcpb\$name") $mcpbStage
    }
    $manifest = Join-Path $mcpbStage 'manifest.json'
    Write-Template (Join-Path $RepoRoot 'packaging\mcpb\manifest.template.json') $manifest $version

    $mcpbName = "rhino-architect-$version-win.mcpb"
    $mcpb = Join-Path $staging $mcpbName
    Invoke-Native 'mcpb validate' { & npx.cmd -y '@anthropic-ai/mcpb@2.1.2' validate $manifest }
    Invoke-Native 'mcpb pack' { & npx.cmd -y '@anthropic-ai/mcpb@2.1.2' pack $mcpbStage $mcpb }
    if (-not (Test-Path $mcpb)) { throw 'mcpb pack reported success but wrote no file' }

    # --- 3. publish to out/ ----------------------------------------------
    Move-Item $yak[0].FullName $out
    Move-Item $mcpb $out
}
finally {
    if (Test-Path $staging) { Remove-Item -Recurse -Force $staging }
}

Write-Host ''
foreach ($file in Get-ChildItem $out -File | Where-Object { $_.Extension -in '.yak', '.mcpb' }) {
    $hash = (Get-FileHash $file.FullName -Algorithm SHA256).Hash.ToLower()
    Write-Host ("{0}  {1:N0} bytes`n  sha256 {2}" -f $file.Name, $file.Length, $hash)
}
