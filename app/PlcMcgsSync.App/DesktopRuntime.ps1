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
$version = Get-ChildItem -LiteralPath "$shared\$desktop" -Directory |
    Where-Object {
        $_.Name -match '^8\.0\.\d+$' -and
        (Test-Path -LiteralPath "$shared\$desktop\$($_.Name)\$desktop.deps.json") -and
        (Test-Path -LiteralPath "$shared\$core\$($_.Name)\$core.deps.json") -and
        (Test-Path -LiteralPath "$DotnetRoot\host\fxr\$($_.Name)\hostfxr.dll")
    } | Sort-Object { [version]$_.Name } -Descending | Select-Object -First 1 -ExpandProperty Name
if (!$version) { throw 'Install matching x64 .NET 8 Desktop runtime packs or the .NET 8 Desktop Runtime on the build machine.' }

# Desktop supplies the full versions of several Core facade assemblies.
$seen = @{}
foreach ($framework in $desktop, $core) {
    $dir = "$shared\$framework\$version"
    $deps = Get-Content -LiteralPath "$dir\$framework.deps.json" -Raw | ConvertFrom-Json -AsHashtable
    $assets = $deps.targets[$deps.runtimeTarget.name]["$framework.Runtime.win-x64/$version"]
    if (!$assets.runtime -or !$assets.native) { throw "Missing win-x64 assets for $framework $version" }
    if ($framework -eq $core) { $assets.native['hostfxr.dll'] = @{} }
    $xml = [xml]"<FileList TargetFrameworkIdentifier='.NETCoreApp' TargetFrameworkVersion='8.0' FrameworkName='$framework' />"
    foreach ($group in 'runtime','native','resources') {
        if (!$assets[$group]) { continue }
        foreach ($name in $assets[$group].Keys) {
            if ($seen[$name]) { continue }
            $seen[$name] = $true
            $file = if ($name -eq 'hostfxr.dll') { "$DotnetRoot\host\fxr\$version\$name" } else { "$dir\$name" }
            $entry = $xml.CreateElement('File')
            $entry.SetAttribute('Type', @{ runtime='Managed'; native='Native'; resources='Resources' }[$group])
            $entry.SetAttribute('Path', (Get-Item -LiteralPath $file).FullName)
            $metadata = $assets[$group][$name]
            if ($metadata.locale) { $entry.SetAttribute('Culture', $metadata.locale) }
            if ($metadata.assemblyVersion) { $entry.SetAttribute('AssemblyVersion', $metadata.assemblyVersion) }
            if ($metadata.fileVersion) { $entry.SetAttribute('FileVersion', $metadata.fileVersion) }
            [void]$xml.DocumentElement.AppendChild($entry)
        }
    }
    $data = [IO.Directory]::CreateDirectory("$OutputDirectory\$framework\data")
    $xml.Save((Join-Path $data.FullName 'RuntimeList.xml'))
}
$version
