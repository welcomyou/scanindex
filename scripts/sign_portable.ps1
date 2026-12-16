# Authenticode-sign <dist>\ScanIndex.exe - optional step of build_portable.bat.
#
# Without a certificate configured the script prints [SKIP] and exits 0, so a
# build with no certificate works exactly as before (the exe just stays
# unsigned: "Unknown publisher" to Windows). When a
# certificate IS configured but signing fails, it exits 1 - never ship an
# unsigned build silently when the builder asked for a signed one.
#
# Configure via environment variables (either PFX file or certificate store):
#   SCANINDEX_SIGN_PFX            path to the .pfx file
#   SCANINDEX_SIGN_PFX_PASSWORD   password of the .pfx (optional)
#   SCANINDEX_SIGN_THUMBPRINT     SHA-1 thumbprint of a certificate in the
#                                 store - USB token / smart card / Cert:\CurrentUser\My
#   SCANINDEX_SIGN_TIMESTAMP      TSA URL (default http://timestamp.digicert.com),
#                                 or "none" for an offline build machine - the
#                                 signature then expires with the certificate
param(
    [Parameter(Mandatory = $true)]
    [string]$Exe
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $Exe -PathType Leaf)) {
    Write-Host "   [ERROR] Sign target not found: $Exe"
    exit 1
}

$pfx = $env:SCANINDEX_SIGN_PFX
$thumbprint = $env:SCANINDEX_SIGN_THUMBPRINT
if ([string]::IsNullOrWhiteSpace($pfx) -and [string]::IsNullOrWhiteSpace($thumbprint)) {
    Write-Host "   [SKIP] Code signing: set SCANINDEX_SIGN_PFX or SCANINDEX_SIGN_THUMBPRINT to sign."
    Write-Host "          Without a certificate the exe stays unsigned (Unknown Publisher)."
    exit 0
}

$timestampUrl = $env:SCANINDEX_SIGN_TIMESTAMP
if ([string]::IsNullOrWhiteSpace($timestampUrl)) {
    $timestampUrl = "http://timestamp.digicert.com"
}
function Find-SignTool {
    $command = Get-Command signtool.exe -ErrorAction SilentlyContinue
    if ($command) {
        return $command.Source
    }
    $kitsRoot = Join-Path ${env:ProgramFiles(x86)} "Windows Kits\10\bin"
    if (Test-Path -LiteralPath $kitsRoot) {
        # The bin folder also holds non-version entries such as "arm64".
        $versionDirs = Get-ChildItem -LiteralPath $kitsRoot -Directory |
            Where-Object { $_.Name -match '^\d+\.\d+\.\d+(\.\d+)?$' }
        $newest = $versionDirs |
            Sort-Object { [version]$_.Name } -Descending |
            ForEach-Object { Join-Path $_.FullName "x64\signtool.exe" } |
            Where-Object { Test-Path -LiteralPath $_ } |
            Select-Object -First 1
        if ($newest) {
            return $newest
        }
    }
    return $null
}

$signTool = Find-SignTool
if (-not $signTool) {
    Write-Host "   [ERROR] Signing was requested but signtool.exe was not found."
    Write-Host "           Install the Windows SDK feature 'Signing Tools for Desktop Apps'"
    Write-Host "           or add signtool.exe to PATH."
    exit 1
}

# /tr + /td: RFC-3161 timestamp so the signature outlives the certificate.
$signArgs = @("sign")
if ($timestampUrl -eq "none") {
    Write-Host "   [WARN] No timestamp requested (SCANINDEX_SIGN_TIMESTAMP=none): the signature expires with the certificate."
} else {
    $signArgs += @("/tr", $timestampUrl, "/td", "sha256")
}
$signArgs += @("/fd", "sha256")
if (-not [string]::IsNullOrWhiteSpace($pfx)) {
    $signArgs += @("/f", $pfx)
    if ($env:SCANINDEX_SIGN_PFX_PASSWORD) {
        $signArgs += @("/p", $env:SCANINDEX_SIGN_PFX_PASSWORD)
    }
} else {
    $signArgs += @("/sha1", $thumbprint)
}
$signArgs += $Exe

& $signTool @signArgs
if ($LASTEXITCODE -ne 0) {
    Write-Host "   [ERROR] signtool sign failed with exit code $LASTEXITCODE."
    exit 1
}

& $signTool verify /pa /q $Exe
if ($LASTEXITCODE -ne 0) {
    # An untrusted chain on THIS build machine (self-signed, or an internal CA
    # root not installed here) is not a broken signature - as long as the file
    # really is signed. Target machines must trust the issuer for it to show
    # as valid there.
    $signature = Get-AuthenticodeSignature -LiteralPath $Exe
    if ($signature.Status -eq "NotSigned") {
        Write-Host "   [ERROR] signtool verify failed and the file is not signed."
        exit 1
    }
    Write-Host "   [WARN] Signed, but the certificate chain is not trusted on this build machine ($($signature.Status))."
}

Write-Host "   [OK] Authenticode signature applied: $Exe"
exit 0
