<#
.SYNOPSIS
  yunstack Windows one-click bootstrap.
.DESCRIPTION
  Installs yunstack project config into a target project directory
  (`.yunstack/workflow.yaml`, `.claude/settings.json` hooks pointing to `<yunstack>`)
  without touching `~/.claude/` or other existing projects.
  Pass `-InstallTools` to also install missing external tools (git, herdr, gh, claude, agy).
.EXAMPLE
  .\bootstrap.ps1 -Project C:\path\to\my-project
.EXAMPLE
  .\bootstrap.ps1 -Project C:\path\to\my-project -Preset prototype -InstallTools
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$Project = ".",

    [string]$Preset = "personal-app",

    [switch]$InstallTools,

    [switch]$Help
)

$ErrorActionPreference = "Stop"
$YunstackDir = Split-Path -Parent $MyInvocation.MyCommand.Path

if ($Help) {
    Write-Output "Usage: .\bootstrap.ps1 [-Project <dir>] [-Preset <name>] [-InstallTools] [-Help]"
    Write-Output "  -Project <dir>    目標專案資料夾（預設目前資料夾）"
    Write-Output "  -Preset <name>    初始 preset（預設 personal-app）"
    Write-Output "  -InstallTools     全裝模式：自動安裝缺少的外部工具（git、herdr、gh、claude、agy）"
    exit 0
}

$PythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $PythonCmd) {
    $PythonCmd = Get-Command python3 -ErrorAction SilentlyContinue
}
if (-not $PythonCmd) {
    Write-Error "找不到 Python 3.10+。請先安裝 Python：winget install --id Python.Python.3.13 -e --source winget"
    exit 1
}

& $PythonCmd.Source -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Error "Python 版本過舊，需要 Python 3.10 以上。請升級 Python：winget install --id Python.Python.3.13 -e --source winget"
    exit 1
}

# A trailing \ (tab completion adds it) would escape the closing quote when the path has a space; keep it only for a drive root.
if ($Project -notmatch '^[A-Za-z]:\\$') {
    $Project = $Project.TrimEnd('\')
}

$BootstrapPy = Join-Path $YunstackDir "tools\bootstrap.py"
$PyArgs = @($BootstrapPy, "--project", $Project, "--preset", $Preset, "--os", "windows")
if ($InstallTools) {
    $PyArgs += "--install-tools"
}

& $PythonCmd.Source @PyArgs
exit $LASTEXITCODE
