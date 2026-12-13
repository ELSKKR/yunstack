# Start a command as one Claude account: point CLAUDE_CONFIG_DIR at that account's folder and drop
# the variables a parent Claude Code session leaves behind (otherwise the child acts as its sub-session).
# Usage: launch.ps1 [-DryRun] [-ConfigDir <資料夾>] [--] <指令> [參數...]
#   no -ConfigDir: the default account (CLAUDE_CONFIG_DIR removed)
# No param() block on purpose: with one, PowerShell binds the command's own flags (-c, --model) to it.
# Saved as UTF-8 with BOM: Windows PowerShell 5 reads a file without one in the ANSI code page.
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$childVariables = @("CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN")
$configDir = ""
$dryRun = $false
$i = 0
while ($i -lt $args.Count) {
    if ($args[$i] -eq "-ConfigDir" -and $i + 1 -lt $args.Count) { $configDir = $args[$i + 1]; $i += 2 }
    elseif ($args[$i] -eq "-DryRun") { $dryRun = $true; $i += 1 }
    elseif ($args[$i] -eq "--") { $i += 1; break }
    else { break }
}
$command = @($args | Select-Object -Skip $i)
if ($configDir -like "~*") { $configDir = $HOME + $configDir.Substring(1) }  # PowerShell passes ~ through as-is
if ($command.Count -eq 0) {
    [Console]::Error.WriteLine("用法：launch.ps1 [-DryRun] [-ConfigDir 資料夾] 指令 [參數...]")
    exit 2
}
# Before 7.3, PowerShell drops or splits double quotes inside a native command's arguments.
if ($PSVersionTable.PSVersion -lt [version]"7.3" -and ($command | Where-Object { $_ -like '*"*' })) {
    [Console]::Error.WriteLine("參數裡有雙引號，這版 PowerShell 會弄壞它：改用 pwsh 7.3 以上，或拿掉雙引號")
    exit 2
}

if ($dryRun) {
    "清除變數：" + ($childVariables -join " ")
    if ($configDir) { "設定變數：CLAUDE_CONFIG_DIR=" + $configDir } else { "清除變數：CLAUDE_CONFIG_DIR（預設帳號）" }
    "執行：" + (($command | ForEach-Object { if ($_ -match '\s') { "'" + $_ + "'" } else { $_ } }) -join " ")
    exit 0
}

foreach ($name in $childVariables) {
    Remove-Item -Path ("Env:" + $name) -ErrorAction SilentlyContinue
}
if ($configDir) {
    $env:CLAUDE_CONFIG_DIR = $configDir
} else {
    Remove-Item -Path Env:CLAUDE_CONFIG_DIR -ErrorAction SilentlyContinue
}
$rest = @($command | Select-Object -Skip 1)
& $command[0] @rest
exit $LASTEXITCODE
