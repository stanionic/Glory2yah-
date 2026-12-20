param(
    [string]$RepoDir = (Get-Location).Path,
    [string]$Commit = "",
    [string]$Remote = "origin",
    [string]$RemoteUrl = "https://github.com/stanionic/Glory2yah-.git",
    [string]$Branch = "main",
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

function Fail([string]$Message) {
    Write-Error $Message
    exit 1
}

$git = "C:\Program Files\Git\bin\git.exe"
if (-not (Test-Path -LiteralPath $git)) {
    $cmd = Get-Command git -ErrorAction SilentlyContinue
    if (-not $cmd) { Fail "Git is not installed or not on PATH." }
    $git = $cmd.Source
}

if (-not (Test-Path -LiteralPath (Join-Path $RepoDir ".git"))) {
    Fail "RepoDir is not a git repository: $RepoDir"
}

if (-not $Commit) {
    $Commit = (& $git -C $RepoDir rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $Commit) { Fail "Could not resolve HEAD in $RepoDir" }
}

# Verify the exact commit exists and has a single parent already on remote main.
$parentLine = (& $git -C $RepoDir rev-list --parents -n 1 $Commit 2>$null)
if ($LASTEXITCODE -ne 0 -or -not $parentLine) { Fail "Commit not found: $Commit" }
$parts = ($parentLine -split "\s+")
if ($parts.Count -ne 2) { Fail "Expected a single-parent commit, got: $parentLine" }
$parent = $parts[1]

Write-Host "Prepared commit : $Commit"
Write-Host "Parent          : $parent"

$remoteRef = (& $git ls-remote $RemoteUrl "refs/heads/$Branch" 2>$null)
if ($LASTEXITCODE -ne 0 -or -not $remoteRef) { Fail "Could not read $RemoteUrl refs/heads/$Branch" }
$remoteSha = (($remoteRef -split "\s+")[0])
Write-Host "Remote $Branch  : $remoteSha"

if ($remoteSha -ne $parent) {
    Fail "Remote $Branch moved (expected parent $parent, found $remoteSha). Refusing to overwrite remote work."
}

if ($DryRun) {
    Write-Host "DRY RUN: would push $Commit -> $RemoteUrl $Branch"
    exit 0
}

Write-Host "Pushing $Commit -> $RemoteUrl $Branch ..."
& $git -C $RepoDir push $RemoteUrl "${Commit}:refs/heads/$Branch"
if ($LASTEXITCODE -ne 0) { Fail "git push failed." }

$after = (& $git ls-remote $RemoteUrl "refs/heads/$Branch" 2>$null)
$afterSha = (($after -split "\s+")[0])
if ($afterSha -ne $Commit) {
    Fail "Remote verification failed: expected $Commit, found $afterSha"
}
Write-Host "OK: remote $Branch is now $afterSha"
Write-Host "Render: apply/sync render.yaml for Postgres + managed Redis; local dev uses SQLite + Redis."
