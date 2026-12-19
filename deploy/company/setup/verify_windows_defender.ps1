#requires -Version 5.1
<#
.SYNOPSIS
    Automated Windows Defender release gate for AURELIS Windows artifacts.

.DESCRIPTION
    Verifies file existence, optional SHA-256 integrity, runs a non-remediating
    Windows Defender custom scan (MpCmdRun.exe -ScanType 3 -DisableRemediation),
    checks Get-MpThreatDetection for detections matching the scanned file, and
    optionally runs a non-destructive smoke test (.exe /SELFTEST, .msi /a
    administrative extract, or .ps1 AST syntax check).

    Never disables Defender, never adds exclusions, and never prints secrets.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Path,

    [string]$ExpectedSha256 = '',

    [switch]$SmokeTest
)

$ErrorActionPreference = 'Stop'

function Write-GateLine {
    param([string]$Message)
    Write-Output "[defender-gate] $Message"
}

if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
    Write-GateLine "RESULT=FAIL REASON=FILE_NOT_FOUND PATH=$Path"
    exit 1
}

$item = Get-Item -LiteralPath $Path
$absPath = $item.FullName
$sizeBytes = $item.Length

# 1. Verify SHA-256 (note: Defender may block read if file is already quarantined).
try {
    $actualSha = (Get-FileHash -LiteralPath $absPath -Algorithm SHA256).Hash.ToLowerInvariant()
} catch {
    Write-GateLine "RESULT=FAIL REASON=HASH_READ_ERROR PATH=$absPath ERROR=$($_.Exception.Message)"
    exit 2
}

if (-not [string]::IsNullOrWhiteSpace($ExpectedSha256)) {
    $expectedNorm = $ExpectedSha256.Trim().ToLowerInvariant()
    if ($actualSha -ne $expectedNorm) {
        Write-GateLine "RESULT=FAIL REASON=SHA256_MISMATCH EXPECTED=$expectedNorm ACTUAL=$actualSha"
        exit 2
    }
}

Write-GateLine "FILE=$absPath SIZE=$sizeBytes SHA256=$actualSha"

# 2. Read-only Defender health status.
$rtEnabled = 'unknown'
$sigVer = 'unknown'
try {
    $mpStatus = Get-MpComputerStatus -ErrorAction Stop
    $rtEnabled = [string]$mpStatus.RealTimeProtectionEnabled
    $sigVer = [string]$mpStatus.AntivirusSignatureVersion
} catch {
    Write-GateLine "WARN=Get-MpComputerStatus_unavailable ERROR=$($_.Exception.Message)"
}
Write-GateLine "DEFENDER_REALTIME=$rtEnabled DEFENDER_SIG=$sigVer"

# 3. Run MpCmdRun.exe custom scan without remediation or exclusion changes.
$mpCmd = Join-Path $env:ProgramFiles 'Windows Defender\MpCmdRun.exe'
if (-not (Test-Path -LiteralPath $mpCmd -PathType Leaf)) {
    Write-GateLine "RESULT=FAIL REASON=MPCMDRUN_NOT_FOUND PATH=$mpCmd"
    exit 4
}

$scanStart = (Get-Date).AddSeconds(-2)
$mpOut = & $mpCmd -Scan -ScanType 3 -File $absPath -DisableRemediation 2>&1
$mpExit = $LASTEXITCODE
$mpSummary = ($mpOut | Out-String).Trim() -replace '\r?\n', ' | '
if ($mpSummary.Length -gt 300) {
    $mpSummary = $mpSummary.Substring(0, 300) + '...'
}
Write-GateLine "MPCMDRUN_EXIT=$mpExit OUTPUT=$mpSummary"

# 4. Query threat detections for this exact file since scan start.
$hits = @()
try {
    $threatMap = @{}
    Get-MpThreat -ErrorAction SilentlyContinue | ForEach-Object {
        $threatMap[[string]$_.ThreatID] = [string]$_.ThreatName
    }
    $detections = Get-MpThreatDetection -ErrorAction SilentlyContinue | Where-Object {
        $tInit = $_.InitialDetectionTime
        $tChg = $_.LastThreatStatusChangeTime
        $recent = (($null -ne $tInit) -and ($tInit -ge $scanStart)) -or (($null -ne $tChg) -and ($tChg -ge $scanStart))
        if (-not $recent) { return $false }
        $resJoined = ($_.Resources -join ';')
        return ($resJoined.IndexOf($absPath, [System.StringComparison]::OrdinalIgnoreCase) -ge 0)
    }
    foreach ($d in $detections) {
        $tid = [string]$d.ThreatID
        $tname = if ($threatMap.ContainsKey($tid)) { $threatMap[$tid] } else { 'unknown' }
        $hits += "ThreatID=$tid,ThreatName=$tname,ActionSuccess=$($d.ActionSuccess),Time=$($d.InitialDetectionTime)"
    }
} catch {
    Write-GateLine "WARN=Get-MpThreatDetection_unavailable ERROR=$($_.Exception.Message)"
}

if ($mpExit -ne 0 -or $hits.Count -gt 0) {
    $detail = if ($hits.Count -gt 0) { $hits -join '; ' } else { "MpCmdRun exit $mpExit" }
    Write-GateLine "RESULT=FAIL REASON=DEFENDER_DETECTED THREATS=$($hits.Count) DETAIL=$detail"
    exit 3
}

# 5. Optional non-destructive smoke test.
$smokeResult = 'skipped'
if ($SmokeTest) {
    $ext = $item.Extension.ToLowerInvariant()
    if ($ext -eq '.exe') {
        $p = Start-Process -FilePath $absPath -ArgumentList '/SELFTEST' -Wait -PassThru -ErrorAction Stop
        if ($p.ExitCode -ne 0) {
            Write-GateLine "RESULT=FAIL REASON=EXE_SELFTEST_FAILED EXITCODE=$($p.ExitCode)"
            exit 5
        }
        $smokeResult = 'exe-selftest-ok'
    } elseif ($ext -eq '.msi') {
        $tmpExtract = Join-Path $env:TEMP ("aurelis-msi-smoke-" + [guid]::NewGuid().ToString('N').Substring(0, 8))
        New-Item -ItemType Directory -Force -Path $tmpExtract | Out-Null
        try {
            $msiArgs = '/a "{0}" /qn TARGETDIR="{1}"' -f $absPath, $tmpExtract
            $p = Start-Process -FilePath (Join-Path $env:SystemRoot 'System32\msiexec.exe') -ArgumentList $msiArgs -Wait -PassThru -ErrorAction Stop
            if ($p.ExitCode -ne 0) {
                Write-GateLine "RESULT=FAIL REASON=MSI_EXTRACT_FAILED EXITCODE=$($p.ExitCode)"
                exit 5
            }
            $pyFound = @(Get-ChildItem -LiteralPath $tmpExtract -Recurse -Filter 'pythonw.exe' -ErrorAction SilentlyContinue)
            $pyzFound = @(Get-ChildItem -LiteralPath $tmpExtract -Recurse -Filter 'setup.pyz' -ErrorAction SilentlyContinue)
            if ($pyFound.Count -lt 1 -or $pyzFound.Count -lt 1) {
                Write-GateLine "RESULT=FAIL REASON=MSI_CONTENTS_INCOMPLETE PYTHONW=$($pyFound.Count) SETUP_PYZ=$($pyzFound.Count)"
                exit 5
            }
            $smokeResult = "msi-extract-ok(pythonw=$($pyFound.Count),setup_pyz=$($pyzFound.Count))"
        } finally {
            Remove-Item -LiteralPath $tmpExtract -Recurse -Force -ErrorAction SilentlyContinue
        }
    } elseif ($ext -eq '.ps1') {
        $tokens = $null
        $errors = $null
        [void][System.Management.Automation.Language.Parser]::ParseFile($absPath, [ref]$tokens, [ref]$errors)
        if ($errors -and $errors.Count -gt 0) {
            $firstErr = $errors[0].Message
            Write-GateLine "RESULT=FAIL REASON=PS1_PARSE_ERROR COUNT=$($errors.Count) FIRST=$firstErr"
            exit 5
        }
        $smokeResult = 'ps1-parse-ok'
    } else {
        $smokeResult = "unsupported-ext($ext)"
    }
}

Write-GateLine "RESULT=PASS THREATS=0 SMOKE=$smokeResult"
exit 0
