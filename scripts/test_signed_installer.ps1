param(
    [string]$Installer = 'dist/installer/LosslessCompanion-Setup-x64.exe'
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$installerPath = (Resolve-Path -LiteralPath $Installer).Path
$installDirectory = Join-Path $env:RUNNER_TEMP ('LSC-Signing-Test-' + [Guid]::NewGuid().ToString('N'))
$uninstaller = Join-Path $installDirectory 'unins000.exe'
$startShortcut = Join-Path ([Environment]::GetFolderPath('CommonPrograms')) 'LS Companion.lnk'
if (Test-Path -LiteralPath $startShortcut) {
    throw "Use a clean Windows test machine. A Start Menu shortcut already exists at $startShortcut."
}
$application = Join-Path $installDirectory 'LosslessCompanion.exe'
$tampered = Join-Path $env:RUNNER_TEMP ('LSC-Tampered-' + [Guid]::NewGuid().ToString('N') + '.exe')

function Assert-StartMenuShortcut {
    if (-not (Test-Path -LiteralPath $startShortcut -PathType Leaf)) {
        throw "Start Menu shortcut was selected but was not created at $startShortcut."
    }
    $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($startShortcut)
    if ($shortcut.TargetPath -ne $application -or $shortcut.WorkingDirectory -ne $installDirectory) {
        throw "Incorrect Start Menu shortcut target or working directory: $($shortcut.TargetPath), $($shortcut.WorkingDirectory)"
    }
}

try {
    & "$PSScriptRoot/sign_release.ps1" -Path $installerPath -VerifyOnly
    $setupArgs = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-', ('/DIR="' + $installDirectory + '"'))
    $setup = Start-Process -FilePath $installerPath -WindowStyle Hidden -Wait -PassThru -ArgumentList (
        $setupArgs + '/MERGETASKS="startmenuicon,!desktopicon"')
    if ($setup.ExitCode -ne 0) { throw "Signed installer failed with exit code $($setup.ExitCode)" }
    & "$PSScriptRoot/sign_release.ps1" -Path @($application, $uninstaller) -VerifyOnly

    Assert-StartMenuShortcut

    # Simulate an update after the selected shortcut has gone missing. The
    # second setup must use the saved task selection without a command override.
    Remove-Item -LiteralPath $startShortcut -Force
    $upgrade = Start-Process -FilePath $installerPath -WindowStyle Hidden -Wait -PassThru -ArgumentList $setupArgs
    if ($upgrade.ExitCode -ne 0) { throw "Reinstall failed with exit code $($upgrade.ExitCode)" }
    Assert-StartMenuShortcut

    # Reject a changed executable even when it still contains the expected signer.
    $bytes = [IO.File]::ReadAllBytes($application)
    $bytes[64] = $bytes[64] -bxor 1
    [IO.File]::WriteAllBytes($tampered, $bytes)
    $rejected = $false
    try { & "$PSScriptRoot/sign_release.ps1" -Path $tampered -VerifyOnly }
    catch {
        if ($_.Exception.Message -notmatch 'WinVerifyTrust 0x80096010') { throw }
        $rejected = $true
        Write-Host 'Tampered executable correctly rejected (TRUST_E_BAD_DIGEST).'
    }
    if (-not $rejected) { throw 'Signature verification accepted a tampered executable.' }
} finally {
    if (Test-Path -LiteralPath $tampered) { Remove-Item -LiteralPath $tampered -Force }
    if (Test-Path -LiteralPath $uninstaller) {
        $uninstall = Start-Process -FilePath $uninstaller -WindowStyle Hidden -Wait -PassThru -ArgumentList @(
            '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART')
        if ($uninstall.ExitCode -ne 0) { throw "Signed uninstaller failed with exit code $($uninstall.ExitCode)" }
    }
}
if (Test-Path -LiteralPath $application) { throw 'Signed uninstaller left the application installed.' }
if (Test-Path -LiteralPath $startShortcut) { throw 'Uninstall left the Start Menu shortcut behind.' }
Write-Host 'Signed setup, Start Menu shortcut, installed application, uninstaller, and tamper rejection verified.'
