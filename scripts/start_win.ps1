# 智库快下 (zhiku-dl) — Windows 一键环境检查与启动脚本
$ErrorActionPreference = "Stop"

try {
    chcp 65001 | Out-Null
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

$RootDir = Split-Path -Parent $PSScriptRoot
Set-Location $RootDir

$TunaIndex = "https://pypi.tuna.tsinghua.edu.cn/simple"

function Find-Uv {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidates = @(
        "$env:USERPROFILE\.local\bin\uv.exe",
        "$env:USERPROFILE\.cargo\bin\uv.exe",
        "$env:LOCALAPPDATA\uv\uv.exe"
    )
    foreach ($p in $candidates) {
        if (Test-Path $p) { return $p }
    }
    return $null
}

function Find-Python310 {
    $candidates = @(
        @("py", "-3"),
        @("python", ""),
        @("python3", "")
    )
    foreach ($pair in $candidates) {
        $exe = $pair[0]
        $arg = $pair[1]
        $cmd = Get-Command $exe -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        try {
            if ($arg) {
                & $cmd.Source $arg -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
            } else {
                & $cmd.Source -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
            }
            if ($LASTEXITCODE -eq 0) {
                return @{ Exe = $cmd.Source; Arg = $arg }
            }
        } catch {}
    }
    return $null
}

function Test-NeedSync($stampPath) {
    if (-not (Test-Path ".venv\Scripts\python.exe")) { return $true }
    if (-not (Test-Path $stampPath)) { return $true }
    $stampTime = (Get-Item $stampPath).LastWriteTime
    if ((Get-Item "pyproject.toml").LastWriteTime -gt $stampTime) { return $true }
    if ((Test-Path "uv.lock") -and ((Get-Item "uv.lock").LastWriteTime -gt $stampTime)) { return $true }
    return $false
}

function Sync-WithUv($uvExe) {
    $stamp = ".venv\.zhiku_synced"
    if ((Test-Path ".venv") -and (-not (Test-Path ".venv\Scripts\python.exe"))) {
        Write-Host "🔧 检测到虚拟环境不匹配当前 Windows 系统，正在自动重建..." -ForegroundColor Yellow
        Remove-Item -Recurse -Force ".venv"
    }
    if (Test-NeedSync $stamp) {
        Write-Host "📦 正在初始化运行环境并安装依赖（首次运行需几秒到数十秒）..." -ForegroundColor Cyan
        & $uvExe sync
        if ($LASTEXITCODE -ne 0) {
            Write-Host "⚠️ 默认源下载较慢或受限，正在尝试国内清华镜像源..." -ForegroundColor Yellow
            & $uvExe sync --index-url $TunaIndex
            if ($LASTEXITCODE -ne 0) { throw "uv sync 依赖安装失败" }
        }
        New-Item -ItemType File -Force -Path $stamp | Out-Null
    }
}

function Sync-WithPip($pyInfo) {
    $stamp = ".venv\.zhiku_synced"
    if ((Test-Path ".venv") -and (-not (Test-Path ".venv\Scripts\python.exe"))) {
        Write-Host "🔧 检测到虚拟环境不匹配当前 Windows 系统，正在自动重建..." -ForegroundColor Yellow
        Remove-Item -Recurse -Force ".venv"
    }
    if (-not (Test-Path ".venv\Scripts\python.exe")) {
        Write-Host "📦 正在创建本地 Python 虚拟环境..." -ForegroundColor Cyan
        if ($pyInfo.Arg) {
            & $pyInfo.Exe $pyInfo.Arg -m venv .venv
        } else {
            & $pyInfo.Exe -m venv .venv
        }
        if ($LASTEXITCODE -ne 0) { throw "创建虚拟环境失败，请确认 Python 安装完整" }
    }
    if (Test-NeedSync $stamp) {
        Write-Host "📦 正在安装依赖包..." -ForegroundColor Cyan
        & ".venv\Scripts\python.exe" -m pip install --upgrade pip 2>$null | Out-Null
        & ".venv\Scripts\pip.exe" install -e .
        if ($LASTEXITCODE -ne 0) {
            Write-Host "⚠️ 默认 PyPI 下载失败，正在切换国内清华镜像源重试..." -ForegroundColor Yellow
            & ".venv\Scripts\pip.exe" install -e . -i $TunaIndex
            if ($LASTEXITCODE -ne 0) { throw "pip 安装依赖失败" }
        }
        New-Item -ItemType File -Force -Path $stamp | Out-Null
    }
}

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  智库快下 · Windows 环境检查与启动" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

$uvExe = Find-Uv
if ($uvExe) {
    Sync-WithUv $uvExe
    Write-Host "🚀 正在启动 智库快下（启动后会自动打开浏览器）..." -ForegroundColor Green
    & $uvExe run zhiku-dl @args
    exit $LASTEXITCODE
}

$pyInfo = Find-Python310
if ($pyInfo) {
    Write-Host "ℹ️ 未检测到 uv，将使用本机 Python 自动配置环境..." -ForegroundColor Gray
    Sync-WithPip $pyInfo
    Write-Host "🚀 正在启动 智库快下（启动后会自动打开浏览器）..." -ForegroundColor Green
    & ".venv\Scripts\zhiku-dl.exe" @args
    exit $LASTEXITCODE
}

Write-Host "⚠️ 当前电脑未检测到 Python 3.10+ 或 uv 环境管理器。" -ForegroundColor Yellow
Write-Host "📦 正在尝试为您自动安装 uv（可自动下载独立 Python 与全部依赖）..." -ForegroundColor Cyan
try {
    irm https://astral.sh/uv/install.ps1 | iex
    $env:Path = "$env:USERPROFILE\.local\bin;$env:USERPROFILE\.cargo\bin;$env:Path"
    $uvExe = Find-Uv
    if ($uvExe) {
        Sync-WithUv $uvExe
        Write-Host "🚀 正在启动 智库快下（启动后会自动打开浏览器）..." -ForegroundColor Green
        & $uvExe run zhiku-dl @args
        exit $LASTEXITCODE
    }
} catch {
    Write-Host "⚠️ 自动在线安装 uv 未能成功：$($_.Exception.Message)" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "❌ 请先安装 Python 3.10 或以上版本（安装时务必勾选 Add python.exe to PATH）：" -ForegroundColor Red
Write-Host "   官方下载地址: https://www.python.org/downloads/" -ForegroundColor White
$ans = Read-Host "是否现在为您打开 Python 官方下载页面？(Y/N)"
if ($ans -match "^[Yy]") {
    Start-Process "https://www.python.org/downloads/"
}
exit 1
