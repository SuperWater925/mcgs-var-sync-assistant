$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
. (Join-Path $PSScriptRoot '../../../scripts/ace-runtime.ps1')
$worker=Get-McgsAceWorker
if($worker.ready -and $worker.path -ine (Get-Process -Id $PID).Path){
 $requestText=[Console]::In.ReadToEnd()
 $requestText | & $worker.path -NoProfile -NonInteractive -File $PSCommandPath
 exit $LASTEXITCODE
}
$script:DbProvider=@('Microsoft.ACE.OLEDB.16.0','Microsoft.ACE.OLEDB.12.0') | Where-Object {$_ -in (Get-McgsAceProviders)} | Select-Object -First 1
if(-not $script:DbProvider){throw 'No available process can load ACE 16.0 or 12.0; offline database access is not ready.'}
[Console]::OutputEncoding=New-Object Text.UTF8Encoding($false)
$request=[Console]::In.ReadToEnd() | ConvertFrom-Json
function Identifier($name) {
    $name=[string]$name
    if([string]::IsNullOrEmpty($name) -or $name.Contains([char]0)) { throw 'Invalid identifier' }
    return '['+$name.Replace(']',']]')+']'
}
function Connection-String($path,$readOnly) {
    return New-McgsAceConnectionString $path $(if($readOnly){'Read'}else{''}) $script:DbProvider -Create:(-not $readOnly)
}
function Open-Database($path,$readOnly) {
    $mode=if($readOnly){'Read'}else{'Share Exclusive'}
    $c=Open-McgsAceConnection $path $mode
    $script:DbProvider=$c.Provider
    return ,$c
}
function Dump-Database($connection) {
    $result=[ordered]@{}
    $tables=$connection.GetSchema('Tables')
    $allIndexes=$connection.GetSchema('Indexes')
    foreach($entry in ($tables.Rows | Where-Object TABLE_TYPE -eq 'TABLE' | Sort-Object TABLE_NAME)) {
        $name=[string]$entry.TABLE_NAME
        $cmd=$connection.CreateCommand();$cmd.CommandText='SELECT * FROM '+(Identifier $name)
        $reader=$cmd.ExecuteReader([Data.CommandBehavior]::KeyInfo);$schema=$reader.GetSchemaTable();$fields=@()
        foreach($column in $schema.Rows) {
            $field=@{name=[string]$column.ColumnName;type=[int]$column.ProviderType;size=[int]$column.ColumnSize;auto_increment=[bool]$column.IsAutoIncrement}
            foreach($part in @('NumericPrecision','NumericScale')){
                if($schema.Columns.Contains($part) -and $column[$part] -isnot [DBNull]){$field[$part]=[int]$column[$part]}
            }
            $fields+=,$field
        }
        $rows=@()
        while($reader.Read()) {
            $row=[ordered]@{}
            for($i=0;$i -lt $reader.FieldCount;$i++) {
                $v=$reader.GetValue($i)
                if($v -is [DBNull]) {$v=$null}
                elseif($v -is [byte[]]) {$v=@{binary=[Convert]::ToBase64String($v)}}
                $row[$reader.GetName($i)]=$v
            }
            $rows+=,$row
        }
        $reader.Close();$cmd.Dispose();$indexes=@()
        foreach($group in @($allIndexes.Rows | Where-Object TABLE_NAME -eq $name | Group-Object INDEX_NAME | Sort-Object Name)) {
            $parts=@($group.Group | Sort-Object ORDINAL_POSITION)
            $indexes+=@{name=[string]$group.Name;primary=[bool]$parts[0].PRIMARY_KEY;unique=[bool]$parts[0].UNIQUE;columns=@($parts | ForEach-Object {[string]$_.COLUMN_NAME})}
        }
        $result[$name]=@{fields=$fields;rows=$rows;indexes=$indexes}
    }
    return $result
}
function Add-Value($cmd,$field,$value) {
    $type=[int]$field.type;$size=1
    if($null -eq $value -or $value -is [DBNull]) {$v=[DBNull]::Value}
    else {
        switch($type) {
            {$_ -in @(128,204,205)} {
                if($value -is [byte[]]){[byte[]]$v=$value}else{[byte[]]$v=[Convert]::FromBase64String($value.binary)}
                $size=[Math]::Max(1,$v.Length);break
            }
            {$_ -in @(8,129,130,200,201,202,203)} {
                $v=[string]$value;$size=[Math]::Max(1,$v.Length)
                if($type -in @(129,130,200,202) -and [long]$field.size -gt 0 -and $v.Length -gt [long]$field.size){throw ('Text exceeds actual database column capacity: '+$field.name)}
                break
            }
            11 {$v=if($value -is [string]){[bool]::Parse($value)}else{[bool]$value};break}
            2 {$v=[int16]$value;break}
            3 {$v=[int]$value;break}
            4 {$v=[single]$value;break}
            5 {$v=[double]$value;break}
            {$_ -in @(6,14,131,139)} {$v=[decimal]$value;break}
            16 {$v=[sbyte]$value;break}
            17 {$v=[byte]$value;break}
            18 {$v=[uint16]$value;break}
            19 {$v=[uint32]$value;break}
            20 {$v=[long]$value;break}
            21 {$v=[uint64]$value;break}
            {$_ -in @(7,64,133,135)} {$v=if($value -is [datetime]){$value}else{[datetime]::Parse([string]$value,[Globalization.CultureInfo]::InvariantCulture,[Globalization.DateTimeStyles]::RoundtripKind)};break}
            134 {$v=if($value -is [timespan]){$value}else{[timespan]::Parse([string]$value,[Globalization.CultureInfo]::InvariantCulture)};break}
            72 {$v=[guid]$value;break}
            default {throw ('Unsupported actual ACE value type '+$type+' for field '+$field.name)}
        }
    }
    $parameter=$cmd.Parameters.Add('p'+$cmd.Parameters.Count,[Data.OleDb.OleDbType][int]$field.type,$size)
    foreach($part in @('NumericPrecision','NumericScale')) {
        if($field -is [Collections.IDictionary]){$hasPart=$field.Contains($part)}else{$hasPart=$null -ne $field.PSObject.Properties[$part]}
        if($type -in @(6,14,131,139) -and $hasPart -and [int]$field.$part -ge 0 -and [int]$field.$part -le 255) {
            if($part -eq 'NumericPrecision'){$parameter.Precision=[byte]$field.$part}else{$parameter.Scale=[byte]$field.$part}
        }
    }
    $parameter.Value=$v
}

function Get-BinarySha256([byte[]]$value) {
    $hash=[Security.Cryptography.SHA256]::Create()
    try {return ([BitConverter]::ToString($hash.ComputeHash($value))).Replace('-','').ToLowerInvariant()}
    finally {$hash.Dispose()}
}
function Insert-Row($c,$table,$fields,$row,$transaction) {
    $cmd=$c.CreateCommand();$cmd.Transaction=$transaction;$names=@();$marks=@()
    foreach($field in $fields) {$names+=Identifier $field.name;$marks+='?';Add-Value $cmd $field $row.($field.name)}
    $cmd.CommandText='INSERT INTO '+(Identifier $table)+' ('+($names -join ',')+') VALUES ('+($marks -join ',')+')'
    if($cmd.ExecuteNonQuery() -ne 1) {throw 'Insert must affect exactly one row'}
    $cmd.Dispose()
}
if($request.action -eq 'doctor') {
    $cat=New-Object -ComObject ADOX.Catalog
    $c=New-Object Data.OleDb.OleDbConnection
    @{ado_available=$true;process_bits=([IntPtr]::Size*8);powershell=$PSVersionTable.PSVersion.ToString();provider=$script:DbProvider} | ConvertTo-Json -Compress
    exit 0
}
if($request.action -eq 'create') {
    if(Test-Path -LiteralPath $request.path) {throw 'Output already exists'}
    $created=New-McgsAceDatabase $request.path
    $script:DbProvider=$created.Provider
    $c=Open-Database $request.path $false
    try {
        foreach($table in $request.seed.PSObject.Properties) {
            $columns=@()
            foreach($field in $table.Value.fields) {
                switch([int]$field.type) {
                    3 {$type='LONG'}
                    4 {$type='SINGLE'}
                    2 {$type='SHORT'}
                    5 {$type='DOUBLE'}
                    6 {$type='CURRENCY'}
                    7 {$type='DATETIME'}
                    14 {$type='DECIMAL'}
                    17 {$type='BYTE'}
                    72 {$type='GUID'}
                    131 {$type='DECIMAL'}
                    11 {$type='YESNO'}
                    202 {$type='TEXT('+[Math]::Min(255,[int]$field.size)+')'}
                    203 {$type='MEMO'}
                    205 {$type='LONGBINARY'}
                    default {throw 'Unsupported schema type'}
                }
                if([int]$field.type -in @(14,131) -and $null -ne $field.PSObject.Properties['NumericPrecision']) {
                    $precision=[int]$field.NumericPrecision;$scale=if($null -ne $field.PSObject.Properties['NumericScale']){[int]$field.NumericScale}else{0}
                    if($precision -lt 1 -or $precision -gt 28 -or $scale -lt 0 -or $scale -gt $precision){throw 'Invalid actual ACE decimal precision/scale'}
                    $type='DECIMAL('+$precision+','+$scale+')'
                }
                if($field.auto_increment) {
                    if([int]$field.type -ne 3){throw 'Auto increment requires native integer identity'}
                    $type='COUNTER'
                }
                $columns+=(Identifier $field.name)+' '+$type
            }
            $cmd=$c.CreateCommand();$cmd.CommandText='CREATE TABLE '+(Identifier $table.Name)+' ('+($columns -join ',')+')'
            $cmd.ExecuteNonQuery() | Out-Null;$cmd.Dispose()
            foreach($index in @($table.Value.indexes)) {
                if($null -eq $index){continue}
                if(-not @($index.columns).Count){throw 'Index columns required'}
                foreach($column in $index.columns){if($column -notin @($table.Value.fields.name)){throw 'Unknown index column'}}
                $kind=if($index.unique -or $index.primary){'UNIQUE '}else{''}
                $sql='CREATE '+$kind+'INDEX '+(Identifier $index.name)+' ON '+(Identifier $table.Name)+' ('+((@($index.columns | ForEach-Object {Identifier $_})) -join ',')+')'
                if($index.primary){$sql+=' WITH PRIMARY'}
                $cmd=$c.CreateCommand();$cmd.CommandText=$sql;$cmd.ExecuteNonQuery() | Out-Null;$cmd.Dispose()
            }
        }
        $transaction=$c.BeginTransaction()
        try {
            foreach($table in $request.seed.PSObject.Properties) {
                foreach($row in $table.Value.rows) {Insert-Row $c $table.Name $table.Value.fields $row $transaction}
            }
            $transaction.Commit()
        } catch {$transaction.Rollback();throw}
    } finally {$c.Close()}
    @{status='created'} | ConvertTo-Json -Compress
    exit 0
}
if($request.action -notin @('read','write')) {throw 'Unsupported database action'}
if($request.action -eq 'write') {
    if([string]$request.expected_sha256 -notmatch '^[0-9a-fA-F]{64}$' -or
       (Get-FileHash -LiteralPath $request.path -Algorithm SHA256).Hash -ine [string]$request.expected_sha256) {
        throw 'Offline updates require the exact copied project SHA256'
    }
}
$c=Open-Database $request.path ($request.action -eq 'read')
try {
    if($request.action -eq 'read') {Dump-Database $c | ConvertTo-Json -Depth 40 -Compress}
    else {
        $before=Dump-Database $c;$transaction=$c.BeginTransaction();$insertedPageIds=@{}
        try {
            foreach($change in $request.changes) {
                $table=[string]$change.table
                if(!$before.Contains($table)) {throw 'Unknown table'}
                $fields=@($before[$table].fields)
                if($change.action -cin @('replace-stu-serial-baud','add-pro-default-serial','replace-pro-serial-baud',
                                         'add-pro-default-xd','replace-pro-xd-channels')) {
                    $proSerial=$change.action -cne 'replace-stu-serial-baud'
                    $valueKeys=@($change.values.PSObject.Properties.Name)
                    if($table -cne 'WndDevice' -or @($request.changes).Count -ne 1 -or $change.id -ne 1 -or
                       $valueKeys.Count -ne 1 -or $valueKeys[0] -cne 'lbObjects' -or
                       [string]$change.before_blob_sha256 -cnotmatch '^[0-9a-f]{64}$' -or
                       [string]$change.after_blob_sha256 -cnotmatch '^[0-9a-f]{64}$') {
                        throw 'Only a single guarded serial device BLOB update is supported'
                    }
                    $rows=@($before.WndDevice.rows)
                    $id=@($fields | Where-Object name -CEQ 'iWndDevID')
                    $blob=@($fields | Where-Object name -CEQ 'lbObjects')
                    if($rows.Count -ne 1 -or $rows[0]['iWndDevID'] -ne 1 -or
                       $rows[0]['strWndDevName'] -cne $change.window_name -or $rows[0]['iDeleteFlag'] -notin @($null,0) -or
                       ($proSerial -and $rows[0]['iCompileFlag'] -ne 1) -or
                       $id.Count -ne 1 -or $id[0].type -ne 3 -or $blob.Count -ne 1 -or $blob[0].type -ne 205 -or
                       !$before.Contains('DDEConnection') -or !$before.Contains('DDEConnectionPoint') -or
                       @($before.DDEConnection.rows).Count -or @($before.DDEConnectionPoint.rows).Count) {
                        throw 'Serial device database preimage or schema differs'
                    }
                    $previous=[Convert]::FromBase64String($rows[0]['lbObjects'].binary)
                    $replacement=[Convert]::FromBase64String($change.values.lbObjects.binary)
                    if((Get-BinarySha256 $previous) -cne $change.before_blob_sha256 -or
                       (Get-BinarySha256 $replacement) -cne $change.after_blob_sha256 -or
                       $change.before_blob_sha256 -ceq $change.after_blob_sha256) {
                        throw 'Serial device before or after BLOB hash differs'
                    }
                    . (Join-Path $PSScriptRoot '../../../scripts/project-family.ps1')
                    $versions=@($before.System.rows | Where-Object {$_['strName'] -ceq 'MCGSVER'})
                    if($versions.Count -ne 1) {throw 'Serial device update requires a single native version record'}
                    $projectVersion=Get-McgsVersionText ([Convert]::FromBase64String($versions[0]['lbContext'].binary))
                    if(($proSerial -and $projectVersion -cne 'McgsPro 3.5.2.12210') -or
                       (!$proSerial -and (Get-McgsProjectFamily $projectVersion) -cne 'Stu')) {
                        throw 'Serial device database update does not match the verified native product profile'
                    }
                    $python=if($env:MCGS_PYTHON){$env:MCGS_PYTHON}else{(Get-Command python -ErrorAction Stop).Source}
                    $approval=@{action=$change.action;before=$rows[0]['lbObjects'];after=$change.values.lbObjects}
                    if($change.action -ceq 'replace-pro-xd-channels') {
                        $objdata=@($before.System.rows | Where-Object {$_['strName'] -ceq 'ObjData'})
                        if($objdata.Count -ne 1 -or [string]$change.csv_sha256 -cnotmatch '^[0-9a-f]{64}$' -or
                           (Get-BinarySha256 ([Convert]::FromBase64String($change.csv.binary))) -cne $change.csv_sha256) {
                            throw 'Pro XD channel CSV or current ObjData differs'
                        }
                        $approval.csv=$change.csv
                        $approval.objdata=$objdata[0]['lbContext']
                    }
                    $verified=($approval | ConvertTo-Json -Compress -Depth 5) |
                        & $python -B -X utf8 (Join-Path $PSScriptRoot 'offline_devices.py') 2>$null
                    if($LASTEXITCODE -ne 0 -or $verified -cne "verified-$($change.action)") {
                        throw 'Serial database BLOB transition differs from the verified replacement'
                    }
                    $cmd=$c.CreateCommand();$cmd.Transaction=$transaction
                    try {
                        $cmd.CommandText='UPDATE [WndDevice] SET [lbObjects]=? WHERE [iWndDevID]=?'
                        Add-Value $cmd $blob[0] $replacement
                        Add-Value $cmd $id[0] 1
                        if($cmd.ExecuteNonQuery() -ne 1) {throw 'Serial device update did not affect exactly one row'}
                        $cmd.Parameters.Clear()
                        $cmd.CommandText='SELECT [lbObjects] FROM [WndDevice] WHERE [iWndDevID]=?'
                        Add-Value $cmd $id[0] 1
                        $observed=$cmd.ExecuteScalar()
                        if($observed -isnot [byte[]] -or (Get-BinarySha256 $observed) -cne $change.after_blob_sha256) {
                            throw 'Serial device transaction BLOB readback differs'
                        }
                    } finally {$cmd.Dispose()}
                    continue
                }
                if($table -ieq 'WndDevice') {throw 'WndDevice writes require a guarded serial device action'}
                if($change.action -ceq 'renumber-picture-row') {
                    $name=[string]$change.name
                    $newName=[string]$change.values.strName
                    $pattern='^MCGS_PICTURE_DATA_(0|[1-9][0-9]*)$'
                    $from=[regex]::Match($name,$pattern)
                    $to=[regex]::Match($newName,$pattern)
                    $valueKeys=@($change.values.PSObject.Properties.Name)
                    if($table -cne 'System' -or !$from.Success -or !$to.Success -or
                       $valueKeys.Count -ne 1 -or $valueKeys[0] -cne 'strName' -or
                       [int]$to.Groups[1].Value -ge [int]$from.Groups[1].Value) {
                        throw 'Only renumbering a native picture row to a lower vacant slot is supported'
                    }
                    $matched=@($before.System.rows | Where-Object {$_['iID'] -eq $change.id -and $_['strName'] -ceq $name})
                    if($matched.Count -ne 1){throw 'Picture row preimage changed'}
                    $ident=@($fields | Where-Object name -CEQ 'iID')
                    $title=@($fields | Where-Object name -CEQ 'strName')
                    if($ident.Count -ne 1 -or $ident[0].type -ne 3 -or $title.Count -ne 1){throw 'Picture row identity schema differs'}
                    $cmd=$c.CreateCommand();$cmd.Transaction=$transaction
                    try {
                        $cmd.CommandText='SELECT COUNT(*) FROM [System] WHERE [strName]=?'
                        Add-Value $cmd $title[0] $newName
                        if($cmd.ExecuteScalar() -ne 0){throw 'Destination picture slot is occupied'}
                        $cmd.Parameters.Clear()
                        $cmd.CommandText='UPDATE [System] SET [strName]=? WHERE [iID]=? AND [strName]=?'
                        Add-Value $cmd $title[0] $newName
                        Add-Value $cmd $ident[0] $change.id
                        Add-Value $cmd $title[0] $name
                        if($cmd.ExecuteNonQuery() -ne 1){throw 'Picture renumbering must affect exactly the expected row'}
                    }finally{$cmd.Dispose()}
                    continue
                }
                if($change.action -ceq 'rename-library-row') {
                    $name=[string]$change.name
                    $newName=[string]$change.values.strName
                    $recipeName='^MCGS_RECIPE_(?!DATA$).+$'
                    $values=@($change.values.PSObject.Properties.Name)
                    if($table -cne 'System' -or $name -cnotmatch $recipeName -or $newName -cnotmatch $recipeName -or
                       $values.Count -ne 2 -or 'strName' -cnotin $values -or 'lbContext' -cnotin $values) {
                        throw 'Only a named recipe row can be renamed along with its native archive'
                    }
                    $matched=@($before.System.rows | Where-Object {$_['iID'] -eq $change.id -and $_['strName'] -ceq $name})
                    if($matched.Count -ne 1){throw 'Recipe row preimage changed'}
                    $columns=@{}
                    foreach($field in $fields){$columns[$field.name]=$field}
                    if($columns.iID.type -ne 3 -or $columns.lbContext.type -ne 205 -or !$columns.strName) {
                        throw 'Recipe row schema differs'
                    }
                    $cmd=$c.CreateCommand();$cmd.Transaction=$transaction
                    try {
                        $cmd.CommandText='UPDATE [System] SET [strName]=?, [lbContext]=? WHERE [iID]=? AND [strName]=?'
                        Add-Value $cmd $columns.strName $newName
                        Add-Value $cmd $columns.lbContext $change.values.lbContext
                        Add-Value $cmd $columns.iID $change.id
                        Add-Value $cmd $columns.strName $name
                        if($cmd.ExecuteNonQuery() -ne 1){throw 'Recipe rename must affect exactly the expected row'}
                    }finally{$cmd.Dispose()}
                    continue
                }
                if($change.action -cin @('delete-user-trigger','delete-loop-trigger','delete-event-trigger')) {
                    $loop=$change.action -ceq 'delete-loop-trigger'
                    $event=$change.action -ceq 'delete-event-trigger'
                    $triggerType=if($loop){2}elseif($event){4}else{3}
                    $minimumStrategyId=if($event){3}else{2}
                    if($table -cne 'Trigger' -or $change.lType -ne $triggerType -or
                       (($loop -or $event) -and ($change.id -le 0 -or $change.lStgyID -lt $minimumStrategyId))){
                        throw 'Only the specified native user, custom loop, or event trigger can be removed'
                    }
                    $matched=@($before.Trigger.rows | Where-Object {
                        $_['iID'] -eq $change.id -and $_['lType'] -eq $triggerType -and $_['lStgyID'] -eq $change.lStgyID -and $_['strNote'] -ceq $change.name
                    })
                    if($matched.Count -ne 1){throw 'Strategy trigger preimage changed'}
                    $columns=@{}
                    foreach($field in $fields){$columns[$field.name]=$field}
                    foreach($fieldName in @('iID','lStgyID','lType')){
                        if($columns[$fieldName].type -ne 3){throw 'User strategy trigger identity schema differs'}
                    }
                    $cmd=$c.CreateCommand();$cmd.Transaction=$transaction
                    try {
                        $cmd.CommandText='DELETE FROM [Trigger] WHERE [iID]=? AND [lStgyID]=? AND [lType]=?'
                        Add-Value $cmd $columns.iID $change.id
                        Add-Value $cmd $columns.lStgyID $change.lStgyID
                        Add-Value $cmd $columns.lType $triggerType
                        if($cmd.ExecuteNonQuery() -ne 1){throw 'Removal must affect exactly the expected strategy trigger'}
                    }finally{$cmd.Dispose()}
                    continue
                }
                if($change.action -in @('delete-page','delete-library-row')) {
                    $name=[string]$change.name
                    $page=$change.action -ceq 'delete-page' -and $table -ceq 'WndUser'
                    $resource=$change.action -ceq 'delete-library-row' -and $table -ceq 'System' -and
                         $name -cmatch '^MCGS_(PICTURE_DATA_[0-9]+|RECIPE_(?!DATA$).+)$'
                    if(!$page -and !$resource){throw 'This row is outside the structural deletion contract'}
                    $ident=@($fields | Where-Object name -CEQ 'iID')
                    $title=@($fields | Where-Object name -CEQ 'strName')
                    if($ident.Count -ne 1 -or $ident[0].type -ne 3 -or $title.Count -ne 1){throw 'Native row identity fields are absent'}
                    $cmd=$c.CreateCommand();$cmd.Transaction=$transaction
                    try {
                        $cmd.CommandText='DELETE FROM '+(Identifier $table)+' WHERE [iID]=? AND [strName]=?'
                        Add-Value $cmd $ident[0] $change.id
                        Add-Value $cmd $title[0] $name
                        if($cmd.ExecuteNonQuery() -ne 1){throw 'Deletion must affect exactly the expected row'}
                    }finally{$cmd.Dispose()}
                    continue
                }
                if($change.action -cin @('insert-library-row','insert-user-trigger','insert-loop-trigger','insert-event-trigger')){
                    $values=$change.values
                    $actual=@($values.PSObject.Properties.Name)
                    if($change.action -ceq 'insert-library-row'){
                        $name=[string]$values.strName
                        if($table -cne 'System' -or $name -cnotmatch '^MCGS_(PICTURE_LIST|PICTURE_MANAGER_INFO|PICTURE_DATA_[0-9]+|RECIPE_(?!DATA$).+)$'){
                            throw 'Only the native picture/recipe library rows may be inserted'
                        }
                    }else{
                        $loop=$change.action -ceq 'insert-loop-trigger'
                        $event=$change.action -ceq 'insert-event-trigger'
                        $triggerType=if($loop){2}elseif($event){4}else{3}
                        $minimumStrategyId=if($event){3}else{2}
                        if($table -cne 'Trigger' -or [int]$values.lType -ne $triggerType -or
                           (($loop -or $event) -and ([int]$values.iID -le 0 -or [int]$values.lStgyID -lt $minimumStrategyId -or
                           $null -ne $values.iTemp1 -or $null -ne $values.iTemp2)) -or
                           ($event -and $values.strNote -cne '当确定的条件满足时运行')){
                            throw 'Only the specified native user, custom loop, or event trigger may be inserted'
                        }
                    }
                    if($actual.Count -ne $fields.Count -or @($actual | Where-Object { $_ -cnotin @($fields.name) }).Count){
                        throw 'New native row must match its current table schema exactly'
                    }
                    $insert=[ordered]@{}
                    foreach($field in $fields){$insert[$field.name]=$values.($field.name)}
                    Insert-Row $c $table $fields $insert $transaction
                    continue
                }
                if($change.action -eq 'insert-page') {
                    if($table -cne 'WndUser') {throw 'Only a native WndUser page can be inserted'}
                    $noteField=if('strNote' -cin @($fields.name)) {'strNote'} elseif('strComment' -cin @($fields.name)) {'strComment'} else {throw 'Current native page schema has no annotation field'}
                    $standard=@('iID','strName',$noteField,'lbObjects','iDeleteFlag','iCompileFlag')
                    $actual=@($change.values.PSObject.Properties.Name)
                    if($actual.Count -ne $standard.Count -or @($actual | Where-Object {$_ -cnotin $standard}).Count) {throw 'Page insert requires exactly the six native page values'}
                    foreach($name in $standard) {if(@($fields | Where-Object name -CEQ $name).Count -ne 1) {throw 'Native page schema is missing a standard field'}}
                    $templates=@($before.WndUser.rows | Where-Object {$_['iID'] -eq $change.template_key})
                    if($templates.Count -ne 1) {throw 'Page template identity is absent or ambiguous'}
                    $pageId=[int]$change.values.iID
                    if($pageId -le 0 -or @($before.WndUser.rows | Where-Object {$_['iID'] -eq $pageId}).Count -or $insertedPageIds.ContainsKey($pageId)) {throw 'New page ID is invalid or already exists'}
                    if([string]::IsNullOrWhiteSpace([string]$change.values.strName) -or
                       [string]$change.values.strName -match "`0" -or
                       [int]$change.values.iDeleteFlag -ne 0 -or [int]$change.values.iCompileFlag -ne 0) {throw 'New page name or native initial flags differ'}
                    $row=[ordered]@{}
                    foreach($field in $fields) {$row[$field.name]=$templates[0][$field.name]}
                    foreach($name in $standard) {$row[$name]=$change.values.$name}
                    # Additional source-schema columns are copied exactly; no arbitrary insert columns or SQL are accepted.
                    Insert-Row $c 'WndUser' $fields $row $transaction
                    $insertedPageIds[$pageId]=$true
                    continue
                }
                if($change.action -ne 'update') {throw 'Only exact updates are supported'}
                $cmd=$c.CreateCommand();$cmd.Transaction=$transaction;$set=@()
                foreach($prop in $change.values.PSObject.Properties) {
                    $field=@($fields | Where-Object name -eq $prop.Name)
                    if($field.Count -ne 1) {throw 'Unknown value field'}
                    $set+=(Identifier $prop.Name)+'=?';Add-Value $cmd $field[0] $prop.Value
                }
                if($set.Count -eq 0) {throw 'Empty change'}
                $key=@($fields | Where-Object name -eq $change.key)
                if($key.Count -ne 1 -or $key[0].type -ne 3) {throw 'Integer identity required'}
                Add-Value $cmd $key[0] $change.id
                $cmd.CommandText='UPDATE '+(Identifier $table)+' SET '+($set -join ',')+' WHERE '+(Identifier $change.key)+'=?'
                if($cmd.ExecuteNonQuery() -ne 1) {throw 'Update must affect exactly one row'}
                $cmd.Dispose()
            }
            $transaction.Commit()
        } catch {$transaction.Rollback();throw}
        @{status='written'} | ConvertTo-Json -Compress
    }
} finally {$c.Close()}
