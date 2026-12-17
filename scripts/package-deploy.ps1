[CmdletBinding()]
param([string]$OutputDirectory = 'release-bundles')

$ErrorActionPreference = 'Stop'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$Secrets = @('.env', 'encryption.key', 'service-account-key.json')
$ExcludedFiles = @('.env', 'encryption.key', 'service-account-key.json',
    'scripts/apply_thingspeak_creds_2026_10_26.py')
$ExcludedDirectories = @('.git', '.venv', 'instance', '.tools',
    'release-bundles', 'backups', '__pycache__')

foreach ($Secret in $Secrets) {
    $Path = Join-Path $Root $Secret
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf) -or
        (Get-Item -LiteralPath $Path).Length -eq 0) {
        throw "Required deployment file is missing or empty: $Secret"
    }
}

$EnvText = [System.IO.File]::ReadAllText((Join-Path $Root '.env'))
$EnvValues = @{}
foreach ($Line in ($EnvText -split '\r?\n')) {
    if ($Line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$') {
        $EnvValues[$Matches[1]] = $Matches[2].Trim().Trim('"').Trim("'")
    }
}
foreach ($Required in @('SECRET_KEY', 'FIREBASE_PROJECT_ID')) {
    if (-not $EnvValues[$Required] -or
        $EnvValues[$Required] -match '^(your-|changeme|replace-me)') {
        throw ".env must contain a real $Required value before packaging."
    }
}
if ($EnvValues['USE_FIREBASE'] -ne 'true') {
    throw '.env must set USE_FIREBASE=true for the production deployment bundle.'
}
$Key = (Get-Content -LiteralPath (Join-Path $Root 'encryption.key') -Raw).Trim()
if ($Key.Length -ne 44) { throw 'encryption.key must be a 44-character Fernet key.' }
$ServiceAccount = Get-Content -LiteralPath (Join-Path $Root 'service-account-key.json') -Raw | ConvertFrom-Json
foreach ($Field in @('type', 'project_id', 'private_key', 'client_email')) {
    if (-not $ServiceAccount.$Field) { throw "service-account-key.json is missing $Field." }
}
if ($ServiceAccount.type -ne 'service_account') {
    throw 'service-account-key.json must contain a service account credential.'
}
$ServiceAccountProjectId = [string]$ServiceAccount.project_id
if ($ServiceAccountProjectId -ne $EnvValues['FIREBASE_PROJECT_ID']) {
    Write-Warning 'FIREBASE_PROJECT_ID differs from the service-account project. The bundle will use the service-account project ID; the source .env will not be changed.'
}

$OutputPath = Join-Path $Root $OutputDirectory
New-Item -ItemType Directory -Force -Path $OutputPath | Out-Null
$Timestamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$ArchivePath = Join-Path $OutputPath "ctop-middleware-$Timestamp.zip"
$Stage = Join-Path ([System.IO.Path]::GetTempPath()) ("ctop-release-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $Stage | Out-Null

try {
    $SafeRoot = $Root.Replace('\', '/')
    $GitFiles = @(& git -c "safe.directory=$SafeRoot" -C $Root ls-files -co --exclude-standard)
    if ($LASTEXITCODE -ne 0 -or $GitFiles.Count -eq 0) {
        throw 'Could not enumerate repository files for the deployment archive.'
    }
    foreach ($RelativePath in $GitFiles) {
        $RelativePath = $RelativePath.Trim()
        if (-not $RelativePath -or $ExcludedFiles -contains $RelativePath) { continue }
        $Segments = $RelativePath -split '[/\\]'
        if ($Segments | Where-Object { $ExcludedDirectories -contains $_ }) { continue }
        $SourcePath = Join-Path $Root $RelativePath
        if (-not (Test-Path -LiteralPath $SourcePath -PathType Leaf)) { continue }
        $DestinationPath = Join-Path $Stage $RelativePath
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $DestinationPath) | Out-Null
        Copy-Item -LiteralPath $SourcePath -Destination $DestinationPath
    }
    foreach ($Secret in $Secrets) {
        $DestinationPath = Join-Path $Stage $Secret
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $DestinationPath) | Out-Null
        Copy-Item -LiteralPath (Join-Path $Root $Secret) -Destination $DestinationPath
    }

    $PackagedEnvPath = Join-Path $Stage '.env'
    $PackagedLines = @(Get-Content -LiteralPath $PackagedEnvPath |
        Where-Object { $_ -notmatch '^\s*(FLASK_ENV|FIREBASE_CREDENTIALS_PATH|FIREBASE_PROJECT_ID)=' })
    $PackagedLines += 'FLASK_ENV=production'
    $PackagedLines += 'FIREBASE_CREDENTIALS_PATH=/app/service-account-key.json'
    $PackagedLines += "FIREBASE_PROJECT_ID=$ServiceAccountProjectId"
    [System.IO.File]::WriteAllLines($PackagedEnvPath, $PackagedLines, [System.Text.UTF8Encoding]::new($false))

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::CreateFromDirectory(
        $Stage,
        $ArchivePath,
        [System.IO.Compression.CompressionLevel]::Optimal,
        $false
    )
    $Zip = [System.IO.Compression.ZipFile]::OpenRead($ArchivePath)
    try {
        $Names = @($Zip.Entries | ForEach-Object { $_.FullName.Replace('\', '/') })
        foreach ($RequiredEntry in $Secrets) {
            if ($Names -notcontains $RequiredEntry) { throw "Archive verification failed: missing $RequiredEntry." }
        }
        if ($Names -contains '.git/config' -or
            ($Names | Where-Object { $_ -like 'instance/*' -or $_ -like '.venv/*' })) {
            throw 'Archive verification failed: development or Git metadata was included.'
        }
    } finally {
        $Zip.Dispose()
    }
    $Sha256 = [System.Security.Cryptography.SHA256]::Create()
    try {
        $ArchiveStream = [System.IO.File]::OpenRead($ArchivePath)
        try {
            $Hash = [BitConverter]::ToString($Sha256.ComputeHash($ArchiveStream)).Replace('-', '').ToLowerInvariant()
        } finally {
            $ArchiveStream.Dispose()
        }
    } finally {
        $Sha256.Dispose()
    }
    $ChecksumText = "$Hash  $(Split-Path -Leaf $ArchivePath)" + [Environment]::NewLine
    [System.IO.File]::WriteAllText("$ArchivePath.sha256", $ChecksumText,
        [System.Text.UTF8Encoding]::new($false))
    Write-Host "Deployment archive created: $ArchivePath"
    Write-Host "SHA-256 file created:       $ArchivePath.sha256"
    Write-Host 'This archive contains live credentials. Keep it out of Git and transfer it only to the intended server.'
} finally {
    if (Test-Path -LiteralPath $Stage) { Remove-Item -LiteralPath $Stage -Recurse -Force }
}
