# Build SDK runtime manifests from an offline, x64 Windows Desktop installation.
# Only the two manifests are generated under obj. The SDK copies the original
# assemblies, native dependencies and language resources into the publish tree.
param(
    [Parameter(Mandatory)][string] $DotnetRoot,
    [Parameter(Mandatory)][string] $OutputDirectory
)
$ErrorActionPreference = 'Stop'
$core = 'Microsoft.NETCore.App'
$desktop = 'Microsoft.WindowsDesktop.App'
$shared = Join-Path $DotnetRoot 'shared'
function Get-RuntimeVersions([string]$Root, [string]$Required) {
    Get-ChildItem -LiteralPath $Root -Directory -ErrorAction SilentlyContinue |
        Where-Object {
            $_.Name -match '^\d+\.\d+\.\d+$' -and [version]$_.Name -ge [version]'8.0' -and
            (Test-Path -LiteralPath (Join-Path $_.FullName $Required) -PathType Leaf)
        } | ForEach-Object { [version]$_.Name } | Sort-Object -Descending
}

# Prefer the target line, then the next available shared line. Patch levels can differ.
$desktops = @(Get-RuntimeVersions "$shared\$desktop" "$desktop.deps.json")
$cores = @(Get-RuntimeVersions "$shared\$core" "$core.deps.json")
$hosts = @(Get-RuntimeVersions "$DotnetRoot\host\fxr" 'hostfxr.dll')
$versions = @{}
foreach ($line in ($desktops | ForEach-Object { [version]$_.ToString(2) } | Sort-Object -Unique)) {
    $matchingCore = $cores | Where-Object { $_.ToString(2) -eq $line.ToString() } | Select-Object -First 1
    if (!$matchingCore) { continue }
    $versions[$core] = $matchingCore
    $versions[$desktop] = $desktops | Where-Object { $_.ToString(2) -eq $line.ToString() } | Select-Object -First 1
    $fxr = $hosts | Where-Object { $_.ToString(2) -eq $line.ToString() } | Select-Object -First 1
    if (!$fxr) { $fxr = $hosts | Where-Object { $_ -ge $line } | Select-Object -First 1 }
    if ($fxr) { break }
}
if (!$fxr) { throw 'Install x64 .NET Desktop Runtime 8 or newer with a compatible .NET runtime and host.' }

# Desktop supplies the full versions of several Core facade assemblies.
$seen = @{}
foreach ($framework in $desktop, $core) {
    $version = $versions[$framework].ToString()
    $dir = "$shared\$framework\$version"
    $deps = Get-Content -LiteralPath "$dir\$framework.deps.json" -Raw | ConvertFrom-Json
    $target = $deps.runtimeTarget.name
    $assets = $deps.targets.$target."$framework.Runtime.win-x64/$version"
    if (!$assets.runtime -or !$assets.native) { throw "Missing win-x64 assets for $framework $version" }
    if ($framework -eq $core) { $assets.native | Add-Member -NotePropertyName 'hostfxr.dll' -NotePropertyValue @{} -Force }
    $xml = [xml]"<FileList TargetFrameworkIdentifier='.NETCoreApp' TargetFrameworkVersion='$line' FrameworkName='$framework' />"
    foreach ($group in 'runtime','native','resources') {
        if (!$assets.$group) { continue }
        foreach ($name in $assets.$group.PSObject.Properties.Name) {
            if ($seen[$name]) { continue }
            $seen[$name] = $true
            $file = if ($name -eq 'hostfxr.dll') { "$DotnetRoot\host\fxr\$fxr\$name" } else { "$dir\$name" }
            $entry = $xml.CreateElement('File')
            $entry.SetAttribute('Type', @{ runtime='Managed'; native='Native'; resources='Resources' }[$group])
            $entry.SetAttribute('Path', (Get-Item -LiteralPath $file).FullName)
            $metadata = $assets.$group.$name
            if ($metadata.locale) { $entry.SetAttribute('Culture', $metadata.locale) }
            if ($metadata.assemblyVersion) { $entry.SetAttribute('AssemblyVersion', $metadata.assemblyVersion) }
            if ($metadata.fileVersion) { $entry.SetAttribute('FileVersion', $metadata.fileVersion) }
            [void]$xml.DocumentElement.AppendChild($entry)
        }
    }
    $data = [IO.Directory]::CreateDirectory("$OutputDirectory\$framework\data")
    $xml.Save((Join-Path $data.FullName 'RuntimeList.xml'))
}
"$($versions[$desktop])|$($versions[$core])"
