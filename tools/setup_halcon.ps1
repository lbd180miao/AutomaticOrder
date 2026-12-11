$ErrorActionPreference = 'Stop'
try {
    $runtimeRoot = Join-Path $PSScriptRoot 'HALCON-19.11-Progress'
    $native = Join-Path $runtimeRoot 'bin\x64-win64\halcon.dll'
    $managed = Join-Path $runtimeRoot 'bin\dotnet35\halcondotnet.dll'
    foreach ($file in @($native, $managed)) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "Missing runtime: $file" }
        $version = [Diagnostics.FileVersionInfo]::GetVersionInfo($file)
        if ($version.FileMajorPart -ne 19 -or $version.FileMinorPart -ne 11) {
            throw "Expected HALCON 19.11: $file"
        }
    }
    $oldRoot = [Environment]::GetEnvironmentVariable('HALCONROOT', 'User')
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    $binaryPath = Join-Path $runtimeRoot 'bin\x64-win64'
    $oldBinary = if ($oldRoot) { Join-Path $oldRoot 'bin\x64-win64' } else { '' }
    $entries = @($userPath -split ';' | Where-Object {
        $_ -and $_.TrimEnd('\') -ine $binaryPath -and $_.TrimEnd('\') -ine $oldBinary
    })
    [Environment]::SetEnvironmentVariable('HALCONROOT', $runtimeRoot, 'User')
    [Environment]::SetEnvironmentVariable('HALCONARCH', 'x64-win64', 'User')
    [Environment]::SetEnvironmentVariable('Path', ((@($binaryPath) + $entries) -join ';'), 'User')
    Write-Host 'HALCON paths saved for this Windows user. After reboot, launch the EXE directly.'
    Write-Host 'Run this CMD again after moving the folder or changing Windows users. A valid license is still required.'
} catch {
    Write-Error $_
    exit 1
}
