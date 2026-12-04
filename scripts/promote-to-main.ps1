param (
    [switch]$AllowDirty = $false,
    [switch]$SkipSmokeTest = $false,
    [switch]$Fast = $false,
    [ValidateSet("bg-warm", "lazy", "eager", "none")]
    [string]$SlotSync = "bg-warm",
    [switch]$ForceMigrate = $false,
    [switch]$ForceGolden = $false,
    [switch]$RebuildBase = $false,
    [switch]$RunAgentOsTests = $false,
    [switch]$DeployStaging = $false,
    [string]$SmokeModule = "ism.tests.test_simulation_foundation,ism.tests.test_estimation_math",
    [string]$RemoteHost = "",
    [switch]$UseWsl = $false,
    [string]$Distro = ""
)

$ErrorActionPreference = "Stop"

if ($Fast) {
    $SkipSmokeTest = $true
    if (-not $PSBoundParameters.ContainsKey("SlotSync")) {
        $SlotSync = "lazy"
    }
}

function Test-PrimaryTrunkCheckout {
    param ([string]$CheckPath)
    $PrimaryRoot = if ($env:ISM_PRIMARY_REPO) { $env:ISM_PRIMARY_REPO } else { "D:\ism" }
    $ExpectedNorm = [System.IO.Path]::GetFullPath($PrimaryRoot).TrimEnd('\')

    $TopLevel = (git -C $CheckPath rev-parse --show-toplevel 2>$null)
    if ($LASTEXITCODE -ne 0 -or -not $TopLevel) { return $false, "path '$CheckPath' is not inside a git repository" }
    $TopNorm = [System.IO.Path]::GetFullPath($TopLevel.Trim().Replace('/', '\')).TrimEnd('\')
    if ($TopNorm -ine $ExpectedNorm) { return $false, "repo root '$TopNorm' is not primary checkout '$ExpectedNorm'" }

    $GitDir = (git -C $TopNorm rev-parse --path-format=absolute --git-dir 2>$null)
    $GitCommonDir = (git -C $TopNorm rev-parse --path-format=absolute --git-common-dir 2>$null)
    if ($LASTEXITCODE -ne 0 -or -not $GitDir -or -not $GitCommonDir) { return $false, "unable to inspect git worktree state" }
    $GitDirNorm = [System.IO.Path]::GetFullPath($GitDir.Trim().Replace('/', '\')).TrimEnd('\')
    $CommonDirNorm = [System.IO.Path]::GetFullPath($GitCommonDir.Trim().Replace('/', '\')).TrimEnd('\')
    if ($GitDirNorm -ine $CommonDirNorm) { return $false, "linked git worktree detected" }

    $Branch = (git -C $TopNorm rev-parse --abbrev-ref HEAD 2>$null)
    if ($LASTEXITCODE -ne 0 -or -not $Branch) { return $false, "unable to determine active git branch" }
    if ($Branch.Trim() -cne "main") { return $false, "active branch is '$($Branch.Trim())' (expected 'main')" }

    return $true, "ok"
}

$RepoRoot = (Resolve-Path "$PSScriptRoot\..").Path
$Ok, $Why = Test-PrimaryTrunkCheckout -CheckPath $RepoRoot
if (-not $Ok) {
    Write-Error "Refusing promote-to-main outside canonical primary trunk ($Why)."
    exit 1
}

if (-not $AllowDirty) {
    $Dirty = (git -C $RepoRoot status --porcelain)
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to check git status in '$RepoRoot'."
        exit 1
    }
    if ($Dirty) {
        Write-Error "Working tree '$RepoRoot' has uncommitted changes. Commit/stash first or pass -AllowDirty."
        exit 1
    }
}

$HeadSha = ((git -C $RepoRoot rev-parse HEAD 2>$null) | Out-String).Trim()
if (-not $HeadSha) { $HeadSha = "unknown" }

$UseRemote = (-not $UseWsl)
$EffectiveRemote = if ($RemoteHost) { $RemoteHost } elseif ($env:ISM_REMOTE_HOST) { $env:ISM_REMOTE_HOST } else { "ism-lightspeed-srv" }

if ($UseRemote) {
    $TotalSw = [System.Diagnostics.Stopwatch]::StartNew()
    $SyncMs = 0
    $StageAMs = 0
    $GoldenMs = 0
    $StageBMs = 0
    $GoldenRebuilt = $false

    # 1/5 Optional local ism-agent-os / hook unit tests
    $ShouldRunAgentOs = $RunAgentOsTests
    if (-not $ShouldRunAgentOs -and -not $SkipSmokeTest) {
        $TouchedHead = (git -C $RepoRoot diff --name-only HEAD~1..HEAD -- ism-agent-os .agents 2>$null)
        $TouchedDirty = (git -C $RepoRoot status --porcelain -- ism-agent-os .agents 2>$null)
        if ($TouchedHead -or $TouchedDirty) { $ShouldRunAgentOs = $true }
    }
    $AgentOsDir = Join-Path $RepoRoot "ism-agent-os"
    $StepSw = [System.Diagnostics.Stopwatch]::StartNew()
    if ($ShouldRunAgentOs -and (Test-Path (Join-Path $AgentOsDir "tests"))) {
        Write-Host "[promote-to-main] 1/5 Running ism-agent-os & guardrail unit tests..." -ForegroundColor Cyan
        $AgentOsPy = Join-Path $AgentOsDir ".venv\Scripts\python.exe"
        if (-not (Test-Path $AgentOsPy)) { $AgentOsPy = "python" }
        Push-Location $AgentOsDir
        try {
            & $AgentOsPy -m unittest discover -s tests
            $TestExit = $LASTEXITCODE
        } finally {
            Pop-Location
        }
        if ($TestExit -ne 0) {
            Write-Error "ism-agent-os unit tests failed; aborting promotion."
            exit $TestExit
        }
    }
    $StageAMs = [int]$StepSw.ElapsedMilliseconds

    # 2/5 Push main + subtree staging to LAN Linux bare repos and update dormant dev-bench template
    $StepSw.Restart()
    Write-Host "[promote-to-main] 2/5 Pushing main & ism-frappe subtree to $EffectiveRemote..." -ForegroundColor Cyan
    git -C $RepoRoot push --quiet "ssh://${EffectiveRemote}/srv/git/ism.git" "${HeadSha}:refs/heads/main"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    $RemoteFrappeName = "linux-frappe"
    $HasRemote = git -C $RepoRoot remote | Select-String -SimpleMatch -Quiet $RemoteFrappeName
    if (-not $HasRemote) {
        git -C $RepoRoot remote add $RemoteFrappeName "ssh://${EffectiveRemote}/srv/git/ism-frappe.git"
    }
    & "$PSScriptRoot\push-deploy-subtree.ps1" -Remote $RemoteFrappeName -Branch staging
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    & ssh -o BatchMode=yes $EffectiveRemote "git -C /srv/dev/frappe-bench/apps/ism fetch /srv/git/ism-frappe.git staging && git -C /srv/dev/frappe-bench/apps/ism checkout --detach FETCH_HEAD"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    $SyncMs = [int]$StepSw.ElapsedMilliseconds

    # 3/5 Optional Staging bench rollout
    if ($DeployStaging) {
        Write-Host "[promote-to-main] 3/5 Deploying staging branch to staging.localhost..." -ForegroundColor Cyan
        & ssh -o BatchMode=yes $EffectiveRemote "bash /srv/scripts/deploy-staging.sh origin/staging"
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } else {
        Write-Host "[promote-to-main] 3/5 Staging bench unchanged (pass -DeployStaging to roll out)." -ForegroundColor DarkGray
    }

    # 4/5 Refresh remote Golden DB snapshot
    $StepSw.Restart()
    if ($SlotSync -eq "none") {
        Write-Host "[promote-to-main] 4/5 Golden DB & slot refresh skipped (-SlotSync none)." -ForegroundColor Yellow
    } else {
        $Step4Sync = if ($SlotSync -eq "bg-warm" -and -not $SkipSmokeTest) { "lazy" } else { $SlotSync }
        Write-Host "[promote-to-main] 4/5 Refreshing remote golden DB snapshot (slot_sync=$SlotSync)..." -ForegroundColor Cyan
        $ProvParams = @{
            RefreshGolden = $true
            SlotSync      = $Step4Sync
            RemoteHost    = $EffectiveRemote
        }
        if ($ForceGolden) { $ProvParams["ForceGolden"] = $true }
        if ($RebuildBase) { $ProvParams["RebuildBase"] = $true }
        & "$PSScriptRoot\provision-bench-slots.ps1" @ProvParams | ForEach-Object {
            $line = "$_"
            if ($line -match 'golden_rebuilt=1') { $GoldenRebuilt = $true }
            Write-Host $line
        }
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    $GoldenMs = [int]$StepSw.ElapsedMilliseconds

    # 5/5 Stage B Isolated Smoke Suite on remote slot
    $StepSw.Restart()
    if (-not $SkipSmokeTest) {
        Write-Host "[promote-to-main] 5/5 Stage B: Running isolated smoke suite ($SmokeModule) on $EffectiveRemote..." -ForegroundColor Cyan
        & "$PSScriptRoot\test-in-slot.ps1" -Module $SmokeModule -RemoteHost $EffectiveRemote
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } else {
        Write-Host "[promote-to-main] 5/5 Stage B skipped (-SkipSmokeTest)." -ForegroundColor Yellow
    }
    $StageBMs = [int]$StepSw.ElapsedMilliseconds

    if ($SlotSync -eq "bg-warm" -and -not $SkipSmokeTest) {
        $BgCmd = @'
source /srv/dev/scripts/slot-env.sh
if command -v setsid >/dev/null 2>&1; then
  setsid bash /srv/dev/scripts/provision-slots.sh --slots 5 --warm-stale </dev/null >>/tmp/ism-bench-slots/bg-warm.log 2>&1 &
else
  nohup bash /srv/dev/scripts/provision-slots.sh --slots 5 --warm-stale </dev/null >>/tmp/ism-bench-slots/bg-warm.log 2>&1 &
fi
'@ -replace "`r", ""
        & ssh -o BatchMode=yes $EffectiveRemote $BgCmd | Out-Null
    }

    $TotalMs = [int]$TotalSw.ElapsedMilliseconds
    $GoldMode = if ($SlotSync -eq "none") { "skipped" } elseif ($GoldenRebuilt) { "rebuilt" } else { "cached" }
    Write-Host ("[promote-to-main] Trunk promotion complete in {0:N1}s (sync={1:N1}s, golden={2:N1}s [{3}], stageB={4:N1}s)." -f `
        ($TotalMs / 1000.0), ($SyncMs / 1000.0), ($GoldenMs / 1000.0), $GoldMode, ($StageBMs / 1000.0)) -ForegroundColor Green
    exit 0
}

Write-Error "Legacy WSL promote-to-main mode has been retired; remove -UseWsl to promote via $EffectiveRemote."
exit 1
