#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateNotNullOrEmpty()]
    [string]$TargetDir = (Join-Path $HOME '.gemini/config/plugins/subagent-cockpit'),
    [switch]$RebuildUi
)

$ErrorActionPreference = 'Stop'
$repository = 'https://github.com/emmmmmzoz/Subagent-Cockpit-Gemini-Codex-DSH.git'
$pythonVersionProbe = 'import sys; sys.exit(sys.version_info < (3, 10))'

function Test-InstallerCommand {
    param([string]$Executable, [string[]]$Arguments)

    $ErrorActionPreference = 'Continue'
    & $Executable @Arguments *> $null
    $commandSucceeded = $?
    return ($commandSucceeded -and $LASTEXITCODE -eq 0)
}

function Invoke-InstallerCommand {
    param([string]$Executable, [string[]]$Arguments)

    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Executable exited with status $LASTEXITCODE."
    }
}

function Copy-PluginEntry {
    param([System.IO.FileSystemInfo]$Entry, [string]$Destination)

    if ($Entry.FullName -eq $target -or
        ($Entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -or
        $Entry.Name -match '^(?:\.git|\.venv|venv|telemetry|node_modules|__pycache__|\.env(?:\..*)?|\.DS_Store|Thumbs\.db)$|(?:\.py[cod]|\$py\.class|\.bak|\.log)$') {
        return
    }

    if ($Entry -is [System.IO.DirectoryInfo]) {
        [void][System.IO.Directory]::CreateDirectory($Destination)
        foreach ($child in Get-ChildItem -LiteralPath $Entry.FullName -Force) {
            Copy-PluginEntry $child (Join-Path $Destination $child.Name)
        }
    } else {
        [System.IO.File]::Copy($Entry.FullName, $Destination, $true)
    }
}

$pythonCommand = $null
$pythonArgs = @()
foreach ($candidate in 'py', 'python', 'python3') {
    $command = Get-Command $candidate -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $command) { continue }

    $prefix = @()
    if ($candidate -eq 'py') { $prefix = @('-3') }
    if (Test-InstallerCommand $command.Source ($prefix + @('-c', $pythonVersionProbe))) {
        $pythonCommand = $command.Source
        $pythonArgs = $prefix
        break
    }
}
if (-not $pythonCommand) { throw 'Python 3.10 or later is required.' }

$target = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($TargetDir)
[void][System.IO.Directory]::CreateDirectory($target)
$target = (Get-Item -LiteralPath $target).FullName
if ($target.Length -gt [System.IO.Path]::GetPathRoot($target).Length) {
    $target = $target.TrimEnd([char[]]@('\', '/'))
}

if ($PSScriptRoot -and
    (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'plugin.json') -PathType Leaf) -and
    (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'server.py') -PathType Leaf)) {
    $source = (Get-Item -LiteralPath $PSScriptRoot).FullName
    if ($source -ne $target) {
        $rootFiles = @('plugin.json', 'mcp_config.json', 'mcp_config.example.json', 'requirements.txt',
            'install.sh', 'install.ps1', 'README.md', 'LICENSE', '.gitignore', 'assets', 'engines', 'skills')
        foreach ($entry in Get-ChildItem -LiteralPath $source -Force) {
            if ($entry.Name -in $rootFiles -or ($entry -is [System.IO.FileInfo] -and $entry.Extension -eq '.py')) {
                Copy-PluginEntry $entry (Join-Path $target $entry.Name)
            }
        }

        $targetExtension = Join-Path $target 'extension'
        [void][System.IO.Directory]::CreateDirectory($targetExtension)
        foreach ($name in 'package.json', 'package-lock.json', 'build.mjs', 'src', 'dist') {
            $path = Join-Path (Join-Path $source 'extension') $name
            if (Test-Path -LiteralPath $path) {
                Copy-PluginEntry (Get-Item -LiteralPath $path -Force) (Join-Path $targetExtension $name)
            }
        }
    }
} else {
    Invoke-InstallerCommand 'git' @('clone', '--', $repository, $target)
}

$requirements = Join-Path $target 'requirements.txt'
if (-not (Test-Path -LiteralPath $requirements -PathType Leaf)) {
    throw 'Missing requirements.txt in the plugin directory.'
}

$venv = Join-Path $target '.venv'
$venvPython = Join-Path $venv 'Scripts/python.exe'
$venvProbe = 'import sys; sys.exit(sys.version_info < (3, 10) or sys.prefix == sys.base_prefix)'
if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf) -or
    -not (Test-InstallerCommand $venvPython @('-c', $venvProbe))) {
    Invoke-InstallerCommand $pythonCommand ($pythonArgs + @('-m', 'venv', $venv))
}
Invoke-InstallerCommand $venvPython @('-m', 'pip', '--require-virtualenv', 'install', '--quiet', '--upgrade', 'pip')
Invoke-InstallerCommand $venvPython @('-m', 'pip', '--require-virtualenv', 'install', '--quiet', '-r', $requirements)

$cockpitHtml = Join-Path $target 'extension/dist/cockpit.html'
$uiOk = $true
if ($RebuildUi -or -not (Test-Path -LiteralPath $cockpitHtml -PathType Leaf) -or
    (Get-Item -LiteralPath $cockpitHtml).Length -eq 0) {
    $npm = Get-Command npm.cmd -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $npm) {
        Write-Warning 'The Cockpit UI build requires npm. Install Node.js or use a release with a prebuilt cockpit.html.'
        $uiOk = $false
    } else {
        try {
            Push-Location -LiteralPath (Join-Path $target 'extension')
            try {
                Invoke-InstallerCommand $npm.Source @('install')
                Invoke-InstallerCommand $npm.Source @('run', 'build')
            } finally {
                Pop-Location
            }
        } catch {
            Write-Warning "Cockpit UI build failed. $_"
            $uiOk = $false
        }
    }
}

Write-Host "`nDoctor / Health Check"
$healthy = $true
if (Test-InstallerCommand $venvPython @('-c', 'import mcp, sys; sys.exit(sys.prefix == sys.base_prefix)')) {
    Write-Host '[OK] .venv and import mcp'
} else {
    Write-Host '[FAIL] .venv or import mcp'
    $healthy = $false
}
foreach ($config in 'plugin.json', 'mcp_config.json') {
    if (Test-InstallerCommand $venvPython @('-m', 'json.tool', (Join-Path $target $config))) {
        Write-Host "[OK] $config"
    } else {
        Write-Host "[FAIL] $config is missing or contains invalid JSON"
        $healthy = $false
    }
}
if (Test-Path -LiteralPath (Join-Path $target 'launcher.py') -PathType Leaf) {
    Write-Host '[OK] launcher.py'
} else {
    Write-Host '[FAIL] launcher.py is required by mcp_config.json'
    $healthy = $false
}
if ($uiOk -and (Test-Path -LiteralPath $cockpitHtml -PathType Leaf) -and
    (Get-Item -LiteralPath $cockpitHtml).Length -gt 0) {
    Write-Host '[OK] extension/dist/cockpit.html'
} else {
    Write-Host '[FAIL] Cockpit UI is missing or its rebuild failed'
    $healthy = $false
}
if (-not (Test-Path -LiteralPath (Join-Path $target 'assets/logo.svg') -PathType Leaf)) {
    Write-Warning 'assets/logo.svg referenced by plugin.json is missing'
}
$launcherPython = Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $launcherPython -or -not (Test-InstallerCommand $launcherPython.Source @('-c', $pythonVersionProbe))) {
    Write-Warning 'Antigravity needs Python 3.10+ available as python on its PATH'
}
foreach ($cli in 'codex', 'dsh') {
    if (Get-Command $cli -CommandType Application -ErrorAction SilentlyContinue) {
        Write-Host "[OK] $cli CLI"
    } else {
        Write-Warning "$cli CLI is not on PATH"
    }
}
Write-Host 'Enable or refresh Subagent Cockpit in Antigravity Customizations. The MCP configuration and skill are bundled.'
if (-not $healthy) { throw 'Subagent Cockpit failed its health check.' }
