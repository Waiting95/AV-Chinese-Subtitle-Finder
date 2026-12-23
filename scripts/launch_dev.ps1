<#
Hidden launcher used only by 启动开发版.bat.

Runs the project's own .venv Python against the editable subtitle_finder.py
source (never a packaged executable), marks only this child as a development launch, and
shows a blocking error dialog with captured stderr if startup fails.
The formal launcher and released EXE never call this script.
#>
[CmdletBinding()]
param(
    [string]$RootDirectory = '',
    [string]$PythonPath = '',
    [string]$EntryScript = '',
    [switch]$NoDialogForSelfTest
)

$ErrorActionPreference = 'Stop'
$dialogTitle = 'SubtitleFinder 开发版启动失败'
$utf8 = New-Object System.Text.UTF8Encoding($false)

function Show-DevStartupError {
    param([string]$Message)
    if ($NoDialogForSelfTest) {
        Write-Output $Message
        return
    }
    try {
        Add-Type -AssemblyName System.Windows.Forms -ErrorAction Stop
        [void][System.Windows.Forms.MessageBox]::Show(
            $Message, $dialogTitle,
            [System.Windows.Forms.MessageBoxButtons]::OK,
            [System.Windows.Forms.MessageBoxIcon]::Error
        )
        return
    } catch {
        try {
            $shell = New-Object -ComObject WScript.Shell
            [void]$shell.Popup($Message, 0, $dialogTitle, 16)
        } catch {}
    }
}

$root = ''
$python = ''
$entry = ''
$logOut = ''
$logErr = ''

try {
    if ($RootDirectory) {
        $root = [IO.Path]::GetFullPath($RootDirectory)
    } else {
        $root = Split-Path -Parent $PSScriptRoot
    }
    if ($PythonPath) {
        $python = [IO.Path]::GetFullPath($PythonPath)
    } else {
        $python = Join-Path $root '.venv\Scripts\python.exe'
    }
    if ($EntryScript) {
        $entry = [IO.Path]::GetFullPath($EntryScript)
    } else {
        $entry = Join-Path $root 'subtitle_finder.py'
    }
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw "找不到项目虚拟环境解释器：`n$python`n请确认已在项目根目录创建完整 .venv（不要使用 dist 中的 EXE）。"
    }
    if (-not (Test-Path -LiteralPath $entry -PathType Leaf)) {
        throw "找不到源码入口文件：`n$entry"
    }

    # This flag is inherited only by this child process. It changes the window
    # title to include 开发版; it does not change settings/cache locations.
    $env:SUBTITLEFINDER_DEV_MODE = '1'
    $env:PYTHONIOENCODING = 'utf-8'
    $stamp = [guid]::NewGuid().ToString('N')
    $tempBase = [IO.Path]::GetTempPath()
    $logOut = Join-Path $tempBase ("SubtitleFinder-dev-$stamp-out.log")
    $logErr = Join-Path $tempBase ("SubtitleFinder-dev-$stamp-err.log")
    $argLine = '-X utf8 "' + $entry + '"'
    $process = Start-Process -FilePath $python -ArgumentList $argLine `
        -WorkingDirectory $root -WindowStyle Hidden `
        -RedirectStandardOutput $logOut -RedirectStandardError $logErr -PassThru
    # Windows PowerShell 5 only retains ExitCode when the process handle was
    # opened before waiting (equivalent to Process.WaitForExit behavior).
    $null = $process.Handle
    $process.WaitForExit()
    $process.Refresh()
    $exitCode = $process.ExitCode
    if ($exitCode -ne 0) {
        $stdout = ''
        $stderr = ''
        if (Test-Path -LiteralPath $logOut) {
            $stdout = [IO.File]::ReadAllText($logOut, $utf8).Trim()
        }
        if (Test-Path -LiteralPath $logErr) {
            $stderr = [IO.File]::ReadAllText($logErr, $utf8).Trim()
        }
        $details = @()
        if ($stderr) { $details += $stderr }
        if ($stdout) { $details += $stdout }
        if ($details.Count -eq 0) {
            $details += '进程异常退出，但没有捕获到错误输出。'
        }
        $detailText = ($details -join "`n`n")
        if ($detailText.Length -gt 9000) {
            $detailText = $detailText.Substring($detailText.Length - 9000)
        }
        throw "SubtitleFinder 开发版启动失败（退出码 $exitCode）。`n`n$detailText"
    }
} catch {
    Show-DevStartupError -Message ("SubtitleFinder 开发版无法启动。`n`n" + $_.Exception.Message)
    exit 1
} finally {
    foreach ($log in @($logOut, $logErr)) {
        if ($log -and [IO.File]::Exists($log)) {
            Remove-Item -LiteralPath $log -Force -ErrorAction SilentlyContinue
        }
    }
}
exit 0
