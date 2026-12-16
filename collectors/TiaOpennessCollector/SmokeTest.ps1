#requires -Version 7.5
[CmdletBinding()]
param(
    [string]$Project,
    [string]$Cpu,
    [switch]$SkipBuild,
    [switch]$ExerciseCache
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$exe = Join-Path $PSScriptRoot 'bin\Release\net48\TiaOpennessCollector.exe'
if (-not $SkipBuild) {
    dotnet build (Join-Path $PSScriptRoot 'TiaOpennessCollector.csproj') -c Release --nologo -p:NuGetAudit=false
    if ($LASTEXITCODE) { throw "Build failed ($LASTEXITCODE)" }
}
if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw "Missing $exe" }
if (Get-ChildItem -LiteralPath (Split-Path $exe) -Filter 'Siemens*.dll') { throw 'Copied Siemens binaries' }

$run = Join-Path $PSScriptRoot ('.smoke\' + [guid]::NewGuid().ToString('N').Substring(0,8))
$raw = Join-Path $run 'raw'
New-Item -ItemType Directory -Path $run | Out-Null
$summary = [ordered]@{ run = $run; exe_sha256 = (Get-FileHash -LiteralPath $exe).Hash; tests = [ordered]@{} }
Write-Host "Evidence directory $run"

function Assert-Result([bool]$Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
}

function Invoke-CollectorCheck([string]$Name, [string[]]$Arguments, [string]$ExpectedError) {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    & $exe @Arguments > "$run\$Name.json" 2> "$run\$Name.stderr"
    $code = $LASTEXITCODE
    $wall = $clock.ElapsedMilliseconds
    $json = Get-Content -LiteralPath "$run\$Name.json" -Raw
    $result = $json | ConvertFrom-Json -AsHashtable -DateKind String
    $row = [ordered]@{ exit_code = $code; wall_ms = $wall }
    foreach ($key in 'error_code','access_mode','elapsed_ms','exported_count','reused_count','removed_count') {
        if ($result.Contains($key)) { $row[$key] = $result[$key] }
    }
    $summary.tests[$Name] = $row
    Write-Host "$Name $($row | ConvertTo-Json -Compress)"
    if ($ExpectedError) {
        Assert-Result ($code -ne 0 -and $result.ok -eq $false -and $result.error_code -eq $ExpectedError) "$Name returned $json"
        return
    }
    Assert-Result ($code -eq 0 -and $result.ok -eq $true -and $result.schema -ceq 'tia-openness-collector/v1' -and
        $result.command -ceq $Arguments[0]) "$Name returned $json"
    if ($result.command -eq 'export') {
        Assert-Result ($json.Trim() -ceq (Get-Content -LiteralPath "$raw\collector_receipt.json" -Raw)) 'Receipt mismatch'
        Assert-Result ($result.capture.saved_revision_stable -and -not $result.project.is_modified) 'Unstable project'
        foreach ($entry in $result.cache_index.GetEnumerator()) {
            Assert-Result ((Get-FileHash -LiteralPath (Join-Path $raw $entry.Key)).Hash -eq $entry.Value.sha256) $entry.Key
        }
    }
    return $result
}

$listing = Invoke-CollectorCheck 'list' @('list-sessions')
Assert-Result ($listing.sessions -is [array]) 'Invalid sessions array'
$summary.openness_version = $listing.openness_version
$summary.session_count = $listing.sessions.Count
Invoke-CollectorCheck 'bad_option' @('inspect','--invalid') 'INVALID_ARGUMENT'
Invoke-CollectorCheck 'missing_output' @('export','--project','x.ap21') 'INVALID_ARGUMENT'

if ($Project) {
    $source = Get-Item -LiteralPath $Project
    Assert-Result ($source.Extension -match '^\.ap(14|15|15_1|1[6-9]|2[01])$') 'Expected V14 SP1 through V21'
    Assert-Result (-not ($run + '\').StartsWith($source.DirectoryName + '\',[StringComparison]::OrdinalIgnoreCase)) 'Overlapping paths'
    $summary.original_before = (Get-FileHash -LiteralPath $source.FullName).Hash
    $copy = Join-Path $run $source.Directory.Name
    $sample = Join-Path $copy $source.Name
    # Never attach to the original. The collector will additionally make a private working copy.
    Copy-Item -LiteralPath $source.DirectoryName -Destination $copy -Recurse
    try {
        Invoke-CollectorCheck 'no_fallback' @('inspect','--project',$sample,'--attach') 'PROJECT_NOT_OPEN'
        Invoke-CollectorCheck 'unsafe_output' @('export','--project',$sample,'--out-dir',$copy) 'INVALID_ARGUMENT'
        $common = @('--project',$sample,'--attach','--allow-headless-open')
        $check = Invoke-CollectorCheck 'inspect' (@('inspect') + $common)
        Assert-Result ($check.access_mode -eq 'headless' -and -not (Test-Path -LiteralPath $raw)) 'Unexpected inspect output'
        $cpus = @($check.cpus | Where-Object { -not $Cpu -or $_.name -eq $Cpu })
        Assert-Result ($cpus.Count -eq 1) 'Select one CPU with -Cpu'
        $plc = $cpus[0]
        $summary.cpu = $plc.name
        $summary.inventory = [ordered]@{ db = $plc.db_inventory.Count; tag_tables = $plc.tag_table_inventory.Count; types = $plc.udt_inventory.Count }
        $blocks = @($plc.db_inventory) + @($plc.tag_table_inventory) + @($plc.udt_inventory)
        $total = $blocks.Count
        Assert-Result ($total -gt 0 -and @($blocks | Where-Object { -not $_.modified_utc }).Count -eq 0) 'Missing inventory or timestamps'
        $export = @('export') + $common + @('--cpu',$plc.name,'--out-dir',$raw)
        $first = Invoke-CollectorCheck 'full' ($export + @('--force-full'))
        Assert-Result ($first.exported_count -eq $total -and $first.reused_count -eq 0 -and $first.cache_index.Count -eq $total) 'Full export counts'
        $times = @{}
        foreach ($rel in $first.cache_index.Keys) { $times[$rel] = (Get-Item -LiteralPath (Join-Path $raw $rel)).LastWriteTimeUtc.Ticks }
        $second = Invoke-CollectorCheck 'incremental' ($export + @('--cache-index',"$raw\collector_receipt.json"))
        Assert-Result ($second.exported_count -eq 0 -and $second.reused_count -eq $total -and $second.removed_count -eq 0) 'Reuse counts'
        foreach ($rel in $times.Keys) {
            Assert-Result ($times[$rel] -eq (Get-Item -LiteralPath (Join-Path $raw $rel)).LastWriteTimeUtc.Ticks) "Rewrote $rel"
        }
        $sidecar = Get-Content -LiteralPath "$raw\tag_attributes.json" -Raw | ConvertFrom-Json -AsHashtable
        $summary.plc_tag_count = 0
        foreach ($table in $plc.tag_table_inventory) {
            Assert-Result ($sidecar.Contains($table.name)) "Missing sidecar for $($table.name)"
            foreach ($tag in $sidecar[$table.name].Values) {
                foreach ($flag in 'ExternalAccessible','ExternalVisible','ExternalWritable') {
                    Assert-Result ($tag[$flag] -is [bool]) "Missing flag $flag"
                }
                $summary.plc_tag_count++
            }
        }
        Assert-Result (Test-Path -LiteralPath "$raw\technology\typed_inventory.json") 'Missing technology inventory'
        if ($ExerciseCache) {
            # Deliberate faults in our own scratch cache only. Never edit PLC data.
            $index = $second.cache_index
            $keys = @($index.Keys)
            Assert-Result ($total -ge 3) 'Cache fault test requires three or more blocks'
            $index[$keys[0]].modified_utc = '2000-01-01T00:00:00Z'
            Set-Content -LiteralPath (Join-Path $raw $keys[1]) -Value 'damaged' -NoNewline
            $index.Remove($keys[2])
            $obsolete = 'db/__smoke_obsolete__.xml'
            Assert-Result (-not (Test-Path -LiteralPath "$raw\$obsolete")) 'Fixture name collision'
            Set-Content -LiteralPath "$raw\$obsolete" -Value '<obsolete />'
            $index[$obsolete] = @{collection='db';name='__smoke_obsolete__';modified_utc=$null;sha256=''}
            $index | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath "$run\cache.json"
            $third = Invoke-CollectorCheck 'repair' ($export + @('--cache-index',"$run\cache.json"))
            Assert-Result ($third.exported_count -eq 3 -and $third.reused_count -eq ($total - 3) -and
                $third.removed_count -eq 1 -and -not (Test-Path -LiteralPath "$raw\$obsolete")) 'Cache repair counts'
        }
    } finally {
        $summary.original_after = (Get-FileHash -LiteralPath $source.FullName).Hash
        $resolved = (Resolve-Path -LiteralPath $copy).Path
        if ((Split-Path -Parent $resolved) -eq $run -and $resolved -ne $source.DirectoryName) {
            Remove-Item -LiteralPath $resolved -Recurse -Force
        }
    }
    Assert-Result ($summary.original_before -eq $summary.original_after) 'Source project fingerprint changed'
}
$summary | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath "$run\summary.json"
Write-Host 'Smoke checks passed.'
