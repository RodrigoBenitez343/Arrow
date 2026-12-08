<#
.SYNOPSIS
  Create the self-signed code-signing certificate Arrow uses to sign its
  desktop build (arrow.exe + the MSI).

.DESCRIPTION
  Generates a self-signed CodeSigningCert in the current user's cert store,
  exports it to build_pipeline/arrow-code-signing.pfx, and writes the password
  to build_pipeline/code-signing.properties (both gitignored).

  Self-signed, so SmartScreen still shows "Unknown publisher" - this provides
  integrity/tamper-evidence, not publisher trust.  Re-run only to rotate the
  key (which changes the signature and resets any trust).

.EXAMPLE
  pwsh build_pipeline/create_signing_cert.ps1
#>
param(
  [string]$Name = "Arrow",
  [int]$Years = 20
)

$ErrorActionPreference = "Stop"
$PfxPath = Join-Path $PSScriptRoot "arrow-code-signing.pfx"
$PropsPath = Join-Path $PSScriptRoot "code-signing.properties"

# Random password; stored beside the pfx (both gitignored).
$password = -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 24 | ForEach-Object { [char]$_ })

$cert = New-SelfSignedCertificate `
  -Type CodeSigningCert `
  -Subject "CN=$Name" `
  -CertStoreLocation Cert:\CurrentUser\My `
  -KeyExportPolicy Exportable `
  -KeySpec Signature `
  -KeyAlgorithm RSA `
  -KeyLength 4096 `
  -HashAlgorithm SHA256 `
  -NotAfter (Get-Date).AddYears($Years)

$secure = ConvertTo-SecureString -String $password -Force -AsPlainText
Export-PfxCertificate -Cert $cert -FilePath $PfxPath -Password $secure | Out-Null

@"
storeFile=arrow-code-signing.pfx
storePassword=$password
keyThumbprint=$($cert.Thumbprint)
subject=CN=$Name
"@ | Set-Content -Path $PropsPath -Encoding ASCII

Write-Host "Created self-signed code-signing cert:" -ForegroundColor Green
Write-Host "  subject:    CN=$Name"
Write-Host "  thumbprint: $($cert.Thumbprint)"
Write-Host "  pfx:        $PfxPath"
Write-Host "  password:   $PropsPath (gitignored)"
