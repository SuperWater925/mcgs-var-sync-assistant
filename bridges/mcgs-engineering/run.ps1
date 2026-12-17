$ErrorActionPreference = 'Stop'
$env:PYTHONDONTWRITEBYTECODE='1'
# PowerShell -File splits an equals-form drive path at the colon before the
# script sees it. Restore only this known option, for dispatch and forwarding.
$normalizedArgs=[Collections.Generic.List[string]]::new()
for($i=0;$i -lt $args.Count;$i++){
 $argument=[string]$args[$i]
 if($argument -match '^--bundle-root=[A-Za-z]$' -and $i+1 -lt $args.Count -and [string]$args[$i+1] -match '^[\\/]'){
  $i++
  $argument += ':'+[string]$args[$i]
 }
 $normalizedArgs.Add($argument)
}
$args=$normalizedArgs.ToArray()
function Resolve-McgsPython {
 if($env:MCGS_PYTHON){return $env:MCGS_PYTHON}
 $tools=@((Join-Path $PSScriptRoot '.venv\Scripts\python.exe'),$embedded)
 $tools+=@(Get-Command python.exe,python3.exe,py.exe -CommandType Application -All -ErrorAction SilentlyContinue |
           Select-Object -ExpandProperty Source)
 foreach($exe in $tools){
  if(-not [IO.File]::Exists($exe) -or $exe -match '\\Microsoft\\WindowsApps\\python3?\.exe$'){continue}
  $selector=@()
  if([IO.Path]::GetFileName($exe) -eq 'py.exe'){$selector=@('-3')}
  try{
   $reply=& $exe @selector -B -X utf8 -I -S -c 'import base64,sys;sys.exit(1) if sys.version_info < (3,11) else print(base64.b64encode(sys.executable.encode()).decode())' 2>$null
   if(-not $LASTEXITCODE -and $reply){
    $path=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($reply))
    if([IO.File]::Exists($path)){return $path}
   }
  }catch{continue}
 }
 throw 'Python 3.11+ is required. Set MCGS_PYTHON or select a complete local bundle.'
}
$bundleRoot=$null
$bundleCandidates=[Collections.Generic.List[string]]::new()
$explicitBundle=$null
for($i=0;$i -lt $args.Count;$i++){
 $argument=[string]$args[$i]
 if($argument -eq '--bundle-root'){
  if($i+1 -ge $args.Count){throw '--bundle-root requires a directory'}
  $i++
  $explicitBundle=[string]$args[$i]
 }elseif($argument.StartsWith('--bundle-root=')){$explicitBundle=$argument.Substring(14)}
}
if($null -ne $explicitBundle){
 if([string]::IsNullOrWhiteSpace($explicitBundle)){throw '--bundle-root requires a directory'}
 $bundleCandidates.Add($explicitBundle)
}
if($env:MCGS_BUNDLE_ROOT){$bundleCandidates.Add($env:MCGS_BUNDLE_ROOT)}
$bundleCandidates.Add($PSScriptRoot)
$bundleCandidates.Add((Split-Path $PSScriptRoot -Parent))
$localRoot=if($env:LOCALAPPDATA){$env:LOCALAPPDATA}else{Join-Path ([Environment]::GetFolderPath('UserProfile')) 'AppData/Local'}
$portableRoot=$null
$ownPointer=Join-Path $PSScriptRoot 'turnkey-location.json'
$pointers=if(Test-Path -LiteralPath $ownPointer){@($ownPointer)}else{@((Join-Path $localRoot 'mcgs-engineering/bundles/current.json'))}
foreach($pointer in $pointers){
 if(Test-Path -LiteralPath $pointer){
  $location=(Get-Content -LiteralPath $pointer -Raw -Encoding UTF8|ConvertFrom-Json).bundle_root
  if(-not $location){throw 'Missing bundle root in delivery pointer'}
  if(-not [IO.Path]::IsPathRooted($location)){
   $parent=Split-Path -Parent $pointer
   $location=[IO.Path]::GetFullPath((Join-Path $parent $location))
   if(-not $location.StartsWith($parent.TrimEnd('\')+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Bundle outside delivery'}
   if($pointer -eq $ownPointer){
    if($explicitBundle -and [IO.Path]::GetFullPath($explicitBundle) -ne $location){throw 'Explicit bundle differs from the portable pointer'}
    $bundleCandidates.Clear()
    $portableRoot=$location
   }
  }
  $bundleCandidates.Add([string]$location)
 }
}
$embedded=Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) 'runtime\python\python.exe'
foreach($candidate in $bundleCandidates){
 try{
  $descriptor=Join-Path $candidate 'bundle.json'
  if(-not(Test-Path -LiteralPath $descriptor -PathType Leaf)){continue}
  $bundle=Get-Content -LiteralPath $descriptor -Raw -Encoding UTF8|ConvertFrom-Json
  if($bundle.schema -ne 'mcgs-turnkey-bundle/v1'){continue}
  if($bundle.portable -eq $true){
   $candidatePython=if([IO.File]::Exists($embedded)){$embedded}else{$env:MCGS_PYTHON}
   $candidatePwsh=(Get-Process -Id $PID).Path
  }else{
   $base=[IO.Path]::GetFullPath($candidate).TrimEnd('\')+'\'
   $candidatePython=[IO.Path]::GetFullPath((Join-Path $base $bundle.python))
   $candidatePwsh=[IO.Path]::GetFullPath((Join-Path $base $bundle.powershell))
   if(-not $candidatePython.StartsWith($base,[StringComparison]::OrdinalIgnoreCase) -or
      -not $candidatePwsh.StartsWith($base,[StringComparison]::OrdinalIgnoreCase)){throw 'Tool outside bundle'}
  }
  if(-not(Test-Path -LiteralPath $candidatePython -PathType Leaf) -or -not(Test-Path -LiteralPath $candidatePwsh -PathType Leaf)){continue}
  $bundleRoot=$candidate;break
 }catch{}
}
if($portableRoot -and -not $bundleRoot){throw 'Incomplete local portable delivery'}
if($bundleRoot){
 $env:MCGS_PYTHON=$candidatePython
 $env:MCGS_PWSH=$candidatePwsh
 $env:MCGS_BUNDLE_ROOT=$bundleRoot
 if($PSVersionTable.PSVersion.Major -lt 7 -and $env:MCGS_PWSH -ine (Get-Process -Id $PID).Path){
  & $env:MCGS_PWSH -NoProfile -ExecutionPolicy Bypass -File $PSCommandPath @args
  exit $LASTEXITCODE
 }
}
if($args.Count -gt 0 -and $args[0] -eq 'turnkey'){
 $python=Resolve-McgsPython
 $setupArgs=@()
 if($args.Count -gt 1){$setupArgs=@($args[1..($args.Count-1)])}
 & $python -B -X utf8 (Join-Path $PSScriptRoot 'scripts/turnkey.py') @setupArgs
 exit $LASTEXITCODE
}
if($args.Count -gt 0 -and $args[0] -eq 'native-engine-select'){
 $python=Resolve-McgsPython
 $selectionArgs=@()
 if($args.Count -gt 1){$selectionArgs=@($args[1..($args.Count-1)])}
 & $python -B -X utf8 (Join-Path $PSScriptRoot 'assets/pro-native-bridge/bootstrap/select_engine.py') @selectionArgs
 exit $LASTEXITCODE
}
if($args.Count -gt 0 -and $args[0] -eq 'native-abi'){
 $python=Resolve-McgsPython
 $locatorArgs=@()
 $locatorScript='assets/pro-native-bridge/abi-adapter/abi_locator.py'
 if($args.Count -gt 1 -and $args[1] -eq 'report'){
  $locatorScript='assets/pro-native-bridge/abi-adapter/adaptive_report.py'
  if($args.Count -gt 2){$locatorArgs=@($args[2..($args.Count-1)])}
 }elseif($args.Count -gt 1){$locatorArgs=@($args[1..($args.Count-1)])}
 & $python -B -X utf8 (Join-Path $PSScriptRoot $locatorScript) @locatorArgs
 exit $LASTEXITCODE
}
if($args.Count -gt 0 -and $args[0] -eq 'new-window'){
 $windowArgs=@()
 if($args.Count -gt 1){$windowArgs=@($args[1..($args.Count-1)])}
 $pwsh=(Get-Process -Id $PID).Path
 & $pwsh -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'tools/新增窗口事务.ps1') @windowArgs
 exit $LASTEXITCODE
}
if($args.Count -gt 0 -and $args[0] -eq 'native-doctor'){
 $python=Resolve-McgsPython
 $doctorArgs=@()
 if($args.Count -gt 1){$doctorArgs=@($args[1..($args.Count-1)])}
 $env:MCGS_PWSH=(Get-Process -Id $PID).Path
 & $python -B -X utf8 (Join-Path $PSScriptRoot 'scripts/pro_native_doctor.py') @doctorArgs
 exit $LASTEXITCODE
}
if($args.Count -gt 0 -and $args[0] -eq 'native-engineering'){
 $python=Resolve-McgsPython
 $nativeArgs=@($args | Select-Object -Skip 1)
 $nativeScript='scripts/pro_native_engineering.py'
 if($nativeArgs.Count -gt 0 -and $nativeArgs[0] -eq '--family'){
  if($nativeArgs.Count -lt 2 -or $nativeArgs[1] -notin @('pro','stu')){throw '--family requires pro or stu'}
  if($nativeArgs[1] -eq 'stu'){$nativeScript='scripts/stu_native_client.py'}
  $nativeArgs=@($nativeArgs | Select-Object -Skip 2)
 }
 & $python -B -X utf8 (Join-Path $PSScriptRoot $nativeScript) @nativeArgs
 exit $LASTEXITCODE
}
if($args.Count -gt 0 -and $args[0] -eq 'native-page-plan'){
 $python=Resolve-McgsPython
 $planArgs=@()
 if($args.Count -gt 1){$planArgs=@($args[1..($args.Count-1)])}
 & $python -B -X utf8 (Join-Path $PSScriptRoot 'scripts/pro_page_plan.py') @planArgs
 exit $LASTEXITCODE
}
if($args.Count -gt 0 -and $args[0] -eq 'native-animation-plan'){
 $python=Resolve-McgsPython
 $animationArgs=@($args | Select-Object -Skip 1)
 & $python -B -X utf8 (Join-Path $PSScriptRoot 'scripts/pro_animation_plan.py') @animationArgs
 exit $LASTEXITCODE
}
if($args.Count -gt 0 -and $args[0] -eq 'native-check-result'){
 $python=Resolve-McgsPython
 $checkArgs=@($args | Select-Object -Skip 1)
 & $python -B -X utf8 (Join-Path $PSScriptRoot 'scripts/native_check_result.py') --powershell (Get-Process -Id $PID).Path @checkArgs
 exit $LASTEXITCODE
}
if($args.Count -gt 0 -and $args[0] -eq 'native-hwnd'){
 $python=Resolve-McgsPython
 $hwndArgs=@()
 if($args.Count -gt 1){$hwndArgs=@($args[1..($args.Count-1)])}
 & $python -B -X utf8 (Join-Path $PSScriptRoot 'scripts/pro_hwnd.py') @hwndArgs
 exit $LASTEXITCODE
}
if($args.Count -gt 0 -and $args[0] -eq 'plc-export-tags'){
 $python=Resolve-McgsPython
 $plcArgs=@($args | Select-Object -Skip 1)
 & $python -B -X utf8 (Join-Path $PSScriptRoot 'scripts/plc_export_tags.py') @plcArgs
 exit $LASTEXITCODE
}
if($args.Count -gt 0 -and $args[0] -eq 'sync-plc-offline'){
 $python=Resolve-McgsPython
 $syncOffArgs=@($args | Select-Object -Skip 1)
 $env:MCGS_PWSH=(Get-Process -Id $PID).Path
 & $python -B -X utf8 (Join-Path $PSScriptRoot 'scripts/sync_plc_to_hmi_offline.py') @syncOffArgs
 exit $LASTEXITCODE
}
if($args.Count -gt 0 -and $args[0] -eq 'sync-plc-online'){
 $python=Resolve-McgsPython
 $syncOnArgs=@($args | Select-Object -Skip 1)
 & $python -B -X utf8 (Join-Path $PSScriptRoot 'scripts/sync_plc_to_hmi_online.py') @syncOnArgs
 exit $LASTEXITCODE
}
if($args.Count -gt 0 -and $args[0] -in @('audit','controls','resources','strategy-source','recipe-cell','normalize-inputs','batch-edit','sync-tags-offline')){
 $python=Resolve-McgsPython
 & $python -B -X utf8 (Join-Path $PSScriptRoot 'scripts/native_tool.py') @args
 exit $LASTEXITCODE
}
if($args.Count -gt 0 -and $args[0] -in @('create','edit','demo','device-inspect')){
 $python=Resolve-McgsPython
 $env:MCGS_PWSH=(Get-Process -Id $PID).Path
 & $python -B -X utf8 (Join-Path $PSScriptRoot 'assets/pro-3.5-cli/scripts/mcgs_file.py') @args
 exit $LASTEXITCODE
}
# Rebind the shared database command's named parameters through the same
# PowerShell executable. Array splatting into a script treats "-Project"
# and "-Commit" as positional strings.
$pwsh=(Get-Process -Id $PID).Path
& $pwsh -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'scripts/stu_project.ps1') @args
exit $LASTEXITCODE
