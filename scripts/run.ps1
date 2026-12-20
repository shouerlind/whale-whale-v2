param(
    [Parameter(Position = 0)]
    [ValidateSet("sync", "test", "extract", "eval", "regress", "sleep", "warmup", "mine-style", "run", "import-legacy", "stats", "checkin", "gui", "app", "package", "shortcut")]
    [string]$Task = "test",
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot
try {
    if ($Task -eq "sync") {
        if (Test-Path "$RepoRoot\.venv") {
            Remove-Item -Recurse -Force "$RepoRoot\.venv"
        }
        uv sync --link-mode=copy
        exit $LASTEXITCODE
    }

    if (-not (Test-Path "$RepoRoot\.venv\Lib\site-packages")) {
        uv sync --link-mode=copy
    }

    # 优先从 .venv/pyvenv.cfg 读取底层基座 Python（例如 C:\...\Python312\python.exe）：
    # 1) 避免 PATH 上的其他版本（如 Python 3.13）加载 .venv 里 3.12 C 扩展报 ImportError；
    # 2) 避开 Windows 跨盘直接跑 .venv\Scripts\python.exe 导致的 _ssl DLL 加载失败与
    #    tempfile 回落到仓库根目录残留临时文件的问题。
    $PythonExe = $null
    $PythonwExe = $null
    $PyvenvCfg = Join-Path $RepoRoot ".venv\pyvenv.cfg"
    if (Test-Path $PyvenvCfg) {
        $HomeLine = Get-Content -LiteralPath $PyvenvCfg | Where-Object { $_ -match '^\s*home\s*=' } | Select-Object -First 1
        if ($HomeLine) {
            $BaseHome = ($HomeLine -split '=', 2)[1].Trim()
            $Candidate = Join-Path $BaseHome "python.exe"
            if (Test-Path $Candidate) {
                $PythonExe = $Candidate
            }
            $CandidateW = Join-Path $BaseHome "pythonw.exe"
            if (Test-Path $CandidateW) {
                $PythonwExe = $CandidateW
            }
        }
    }
    if (-not $PythonExe) {
        $VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
        if (Test-Path $VenvPython) {
            $PythonExe = $VenvPython
        }
        else {
            $PythonExe = "python"
        }
    }
    if (-not $PythonwExe) {
        $PythonwExe = $PythonExe
    }

    $env:PYTHONPATH = "$RepoRoot\.venv\Lib\site-packages;$RepoRoot\src"
    $env:PYTHONUNBUFFERED = "1"
    $env:PYTHONUTF8 = "1"
    $env:PYTHONIOENCODING = "utf-8"

    switch ($Task) {
        "test" { & $PythonExe -m pytest -v @ExtraArgs }
        "extract" { & $PythonExe -m whale2.eval.extract_cases @ExtraArgs }
        "eval" { & $PythonExe -m whale2.eval.run_ab @ExtraArgs }
        "regress" { & $PythonExe -m whale2.eval.regression @ExtraArgs }
        "sleep" { & $PythonExe -m whale2.eval.run_sleep @ExtraArgs }
        "warmup" { & $PythonExe -m whale2.eval.warmup_memory @ExtraArgs }
        "mine-style" { & $PythonExe -m whale2.brain.examples @ExtraArgs }
        "run" { & $PythonExe -m whale2.runtime.runner @ExtraArgs }
        "import-legacy" { & $PythonExe -m whale2.eval.import_legacy @ExtraArgs }
        "stats" { & $PythonExe -m whale2.eval.stats @ExtraArgs }
        "checkin" { & $PythonExe -m whale2.tools.checkin @ExtraArgs }
        "gui" {
            # pythonw.exe 本身无控制台黑框；绝不能传 -WindowStyle Hidden，否则 tkinter 主窗口也可能被 SW_HIDE 隐藏
            Start-Process -FilePath $PythonwExe `
                -ArgumentList @("-m", "whale2.launcher_ui") `
                -WorkingDirectory $RepoRoot
            exit 0
        }
        "app" {
            # 一体化桌面宿主：无黑框后台常驻托盘 + 无头静默托管 LLBot 与鲸鲸 + 独立应用窗口
            Start-Process -FilePath $PythonwExe `
                -ArgumentList @("-m", "whale2.desktop.app") `
                -WorkingDirectory $RepoRoot
            exit 0
        }
        "package" {
            $BuildPath = Join-Path $RepoRoot "bin/desktop-build"
            New-Item -ItemType Directory -Path $BuildPath -Force | Out-Null
            $PackArgs = @(
                "--onefile", "--windowed", "--noconfirm", "--noupx", "--log-level", "WARN",
                "--name", "WhaleWhale", "--icon", "$RepoRoot/src/whale2/web/static/whale.ico",
                "--workpath", $BuildPath, "--specpath", $BuildPath, "--distpath", "$RepoRoot/dist",
                "--paths", "$RepoRoot/src",
                "--add-data", "$RepoRoot/src/whale2/web/static:whale2/web/static",
                "--add-data", "$RepoRoot/templates/workspace:templates/workspace",
                "--collect-submodules", "websockets.asyncio",
                "--hidden-import", "websockets.asyncio.client",
                "$RepoRoot/src/whale2/desktop/app.py"
            )
            & $PythonExe -m PyInstaller @PackArgs
        }
        "shortcut" {
            $CustomIconPath = Join-Path $RepoRoot "workspace\assets\app.ico"
            $DefaultIconPath = Join-Path $RepoRoot "src\whale2\web\static\whale.ico"
            $IconPath = if (Test-Path $CustomIconPath) { $CustomIconPath } else { $DefaultIconPath }
            $LaunchPyw = Join-Path $RepoRoot "scripts\launch_app.pyw"
            # Windows 11 开始菜单对带空格/跨盘仓库路径的 .ico 偶发不加载（显示白纸），
            # 同步一份到无空格的 %LOCALAPPDATA%\WhaleWhale\whale2.ico 确保 100% 稳定显示。
            $LocalIconDir = Join-Path $env:LOCALAPPDATA "WhaleWhale"
            New-Item -ItemType Directory -Force -Path $LocalIconDir | Out-Null
            $LocalIconPath = Join-Path $LocalIconDir "whale2.ico"
            if (Test-Path $IconPath) {
                Copy-Item -LiteralPath $IconPath -Destination $LocalIconPath -Force
            }
            $WshShell = New-Object -ComObject WScript.Shell
            $Targets = @(
                (Join-Path ([Environment]::GetFolderPath("Desktop")) "鲸鲸 2.0.lnk"),
                (Join-Path ([Environment]::GetFolderPath("Programs")) "鲸鲸 2.0.lnk")
            )
            foreach ($ShortcutPath in $Targets) {
                if (Test-Path -LiteralPath $ShortcutPath) {
                    Remove-Item -LiteralPath $ShortcutPath -Force
                }
                $Shortcut = $WshShell.CreateShortcut($ShortcutPath)
                $Shortcut.TargetPath = $PythonwExe
                $Shortcut.Arguments = "`"$LaunchPyw`""
                $Shortcut.WorkingDirectory = $RepoRoot
                $Shortcut.Description = "鲸鲸 2.0 一体化桌面应用（点开即自动拉起 magpie、LLBot 与鲸鲸）"
                if (Test-Path $LocalIconPath) {
                    $Shortcut.IconLocation = "$LocalIconPath,0"
                }
                $Shortcut.Save()
                Write-Host "已创建快捷方式：$ShortcutPath" -ForegroundColor Green
            }
            # 通知 Windows Shell 立即刷新图标缓存
            Add-Type -Namespace WhaleShell -Name Native -MemberDefinition '[System.Runtime.InteropServices.DllImport("shell32.dll")] public static extern void SHChangeNotify(int eventId, int flags, System.IntPtr item1, System.IntPtr item2);' -ErrorAction SilentlyContinue
            [WhaleShell.Native]::SHChangeNotify(0x08000000, 0, [IntPtr]::Zero, [IntPtr]::Zero)
            exit 0
        }
    }
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
