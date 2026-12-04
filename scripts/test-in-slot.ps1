param (
    [string[]]$Module = @(),
    [string]$DocType = "",
    [string[]]$Test = @(),
    [string]$Execute = "",
    [ValidateSet("", "start", "stop", "foreground")]
    [string]$Serve = "",
    [int]$Slot = 0,
    [int]$Slots = 5,
    [switch]$FreshDb = $false,
    [switch]$CleanReinstall = $false,
    [switch]$FullUpstreamReinstall = $false,
    [switch]$KeepDb = $false,
    [switch]$SkipMigrate = $false,
    [switch]$ForceMigrate = $false,
    [switch]$ForceSkipMigrate = $false,
    [switch]$AllowParallelSlots = $false,
    [switch]$IsolatedModules = $false,
    [switch]$ChecksumSync = $false,
    [string]$Worktree = "",
    [string[]]$ExtraArgs = @(),
    [string]$RemoteHost = "",
    [switch]$UseWsl = $false,
    [string]$Distro = ""
)

$ErrorActionPreference = "Stop"

if ($Worktree) {
    $ResolvedRepo = (Resolve-Path $Worktree).Path
} else {
    $ResolvedRepo = (Resolve-Path "$PSScriptRoot\..").Path
}

$GitTop = (git -C $ResolvedRepo rev-parse --show-toplevel 2>$null)
if ($LASTEXITCODE -eq 0 -and $GitTop) {
    $WorktreeRoot = [System.IO.Path]::GetFullPath($GitTop.Trim().Replace('/', '\')).TrimEnd('\')
    $Branch = (git -C $WorktreeRoot rev-parse --abbrev-ref HEAD 2>$null)
    $HeadSha = (git -C $WorktreeRoot rev-parse HEAD 2>$null)
} else {
    $WorktreeRoot = [System.IO.Path]::GetFullPath($ResolvedRepo).TrimEnd('\')
    $Branch = "nogit"
    $HeadSha = "nogit"
}

$IsmFrappeDir = Join-Path $WorktreeRoot "ism-frappe"
if (-not (Test-Path (Join-Path $IsmFrappeDir "pyproject.toml"))) {
    if (Test-Path (Join-Path $ResolvedRepo "pyproject.toml")) {
        $IsmFrappeDir = $ResolvedRepo
    } else {
        Write-Error "Could not locate ism-frappe/pyproject.toml under '$WorktreeRoot'."
        exit 1
    }
}

function Expand-CsvArgs {
    param ([string[]]$Values)
    $out = @()
    foreach ($v in $Values) {
        if (-not $v) { continue }
        foreach ($part in ($v -split ',')) {
            $trimmed = $part.Trim()
            if ($trimmed) { $out += $trimmed }
        }
    }
    return $out
}

function Quote-BashArg {
    param ([string]$Value)
    return "'" + $Value.Replace("'", "'\''") + "'"
}

function Get-ShortSha256Hex {
    param ([string]$Text)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($Text)
        $hash = $sha.ComputeHash($bytes)
        return ([System.BitConverter]::ToString($hash).Replace("-", "").ToLowerInvariant()).Substring(0, 8)
    } finally {
        $sha.Dispose()
    }
}

function Stop-LocalSlotTunnel {
    param ([int]$SlotNum)
    $PidFile = Join-Path $env:TEMP "ism-slot-$SlotNum-tunnel.pid"
    if (Test-Path $PidFile) {
        $rawPid = (Get-Content -Raw $PidFile -ErrorAction SilentlyContinue)
        if ($rawPid -and $rawPid.Trim() -match '^\d+$') {
            Stop-Process -Id ([int]$rawPid.Trim()) -Force -ErrorAction SilentlyContinue
        }
        Remove-Item -Force $PidFile -ErrorAction SilentlyContinue
    }
}

$Mode = "test"
if ($Serve) {
    $Mode = "serve"
} elseif ($Execute) {
    $Mode = "execute"
}

$WorktreeId = $WorktreeRoot.ToLowerInvariant().Replace('\', '/')
$BranchVal = if ($Branch) { $Branch.Trim() } else { "detached" }
$HeadVal = if ($HeadSha) { $HeadSha.Trim() } else { "unknown" }

$UseRemote = (-not $UseWsl)
$EffectiveRemote = if ($RemoteHost) { $RemoteHost } elseif ($env:ISM_REMOTE_HOST) { $env:ISM_REMOTE_HOST } else { "ism-lightspeed-srv" }

if ($UseRemote) {
    if ($BranchVal -eq "nogit" -or $HeadVal -eq "nogit") {
        Write-Error "Remote pure-Git slot mode requires '$WorktreeRoot' to be a Git repository."
        exit 1
    }

    $WtHash = Get-ShortSha256Hex -Text $WorktreeId
    $RemoteRepoUrl = "ssh://${EffectiveRemote}/srv/git/ism.git"

    $ArgList = @(
        "--worktree-id", $WorktreeId,
        "--branch", $BranchVal,
        "--head", $HeadVal,
        "--slot", "$Slot",
        "--slots", "$Slots",
        "--mode", $Mode
    )

    if (-not ($Mode -eq "serve" -and $Serve -eq "stop")) {
        $CommitSha = $HeadVal
        $Dirty = (git -C $WorktreeRoot status --porcelain -- ism-frappe)
        if ($LASTEXITCODE -ne 0) {
            Write-Error "Failed to check git status under '$WorktreeRoot'."
            exit 1
        }
        if ($Dirty) {
            Write-Host "[test-in-slot] Packaging uncommitted ism-frappe changes into ephemeral test commit..." -ForegroundColor Cyan
            $TempIdx = Join-Path $env:TEMP ("ism-slot-idx-" + [Guid]::NewGuid().ToString("N"))
            $env:GIT_INDEX_FILE = $TempIdx
            try {
                git -C $WorktreeRoot read-tree HEAD
                if ($LASTEXITCODE -ne 0) { throw "git read-tree HEAD failed" }
                git -C $WorktreeRoot add -A -- ism-frappe
                if ($LASTEXITCODE -ne 0) { throw "git add -A -- ism-frappe failed" }
                $TreeSha = ((git -C $WorktreeRoot write-tree) | Out-String).Trim()
                if ($LASTEXITCODE -ne 0 -or -not $TreeSha) { throw "git write-tree failed" }
                $CommitSha = ((git -C $WorktreeRoot commit-tree $TreeSha -p HEAD -m "WIP slot test ($BranchVal)") | Out-String).Trim()
                if ($LASTEXITCODE -ne 0 -or -not $CommitSha) { throw "git commit-tree failed" }
            } finally {
                Remove-Item Env:GIT_INDEX_FILE -ErrorAction SilentlyContinue
                if (Test-Path $TempIdx) { Remove-Item -Force $TempIdx -ErrorAction SilentlyContinue }
            }
        }

        git -C $WorktreeRoot push --quiet --force $RemoteRepoUrl "${CommitSha}:refs/slots/${WtHash}"
        if ($LASTEXITCODE -ne 0) {
            Write-Error "Failed to push test commit $CommitSha to $RemoteRepoUrl."
            exit 1
        }

        $ArgList += @("--git-repo", "/srv/git/ism.git", "--commit", $CommitSha)
    }

    if ($FreshDb) { $ArgList += "--fresh-db" }
    if ($CleanReinstall) { $ArgList += "--clean-reinstall" }
    if ($FullUpstreamReinstall) { $ArgList += "--full-upstream-reinstall" }
    if ($KeepDb) { $ArgList += "--keep-db" }
    if ($SkipMigrate) { $ArgList += "--skip-migrate" }
    if ($ForceMigrate) { $ArgList += "--force-migrate" }
    if ($ForceSkipMigrate) { $ArgList += "--force-skip-migrate" }
    if ($AllowParallelSlots) { $ArgList += "--allow-parallel-slots" }
    if ($IsolatedModules) { $ArgList += "--isolated-modules" }
    if ($ChecksumSync) { $ArgList += "--checksum-sync" }

    foreach ($m in (Expand-CsvArgs -Values $Module)) { $ArgList += @("--module", $m) }
    if ($DocType) { $ArgList += @("--doctype", $DocType) }
    foreach ($t in (Expand-CsvArgs -Values $Test)) { $ArgList += @("--test", $t) }
    if ($Execute) { $ArgList += @("--execute-fn", $Execute) }
    if ($Serve) { $ArgList += @("--serve-action", $Serve) }

    if ($ExtraArgs -and $ExtraArgs.Count -gt 0) {
        $ArgList += "--"
        $ArgList += $ExtraArgs
    }

    $QuotedArgs = ($ArgList | ForEach-Object { Quote-BashArg $_ }) -join " "
    $RemoteCmd = "source /srv/dev/scripts/slot-env.sh && bash /srv/dev/scripts/run-in-slot.sh $QuotedArgs"

    if ($Mode -eq "serve" -and $Serve -eq "stop") {
        if ($Slot -gt 0) {
            Stop-LocalSlotTunnel -SlotNum $Slot
        } else {
            1..5 | ForEach-Object { Stop-LocalSlotTunnel -SlotNum $_ }
        }
    }

    if ($Mode -eq "serve" -and $Serve -eq "start") {
        $OutLines = @()
        & ssh -o BatchMode=yes $EffectiveRemote $RemoteCmd 2>&1 | ForEach-Object {
            $line = "$_"
            $OutLines += $line
            Write-Host $line
        }
        $Rc = $LASTEXITCODE
        if ($Rc -ne 0) { exit $Rc }

        $LeasedSlot = $Slot
        foreach ($line in $OutLines) {
            if ($line -match 'slot-([1-5])') {
                $LeasedSlot = [int]$Matches[1]
            }
        }
        if ($LeasedSlot -ge 1 -and $LeasedSlot -le 5) {
            Stop-LocalSlotTunnel -SlotNum $LeasedSlot
            $Port = 8000 + $LeasedSlot
            $Proc = Start-Process -FilePath "ssh" -ArgumentList @(
                "-o", "BatchMode=yes",
                "-o", "ExitOnForwardFailure=yes",
                "-N",
                "-L", "${Port}:127.0.0.1:${Port}",
                $EffectiveRemote
            ) -WindowStyle Hidden -PassThru
            $PidFile = Join-Path $env:TEMP "ism-slot-$LeasedSlot-tunnel.pid"
            [System.IO.File]::WriteAllText($PidFile, "$($Proc.Id)", [System.Text.UTF8Encoding]::new($false))

            $TunnelOk = $false
            for ($i = 0; $i -lt 15; $i++) {
                if ($Proc.HasExited) { break }
                try {
                    $resp = Invoke-WebRequest -Uri "http://127.0.0.1:${Port}/api/method/ping" -TimeoutSec 2 -UseBasicParsing
                    if ($resp.StatusCode -eq 200) { $TunnelOk = $true; break }
                } catch {}
                Start-Sleep -Milliseconds 300
            }
            if ($TunnelOk) {
                Write-Host "[test-in-slot] Local browser tunnel ready: http://localhost:${Port} (PID $($Proc.Id))" -ForegroundColor Green
            } else {
                Write-Warning "Remote slot-$LeasedSlot is up, but local SSH tunnel on :$Port did not respond within 5s."
            }
        }
        exit 0
    }

    & ssh -o BatchMode=yes $EffectiveRemote $RemoteCmd
    exit $LASTEXITCODE
}

# Legacy WSL fallback (-UseWsl)
function Ensure-LfNoBom {
    param ([string]$FilePath)
    if (-not (Test-Path $FilePath)) { return }
    $bytes = [System.IO.File]::ReadAllBytes($FilePath)
    $hasBom = ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)
    $hasCr = ($bytes -contains 0x0D)
    if ($hasBom -or $hasCr) {
        $text = [System.Text.Encoding]::UTF8.GetString($bytes)
        if ($hasBom) { $text = $text.TrimStart([char]0xFEFF) }
        $text = $text.Replace("`r`n", "`n").Replace("`r", "`n")
        [System.IO.File]::WriteAllBytes($FilePath, ([System.Text.UTF8Encoding]::new($false)).GetBytes($text))
    }
}

function ConvertTo-WslPath {
    param ([string]$WinPath, [string]$DistroName)
    $norm = $WinPath.Replace('\', '/')
    if ($norm -match '^([A-Za-z]):/(.*)$') {
        return "/mnt/$($Matches[1].ToLowerInvariant())/$($Matches[2].TrimEnd('/'))"
    }
    $resolved = (wsl -d $DistroName --exec wslpath -u "$norm").Trim()
    if ($LASTEXITCODE -ne 0 -or -not $resolved) {
        Write-Error "Failed to convert '$norm' to WSL path."
        exit 1
    }
    return $resolved
}

$DefaultDistro = if ($env:ISM_WSL_DISTRO) { $env:ISM_WSL_DISTRO } else { "Ubuntu" }
$TargetDistro = if ($Distro) { $Distro } else { $DefaultDistro }
$WslSourceDir = ConvertTo-WslPath -WinPath $IsmFrappeDir -DistroName $TargetDistro

$WinCommonPath = (Resolve-Path (Join-Path $PSScriptRoot "wsl\slot-common.sh")).Path
Ensure-LfNoBom -FilePath $WinCommonPath
$WinRunnerRealPath = (Resolve-Path (Join-Path $PSScriptRoot "wsl\run-in-slot.sh")).Path
Ensure-LfNoBom -FilePath $WinRunnerRealPath
$WslRunnerPath = ConvertTo-WslPath -WinPath $WinRunnerRealPath -DistroName $TargetDistro

$ArgList = @(
    "--worktree-id", $WorktreeId,
    "--source-dir", $WslSourceDir,
    "--branch", $BranchVal,
    "--head", $HeadVal,
    "--slot", "$Slot",
    "--slots", "$Slots",
    "--mode", $Mode
)

if ($FreshDb) { $ArgList += "--fresh-db" }
if ($CleanReinstall) { $ArgList += "--clean-reinstall" }
if ($FullUpstreamReinstall) { $ArgList += "--full-upstream-reinstall" }
if ($KeepDb) { $ArgList += "--keep-db" }
if ($SkipMigrate) { $ArgList += "--skip-migrate" }
if ($ForceMigrate) { $ArgList += "--force-migrate" }
if ($ForceSkipMigrate) { $ArgList += "--force-skip-migrate" }
if ($AllowParallelSlots) { $ArgList += "--allow-parallel-slots" }
if ($IsolatedModules) { $ArgList += "--isolated-modules" }
if ($ChecksumSync) { $ArgList += "--checksum-sync" }

foreach ($m in (Expand-CsvArgs -Values $Module)) { $ArgList += @("--module", $m) }
if ($DocType) { $ArgList += @("--doctype", $DocType) }
foreach ($t in (Expand-CsvArgs -Values $Test)) { $ArgList += @("--test", $t) }
if ($Execute) { $ArgList += @("--execute-fn", $Execute) }
if ($Serve) { $ArgList += @("--serve-action", $Serve) }

if ($ExtraArgs -and $ExtraArgs.Count -gt 0) {
    $ArgList += "--"
    $ArgList += $ExtraArgs
}

wsl -d $TargetDistro --exec bash $WslRunnerPath @ArgList
exit $LASTEXITCODE
