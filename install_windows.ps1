[CmdletBinding()]
param(
    [switch]$SkipBrowser,
    [switch]$Minimal
)
$ErrorActionPreference = 'Stop'
# S4.3.4 ②：架构断言——便携包仅面向 64 位 x64 环境
if (-not [Environment]::Is64BitOperatingSystem) {
    throw 'OmniCrawler 便携包仅支持 64 位 Windows（检测到 32 位操作系统）'
}
$ProjectDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectDirectory

$BundledPython = Join-Path $ProjectDirectory '.runtime\python\python.exe'
if (Test-Path -LiteralPath $BundledPython) {
    & $BundledPython -m venv --copies .venv
} else {
    $PythonCommand = Get-Command py -ErrorAction SilentlyContinue
    if ($PythonCommand) {
        & py -3 -m venv .venv
    } elseif (Get-Command python -ErrorAction SilentlyContinue) {
        & python -m venv .venv
    } else {
        throw 'Python 3.13 or newer was not found. Add .runtime\python\python.exe or install Python 3.13+ from python.org and enable Add Python to PATH.'
    }
}
# F49：原生命令失败不会触发 $ErrorActionPreference，必须显式检查 $LASTEXITCODE
if ($LASTEXITCODE -ne 0) { throw 'Failed to create the virtual environment.' }

$Python = Join-Path $ProjectDirectory '.venv\Scripts\python.exe'

# F54：`py -3` 没有版本上界——可能选到 3.10/3.11，venv 建得起来但依赖装不上，
# 报错点离原因很远（表现为 pip 的 requires-python 失败）。这里在建好 venv 之后、
# 装依赖之前**当场校验解释器版本**（自带解释器的路径同样被覆盖），早失败并给出可操作提示。
# ★★ 2026-12-04（实测）：此前写的是多行 `(&` + 换行 + 命令 + `).Trim()` ——
#   那在 PowerShell 里**是语法错误**（`&` 后换行＝语句终止，调用运算符没有参数）。
#   整份 `install_windows.ps1` 因此**无法编译**，`[scriptblock]::Create()` 直接抛错。
#   这个缺陷从 git HEAD 就存在，与本次 Full 删除无关，是顺手发现的。
$DetectedVersion = & $Python -c "import sys; print('.'.join(str(part) for part in sys.version_info[:3]))"
$DetectedVersion = $DetectedVersion.Trim()
& $Python -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 13) else 1)'
if ($LASTEXITCODE -ne 0) {
    throw "需要 Python 3.13 或更高版本（当前解释器为 $DetectedVersion）。" +
        '请安装较新版本，或使用带内置解释器的便携包（.runtime\python\python.exe）。'
}
& $Python -m pip install --upgrade pip setuptools wheel
if ($LASTEXITCODE -ne 0) { throw 'Failed to upgrade pip.' }
if ($Minimal) {
    & $Python -m pip install -e '.[html,gui]'
} else {
    & $Python -m pip install -e '.[full,dev]'
}
if ($LASTEXITCODE -ne 0) { throw 'Failed to install project dependencies.' }
if (-not $SkipBrowser -and -not $Minimal) {
    $env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $ProjectDirectory '.runtime\browsers'
    & $Python -m playwright install chromium
    if ($LASTEXITCODE -ne 0) { throw 'Failed to install Playwright Chromium.' }
}
# ★★ 2026-12-04：原先这里调 `tools\prepare_windows_runtime.ps1` 制备 OCR 运行时
#   （Tesseract / ChromeDriver / Paddle 模型），那个脚本已随 Full Edition 构建路径删除。
#   那些能力现在由市场组件提供 —— 源码环境需要时：
#     omnicrawler components install ocr-paddle   # PaddleOCR（约 515 MB）
#     omnicrawler components install tesseract-chi-sim
#   这里不再隐式拉 515 MB 重依赖：`pip install -e '.[full,dev]'` 已把 paddle 装进 venv，
#   而系统级 Tesseract / ChromeDriver 走组件包，不是源码安装的职责。
& $Python -m omnicrawler.cli --help | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'CLI smoke check failed.' }
& $Python -m omnicrawler.cli capabilities --verify-imports
if ($LASTEXITCODE -ne 0) { throw 'Capability import verification failed.' }
$Version = & $Python -c "import importlib.metadata; print(importlib.metadata.version('omnicrawler-platform'))"
if ($LASTEXITCODE -ne 0) { throw 'Failed to read the installed version.' }
# F53：installed 元数据必须与源码 __version__ 一致；漂移即失败
$SrcVersion = & $Python -c "from omnicrawler import __version__; print(__version__)"
if ($LASTEXITCODE -ne 0) { throw 'Failed to read the source version.' }
if ($Version -ne $SrcVersion) {
    throw "版本元数据漂移: installed=$Version vs src=$SrcVersion —— 请重跑 pip install -e '.[full,dev]' 对齐后再继续。"
}
Write-Host "OmniCrawler $Version full source environment is ready." -ForegroundColor Green
