# Install an insiders build of the Ravenstash CLI as rvs-insiders on Windows x64.
#
# Insiders builds are GitHub Actions artifacts of the insiders-build workflow,
# not releases, so this script needs an authenticated GitHub CLI (`gh auth
# login`). It installs the newest successful build, or the run given with
# -RunId, beside any stable rvs and never over it.
#
# Before anything is installed, the script checks that:
# - the run is a successful insiders-build run of a commit on main;
# - the archive matches the build's SHA-256 inventory; and
# - the archive's build-provenance attestation was signed by insiders-build.yml
#   running on refs/heads/main of this repository (needs gh 2.68 or later).
[CmdletBinding()]
param(
    [string]$RunId,
    [string]$InstallRoot
)

$ErrorActionPreference = "Stop"
$Repository = "rvstash/ravenstash-cli"
$WorkflowPath = ".github/workflows/insiders-build.yml"
$AssetStem = "ravenstash-cli-insiders"
$CommandName = "rvs-insiders"
# Present in an install root this script created; it never writes to another.
$RootMarker = ".rvs-insiders-install-root"

if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
    throw "The GitHub CLI is required: https://cli.github.com"
}
if ([System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString() -ne "X64") {
    throw "Insiders builds exist for Windows x64 only"
}
$Platform = "windows-amd64"

# Responses are parsed here rather than with --jq: Windows PowerShell 5.1
# mangles quotes inside arguments to native programs.
function Invoke-GitHubApi([string]$Path) {
    $response = gh api $Path
    if ($LASTEXITCODE -ne 0) { throw "GitHub API request failed: $Path" }
    return ($response | Out-String | ConvertFrom-Json)
}

if (-not $RunId) {
    $latest = @((Invoke-GitHubApi "repos/$Repository/actions/workflows/insiders-build.yml/runs?branch=main&status=success&per_page=1").workflow_runs)
    if ($latest.Count -lt 1) { throw "No successful insiders build was found" }
    $RunId = [string]$latest[0].id
}
if ($RunId -notmatch '^[0-9]+$') { throw "RunId must be a GitHub Actions run number" }

$run = Invoke-GitHubApi "repos/$Repository/actions/runs/$RunId"
if ($run.path -cne $WorkflowPath -or $run.head_branch -cne "main" -or $run.event -cne "workflow_dispatch" -or $run.conclusion -cne "success") {
    throw "Run $RunId is not a successful insiders build on main"
}
# A tag can also be named main: the workflow commit itself must be on main.
if ($run.head_sha -cnotmatch '^[0-9a-f]{40}$') { throw "Run $RunId has no workflow commit" }
$onMain = (Invoke-GitHubApi "repos/$Repository/compare/refs/heads/main...$($run.head_sha)").status
if ($onMain -cne "identical" -and $onMain -cne "behind") {
    throw "Run $RunId ran workflow commit $($run.head_sha), which is not on main"
}

$temporary = Join-Path ([System.IO.Path]::GetTempPath()) ("$AssetStem-install-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $temporary | Out-Null
$staged = $null
try {
    Write-Host "Downloading insiders build run $RunId for $Platform"
    gh run download $RunId --repo $Repository --pattern "$AssetStem-build-*" --dir $temporary
    if ($LASTEXITCODE -ne 0) { throw "Could not download insiders build run $RunId" }

    $archives = @(Get-ChildItem -LiteralPath $temporary -Recurse -File | Where-Object { $_.Name -like "$AssetStem-v*-$Platform.zip" })
    if ($archives.Count -ne 1) { throw "Run $RunId has no single $Platform archive" }
    $archive = $archives[0]
    $version = $archive.Name.Substring("$AssetStem-v".Length)
    $version = $version.Substring(0, $version.Length - "-$Platform.zip".Length)
    if ($version -cnotmatch '^[0-9]+\.[0-9]+\.[0-9]+\.dev[1-9][0-9]*\+g[0-9a-f]{8}$') {
        throw "Unexpected archive name: $($archive.Name)"
    }

    $checksums = Join-Path $archive.DirectoryName "$AssetStem-v$version-checksums.txt"
    $line = Get-Content -LiteralPath $checksums | Where-Object { $_.EndsWith("  $($archive.Name)") } | Select-Object -First 1
    if (-not $line) { throw "The checksum inventory does not list $($archive.Name)" }
    $expected = ($line -split '\s+')[0].ToLowerInvariant()
    $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $archive.FullName).Hash.ToLowerInvariant()
    if ($actual -ne $expected) { throw "SHA-256 mismatch for $($archive.Name)" }

    # --source-ref arrived in gh 2.68. Probing with stderr redirected would
    # stop Windows PowerShell 5.1 under "Stop", so relax it for the probe.
    $ErrorActionPreference = "Continue"
    $attestationHelp = (gh attestation verify --help 2>&1 | Out-String)
    $ErrorActionPreference = "Stop"
    if ($attestationHelp -notlike "*--source-ref*") {
        throw "Verifying an insiders build needs GitHub CLI 2.68 or later: https://cli.github.com"
    }
    gh attestation verify $archive.FullName --repo $Repository `
        --cert-identity "https://github.com/$Repository/$WorkflowPath@refs/heads/main" `
        --source-ref refs/heads/main `
        --deny-self-hosted-runners | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "The build-provenance attestation of $($archive.Name) did not verify"
    }
    Write-Host "Verified the build provenance of $($archive.Name)"

    Expand-Archive -LiteralPath $archive.FullName -DestinationPath $temporary
    $source = Join-Path $temporary "$AssetStem-v$version-$Platform"
    if (-not (Test-Path -LiteralPath (Join-Path $source "$CommandName.exe") -PathType Leaf)) {
        throw "The archive has no $CommandName.exe launcher"
    }

    if (-not $InstallRoot) {
        $InstallRoot = Join-Path $env:LOCALAPPDATA "Ravenstash\$AssetStem"
    }
    $InstallRoot = [System.IO.Path]::GetFullPath($InstallRoot)
    $marker = Join-Path $InstallRoot $RootMarker
    # Only ever write into an empty directory or one this script created.
    if ((Test-Path -LiteralPath $InstallRoot) -and -not (Test-Path -LiteralPath $marker) -and
        @(Get-ChildItem -LiteralPath $InstallRoot -Force).Count -gt 0) {
        throw "$InstallRoot was not created by this script; choose another -InstallRoot"
    }
    New-Item -ItemType Directory -Force -Path $InstallRoot | Out-Null
    Set-Content -LiteralPath $marker -Value "" -Encoding ascii
    $bin = Join-Path $InstallRoot "bin"
    # Leftovers of earlier runs that could not delete the build they replaced.
    Get-ChildItem -LiteralPath $InstallRoot -Directory -Force |
        Where-Object { $_.Name -like ".previous-*" -or $_.Name -like ".staged-*" } |
        ForEach-Object { Remove-Item -Recurse -Force -LiteralPath $_.FullName -ErrorAction SilentlyContinue }

    $staged = Join-Path $InstallRoot (".staged-" + [guid]::NewGuid())
    Copy-Item -Recurse -LiteralPath $source -Destination $staged
    $previous = $null
    if (Test-Path -LiteralPath $bin) {
        # Windows refuses to move a directory whose programs are running, so
        # this either moves the whole build aside or changes nothing.
        $previous = Join-Path $InstallRoot (".previous-" + [guid]::NewGuid())
        try {
            Move-Item -LiteralPath $bin -Destination $previous
        } catch {
            throw "Could not replace $bin; close every running $CommandName and rerun this script"
        }
    }
    try {
        Move-Item -LiteralPath $staged -Destination $bin
    } catch {
        if ($previous) { Move-Item -LiteralPath $previous -Destination $bin }
        throw
    }
    $staged = $null
    if ($previous) { Remove-Item -Recurse -Force -LiteralPath $previous -ErrorAction SilentlyContinue }

    # Edit the stored user Path as written, so entries such as %USERPROFILE%
    # stay unexpanded, then tell running programs that the environment changed.
    $environment = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey("Environment")
    try {
        $stored = [string]$environment.GetValue("Path", "", [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        $entries = @($stored -split ';' | Where-Object { $_ })
        if ($entries -notcontains $bin) {
            $environment.SetValue("Path", (($entries + $bin) -join ';'), [Microsoft.Win32.RegistryValueKind]::ExpandString)
            try {
                Add-Type -Namespace RavenstashInsiders -Name Environment -MemberDefinition @'
[DllImport("user32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
public static extern System.IntPtr SendMessageTimeout(System.IntPtr window, uint message, System.UIntPtr wParam, string lParam, uint flags, uint timeout, out System.UIntPtr result);
'@
                $result = [System.UIntPtr]::Zero
                [void][RavenstashInsiders.Environment]::SendMessageTimeout([System.IntPtr]0xffff, 0x1A, [System.UIntPtr]::Zero, "Environment", 2, 5000, [ref]$result)
            } catch {
                Write-Warning "Added $bin to your Path; sign out and in again if new terminals do not see it"
            }
        }
    } finally {
        $environment.Close()
    }
    $env:Path = "$bin;$env:Path"
    & (Join-Path $bin "$CommandName.exe") --version
    if ($LASTEXITCODE -ne 0) { throw "The installed $CommandName did not start" }
    Write-Host "Open a new terminal, then run: $CommandName auth login"
}
finally {
    if ($staged -and (Test-Path -LiteralPath $staged)) { Remove-Item -Recurse -Force -LiteralPath $staged }
    if (Test-Path -LiteralPath $temporary) { Remove-Item -Recurse -Force -LiteralPath $temporary }
}
