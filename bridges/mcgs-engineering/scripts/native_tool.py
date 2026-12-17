"""Portable Stu/Pro audit and bounded native patch preparation.

S7Plus preparation can run a separate vendor helper on copied inputs. Audit
uses only the byte codec; no operation opens an MCS/MCP database or edits an export.
"""
from __future__ import annotations
import argparse
import base64
import copy
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import re
import struct
import sys
import tempfile
import time
import zlib

sys.dont_write_bytecode = True
NATIVE = Path(__file__).resolve().parent / 'native'
sys.path.insert(0, str(NATIVE))
import mcgs_native_zip as nz
import mcgs_recipe_strategy as st
from mcs_window_archive import WindowArchive
from mcgs_family import identify_family
from 窗口事件归档 import 窗口事件
import 对象归档 as objects

def unwrapped(raw):
    return nz.unpack_if_wrapped(raw)

def wrapped_like(original, plain):
    return nz.pack_like(original, plain)

def pro_format():
    path = Path(__file__).resolve().parents[1] / 'assets/pro-3.5-cli/scripts/native_format.py'
    spec = importlib.util.spec_from_file_location('mcgs_pro_native_format', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def sha(raw):
    return hashlib.sha256(raw).hexdigest()

def load(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))

def save(path, data):
    with path.open('x', encoding='utf-8', newline='\n') as stream:
        stream.write(json.dumps(data, ensure_ascii=False, indent=2) + '\n')

class Export:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.index = load(self.directory / 'index.json')
        self.fp = load(self.directory / 'fingerprints.json')
        if self.index['sha256'] != self.fp['sha256']:
            raise ValueError('Export and fingerprints have different baselines')
        self.rows = {(r['table'], str(r['row_key'])): r for r in self.index['rows']}
        if self.index.get('project_family') not in ('Stu', 'Pro'):
            self.index['project_family'] = 'unrecognized'
            if ('System', 'MCGSVER') in self.rows:
                version = unwrapped(self.blob('System', 'MCGSVER', 'lbContext')).decode('utf-16le').rstrip('\0')
                self.index['project_version'] = version
                # Read the product brand, never a software release number.
                # Existing exports may differ in case, spacing or display prefix.
                self.index['project_family'] = identify_family(version)

    def blob(self, table, key, field):
        info = self.rows[table, str(key)][field]
        path = (self.directory / info['file']).resolve()
        if not path.is_relative_to(self.directory):
            raise ValueError('Export BLOB path escapes its directory')
        raw = path.read_bytes()
        if len(raw) != info['bytes'] or sha(raw) != info['sha256']:
            raise ValueError('Export BLOB fingerprint mismatch')
        return raw

    def strategy_pair(self):
        raw = self.blob('Stgy', '0', 'lbObjects')
        registry_raw = self.blob('System', 'StgyAndTrigger', 'lbContext')
        # Stu may wrap these archives; the measured Pro corpus stores them raw.
        plain, registry_plain = unwrapped(raw), unwrapped(registry_raw)
        nodes, registry = st.parse_strategy_array(plain), st.StrategyAndTrigger.parse(registry_plain)
        if st.serialize_strategy_array(nodes) != plain or registry.serialize() != registry_plain:
            raise ValueError('Strategy containers do not round-trip exactly')
        if st.serialize_strategy_array(registry.strategies) != plain:
            raise ValueError('The two native strategy arrays disagree')
        return nodes, registry, plain, registry_plain

def audit_pro(export):
    result = {'input_sha256': export.index['sha256'], 'project_family': 'Pro',
              'project_version': export.index.get('project_version'), 'software_version_gate': False,
              'windows': [], 'unsupported': [], 'source_written': False,
              'native_compile_verified': False, 'native_runtime_verified': False, 'physically_tested': False}
    module = pro_format()
    raw = unwrapped(export.blob('System', 'ObjData', 'lbContext'))
    try:
        values = module.variables(raw)
        if module.pack_variables(values) != raw:
            raise ValueError('Pro ObjData byte roundtrip differs')
        result['object_count'] = len(values)
        result['objects_roundtrip_equal'] = True
    except (ValueError, UnicodeError) as exc:
        result['unsupported'].append({'feature': 'ObjData', 'reason': str(exc)})
    try:
        nodes, registry, _, _ = export.strategy_pair()
        result.update(strategy_count=len(nodes), trigger_count=len(registry.triggers), two_strategy_containers_equal=True)
    except (ValueError, UnicodeError) as exc:
        result['unsupported'].append({'feature': 'strategy_pair', 'reason': str(exc)})
    if ('System', 'MCGS_RECIPE_DATA') in export.rows:
        try:
            names = st.parse_recipe_index(unwrapped(export.blob('System', 'MCGS_RECIPE_DATA', 'lbContext')))
            for name in names:
                raw = unwrapped(export.blob('System', 'MCGS_RECIPE_' + name, 'lbContext'))
                group = st.RecipeGroup.parse(raw)
                if group.name != name or group.serialize() != raw:
                    raise ValueError('Recipe registration/definition mismatch')
            result['recipe_group_count'] = len(names)
        except (ValueError, UnicodeError) as exc:
            result['unsupported'].append({'feature': 'recipes', 'reason': str(exc)})
    for (table, key), row in export.rows.items():
        if table != 'WndUser':
            continue
        try:
            raw = unwrapped(export.blob(table, key, 'lbObjects'))
            window = WindowArchive.parse(raw)
            settings = window.settings()
            if window.to_bytes() != raw or settings.to_bytes() != window.trailer:
                raise ValueError('Pro window/settings byte roundtrip differs')
            event = 窗口事件.解析(settings.event_tail)
            if event.序列化() != settings.event_tail:
                raise ValueError('Pro window events byte roundtrip differs')
            result['windows'].append({'id': key, 'controls': len(window.controls), 'roundtrip_equal': True})
        except (ValueError, UnicodeError) as exc:
            result['unsupported'].append({'table': table, 'key': key, 'reason': str(exc)})
    result['supported_archives_roundtrip'] = not result['unsupported']
    return result

def _audit_basic(export):
    if export.index.get('project_family') == 'Pro':
        return audit_pro(export)
    if export.index.get('project_family') != 'Stu':
        raise ValueError('Unrecognized project family; inspect the actual MCGSVER and archive structure instead of defaulting to Stu')
    result = {'input_sha256': export.index['sha256'], 'windows': [], 'unsupported': [],
              'source_written': False, 'native_compile_verified': False,
              'native_runtime_verified': False, 'physically_tested': False}
    nodes, registry, _, _ = export.strategy_pair()
    result['strategy_count'], result['trigger_count'] = len(nodes), len(registry.triggers)
    result['two_strategy_containers_equal'] = True
    obj_raw = unwrapped(export.blob('System', 'ObjData', 'lbContext'))
    version, obj = objects.parse(obj_raw)
    if objects.serialize(version, obj) != obj_raw:
        raise ValueError('ObjData round-trip failed')
    objects.validate_objects(obj)
    result['object_count'] = len(obj)
    recipe_names = st.parse_recipe_index(unwrapped(export.blob('System', 'MCGS_RECIPE_DATA', 'lbContext')))
    recipe_count = 0
    for name in recipe_names:
        raw = unwrapped(export.blob('System', 'MCGS_RECIPE_' + name, 'lbContext'))
        definition = st.RecipeGroup.parse(raw)
        if definition.name != name or definition.serialize() != raw:
            raise ValueError('Recipe registration/definition mismatch')
        recipe_count += 1
    result['recipe_group_count'] = recipe_count
    for (table, key), row in export.rows.items():
        if table != 'WndUser':
            continue
        raw = unwrapped(export.blob(table, key, 'lbObjects'))
        try:
            window = WindowArchive.parse(raw)
            if window.to_bytes() != raw:
                raise ValueError('Window envelope round-trip failed')
            settings = window.settings()
            if settings.to_bytes() != window.trailer:
                raise ValueError('Window settings round-trip failed')
            event = 窗口事件.解析(settings.event_tail)
            if event.序列化() != settings.event_tail:
                raise ValueError('Window event round-trip failed')
            result['windows'].append({'id': key, 'controls': len(window.controls), 'roundtrip_equal': True})
        except (ValueError, UnicodeError) as error:
            result['unsupported'].append({'table': table, 'key': key, 'reason': str(error)})
    result['supported_archives_roundtrip'] = not result['unsupported']
    return result

def audit(export):
    from collections import Counter
    from 原生界面样式 import CommonEnvelope,GroupArchive,MultiState
    from mcs_input_text import InputRecord,InputMetadata,LabelRecord
    from mcs_button_control import ButtonArchive
    from mcs_plugin_controls import PluginControl,RecipeCore,XYCore
    from 原生趋势样式 import HistoryCurveStyle
    from 当前存盘浏览样式 import parse_current_save_data
    from 旧下拉框与历史表样式 import parse_combo
    from 报警表原生样式 import AlarmStyle
    from mcs_file_browser import FileBrowserCore
    result=_audit_basic(export)
    result.update(project_family=export.index.get('project_family'),project_version=export.index.get('project_version'),software_version_gate=False)
    from animation_edits import inspect_items
    counts=Counter();types=Counter();defects=[];opaque_plugins=Counter()
    result['animation_lists']=[]
    result['state_layouts']=[]
    def equal(a,b):
        if a!=b:raise ValueError('Archive byte roundtrip differs')
    def visit(c,window,path):
        types[hex(c.type_id)]+=1
        try:
            cm=CommonEnvelope.parse(c);equal(cm.to_record().payload,c.payload);counts['common']+=1
            if cm.animations:
                result['animation_lists'].append({'window':window,'path':path,'sha256':sha(c.payload),'items':inspect_items(cm)})
            projected=cm.project_without_animations()
            if c.type_id in (0x5008,0x5025,0x5027):
                parser={0x5008:LabelRecord,0x5025:InputRecord,0x5027:ButtonArchive}[c.type_id]
                q=parser.parse(projected);equal(q.to_bytes(),projected.payload)
                equal(cm.restore_projected(projected).payload,c.payload)
                counts[{0x5008:'label',0x5025:'input',0x5027:'button'}[c.type_id]]+=1
                if c.type_id==0x5025:
                    try:InputMetadata.parse(q.common.metadata)
                    except ValueError:defects.append({'window':window,'path':path,'name':cm.name.value,'reason':'stale nested metadata lengths; primary and mirror appearance match; explicit normalize-inputs available'})
            elif c.type_id in (0x5028,0x502a):
                from control_patch import inspect_state_layout
                state = MultiState.parse(c)
                equal(state.to_record().payload, c.payload)
                result['state_layouts'].append({'window': window, 'path': path, 'sha256': sha(c.payload),
                                               'name': cm.name.value, **inspect_state_layout(state)})
                counts['multi_state'] += 1
            elif c.type_id==0x503a:
                g=GroupArchive.parse(c);equal(g.to_record().payload,c.payload);counts['group']+=1
                for i,child in enumerate(g.children):visit(child,window,path+[i])
            elif c.type_id==0x503d:
                p=PluginControl.parse(projected);equal(p.to_record().payload,projected.payload);counts['plugin_envelope']+=1
                lower=p.path.lower()
                if 'recipe' in lower:equal(RecipeCore.parse(p.core).to_bytes(),p.core);counts['recipe_control']+=1
                elif 'xy' in lower:equal(XYCore.parse(p.core).to_bytes(),p.core);counts['xy_control']+=1
                elif 'alarmtableview' in lower:equal(AlarmStyle(p.core).to_bytes(),p.core);counts['alarm_table']+=1
                elif 'filebrowser' in lower:equal(FileBrowserCore.parse(p.core).to_bytes(),p.core);counts['file_browser']+=1
                else:opaque_plugins[p.path]+=1
            elif c.type_id==0x502e:
                equal(HistoryCurveStyle(cm.content).to_bytes(),cm.content);counts['history_curve']+=1
            elif c.type_id==0x5033:
                equal(parse_current_save_data(cm.content).to_bytes(),cm.content);counts['save_data']+=1
            elif c.type_id==0x503c:
                equal(parse_combo(cm.content).to_bytes(),cm.content);counts['combo']+=1
        except (ValueError,UnicodeError) as exc:result['unsupported'].append({'window':window,'control_path':path,'type':hex(c.type_id),'reason':str(exc)})
    for (table,key),row in export.rows.items():
        if table=='WndUser':
            try:
                w=WindowArchive.parse(unwrapped(export.blob(table,key,'lbObjects')))
                for i,c in enumerate(w.controls):visit(c,key,[i])
            except (ValueError,UnicodeError) as exc:result['unsupported'].append({'window':key,'reason':str(exc)})
    registered=[]
    if ('System','MCGS_RECIPE_DATA') in export.rows:
        registered=st.parse_recipe_index(unwrapped(export.blob('System','MCGS_RECIPE_DATA','lbContext')))
    definitions=[]
    for (table,key),row in export.rows.items():
        if table=='System' and key.startswith('MCGS_RECIPE_') and key!='MCGS_RECIPE_DATA':
            try:
                raw=unwrapped(export.blob(table,key,'lbContext'));q=st.RecipeGroup.parse(raw);equal(q.serialize(),raw)
                if key!='MCGS_RECIPE_'+q.name:raise ValueError('Recipe definition name differs from row key')
                definitions.append(q.name)
            except (ValueError,UnicodeError) as exc:result['unsupported'].append({'recipe_row':key,'reason':str(exc)})
    freetag_devices=[];s7plus_devices=[];opaque_devices=[]
    import mcs_device_freetag as ft_codec
    for (table,key),row in export.rows.items():
        if table!='WndDevice':continue
        info=row.get('lbObjects')
        if not isinstance(info,dict) or 'file' not in info:continue
        raw_dev=export.blob(table,key,'lbObjects')
        # A Pro window can hold multiple devices. A peer driver string must
        # not divert a Pro Siemens target into the Stu FreeTag decoder.
        siemens = is_s7plus_device(raw_dev)
        freetag = False
        if export.index.get('project_family', 'Stu') == 'Stu':
            try:
                window = ft_codec.StuWindow.parse(raw_dev)
            except (ValueError, UnicodeError, zlib.error, struct.error):
                window = None
            for leaf in window.leaves if window else ():
                if leaf.kind != b'CDeviceDllTag' or not ft_codec.is_freetag(leaf):
                    continue
                freetag = True
                try:
                    doc = ft_codec.WndDeviceArchive.parse(raw_dev, full_path=leaf.path)
                    equal(doc.encode(), raw_dev)
                    freetag_devices.append({'row_key':key,'device_name':doc.dev_name.value,
                                            'device_path':list(leaf.path),'driver':doc.driver_name.value,
                                            'channel_count':len(doc.channels),'type_count':len(doc.type_tree.types),
                                            'roundtrip_equal':True})
                except (ValueError, UnicodeError, zlib.error, struct.error) as exc:
                    result['unsupported'].append({'table':'WndDevice','key':key,'reason':str(exc)})
        if siemens:
            try:
                from mcs_device_s7plus import audit_s7plus_archive
                family = s7plus_project_family(export)
                objdata = export.blob('System', 'ObjData', 'lbContext') if ('System', 'ObjData') in export.rows else None
                if family == 'Pro' and objdata is None:
                    raise ValueError('Pro S7Plus audit requires ObjData for binding verification')
                if family == 'Pro':
                    from pro_device_archive import ProWndDeviceArchive
                    archive = ProWndDeviceArchive.parse(raw_dev)
                    selectors = [archive.selector(leaf) for leaf in archive.targets()]
                    if not selectors:
                        raise ValueError('Missing Pro S7Plus device')
                    reports = (archive.select(selector=key0).s7plus_audit(objdata) for key0 in selectors)
                else:
                    from mcs_device_s7plus import checked_archive
                    archive = checked_archive(raw_dev)
                    reports = (audit_s7plus_archive(raw_dev, objdata, selector=pos)
                               for _, _, _, pos, _ in archive.spans)
                for report in reports:
                    s7plus_devices.append({
                        **report, 'row_key':key, 'project_family':family,
                        'native_class':report['native_class'] if family == 'Pro' else 'CDeviceDllTag',
                        'wnddevice_sha256':sha(raw_dev), 'objdata_sha256':sha(objdata) if objdata is not None else None,
                        'driver':report['driver_name'], 'type_count':sum(report['type_counts'].values()),
                    })
            except (ValueError, UnicodeError, zlib.error, struct.error) as exc:
                result['unsupported'].append({'table':'WndDevice','key':key,'driver':'siemens-s7plus','reason':str(exc)})
        elif not freetag:
            opaque_devices.append({'row_key':key,'bytes':len(raw_dev)})
    result.update(control_types=dict(types),control_archives_checked=dict(counts),known_input_metadata_length_defects=defects,
                  opaque_plugins_preserved=dict(opaque_plugins),freetag_devices_checked=freetag_devices,
                  s7plus_devices_checked=s7plus_devices,
                  opaque_devices_preserved=opaque_devices,recipe_definition_count=len(definitions),
                  orphan_recipe_definitions_preserved=[n for n in definitions if n not in registered],
                  supported_archives_roundtrip=not result['unsupported'])
    return result


def s7plus_project_family(export):
    """Cross-check exported metadata against the fingerprinted MCGSVER bytes."""
    # Legacy in-memory Stu callers can supply just the two detached BLOBs.
    # A real Export always sets project_family, including 'unrecognized'.
    family = export.index.get('project_family', 'Stu')
    version = export.index.get('project_version')
    if family not in ('Pro', 'Stu'):
        raise ValueError(f'Unknown Siemens HMI project family {family!r}')
    if ('System', 'MCGSVER') in export.rows:
        raw = unwrapped(export.blob('System', 'MCGSVER', 'lbContext'))
        actual = raw.decode('utf-16le').rstrip('\0')
        if identify_family(actual) != family or (version is not None and version != actual):
            raise ValueError('Siemens export family or version disagrees with System/MCGSVER')
    elif family == 'Pro' or (version is not None and identify_family(version) != family):
        raise ValueError('Siemens export has missing or inconsistent System/MCGSVER')
    return family


def is_s7plus_device(raw):
    from mcs_device_s7plus import is_s7plus_archive
    try:
        return is_s7plus_archive(raw)
    except (ValueError, zlib.error):
        return False


def selected_program(block, action_path=None):
    if action_path is None:
        return st.single_program_action(block)
    if len(action_path)!=3 or any(type(i)is not int or i<0 for i in action_path):
        raise ValueError('Action path must be row,cell,action: three nonnegative indexes')
    row,cell,action=action_path
    try:node=block.fields['rows'][row].fields['cells'][cell].fields['actions'][action]
    except (IndexError,KeyError,TypeError):raise ValueError('Action path does not exist')
    if node is None or node.class_name!='CStgyFuncProg':
        raise ValueError('Selected action is not a native script action')
    return node

def strategy_source(export, name, source_path, output, action_path=None):
    nodes, registry, plain, registry_plain = export.strategy_pair()
    matches = [i for i, node in enumerate(nodes) if node.fields['name'] == name]
    if len(matches) != 1:
        raise ValueError('Strategy name must match exactly one existing native strategy')
    index = matches[0]
    before = selected_program(nodes[index],action_path)
    # Preserve the user's file newlines. The source is the change contract.
    source = Path(source_path).read_bytes().decode('utf-8-sig')
    if not source.strip() or '\x00' in source:
        raise ValueError('Source must be nonempty UTF-8 text without NUL')
    # This byte editor is not the vendor compiler. Preserve supplied source;
    # language legality is verified on the actual Stu/Pro compiler afterwards.
    if before.fields['source'] == source:
        raise ValueError('Source is unchanged; no patch is needed')
    changed = copy.deepcopy(nodes)
    action = selected_program(changed[index],action_path)
    action.fields['source'], action.fields['compiled'] = source, b''
    for i, (old, new) in enumerate(zip(nodes, changed)):
        if i != index and st.serialize_strategy_array([old]) != st.serialize_strategy_array([new]):
            raise ValueError('Unrelated strategy changed')
    updated = copy.deepcopy(registry)
    updated.strategies = changed
    if [st.serialize_trigger_payload(t) for t in updated.triggers] != [st.serialize_trigger_payload(t) for t in registry.triggers]:
        raise ValueError('Trigger changed')
    inverse = copy.deepcopy(changed)
    inverse_action=selected_program(inverse[index],action_path)
    inverse_action.fields['source']=before.fields['source']
    inverse_action.fields['compiled']=before.fields['compiled']
    inv_registry = copy.deepcopy(updated)
    inv_registry.strategies = inverse
    if st.serialize_strategy_array(inverse) != plain or inv_registry.serialize() != registry_plain:
        raise ValueError('Inverse strategy patch is not byte exact')
    out = Path(output).resolve()
    out.mkdir(parents=True, exist_ok=False)
    operations = []
    for table, key, field, key_column, filename, raw in (
        ('Stgy', '0', 'lbObjects', 'iStgyID', 'Stgy_0_lbObjects.bin', wrapped_like(export.blob('Stgy','0','lbObjects'),st.serialize_strategy_array(changed))),
        ('System', 'StgyAndTrigger', 'lbContext', 'strName', 'System_StgyAndTrigger_lbContext.bin', wrapped_like(export.blob('System','StgyAndTrigger','lbContext'),updated.serialize())),
    ):
        (out / filename).write_bytes(raw)
        operations.append({'action': 'update', 'table': table, 'key_column': key_column,
                           'key': 0 if table == 'Stgy' else key,
                           'before': {field: export.fp['fingerprints'][table][key][field]},
                           'values': {field: {'blob': filename, 'sha256': sha(raw)}}})
    manifest = {'format': 'mcgs-native-bounded-update-v1', 'input_sha256': export.index['sha256'],
                'description': 'Existing strategy source replacement; changed action cache only; both containers',
                'operations': operations}
    save(out / 'manifest.json', manifest)
    proof = {'strategy_name': name, 'strategy_index': index, 'action_path':action_path,
             'before_source_sha256': sha(before.fields['source'].encode('utf-8')),
             'after_source_sha256': sha(source.encode('utf-8')),
             'changed_action_cache_bytes': 0, 'other_strategy_nodes_and_caches_exact': True,
             'all_triggers_exact': True, 'inverse_both_containers_exact': True,
             'candidate_not_database_reread': True, 'mcs_written': False,
             'source_syntax_checked':False,
             'native_compile_verified': False, 'native_runtime_verified': False}
    save(out / 'preparation.json', proof)
    return {'manifest': str(out / 'manifest.json'), **proof}

def recipe_cell(export,name,row,column,value,output):
    key='MCGS_RECIPE_'+name
    original=export.blob('System',key,'lbContext');plain=unwrapped(original)
    recipe=st.RecipeGroup.parse(plain)
    if recipe.name!=name or recipe.serialize()!=plain:
        raise ValueError('Recipe identity or original byte roundtrip differs')
    if not 0<=row<len(recipe.records) or not 0<=column<len(recipe.fields):
        raise ValueError('Recipe row/column is outside existing records')
    if '\0' in value:raise ValueError('Recipe value must not contain NUL')
    old=recipe.records[row][column]
    if old==value:raise ValueError('Recipe value unchanged')
    recipe.records[row][column]=value;new_plain=recipe.serialize()
    if st.RecipeGroup.parse(new_plain).serialize()!=new_plain:raise ValueError('Changed recipe roundtrip differs')
    recipe.records[row][column]=old
    if recipe.serialize()!=plain:raise ValueError('Recipe inverse differs')
    out=Path(output).resolve();out.mkdir(parents=True,exist_ok=False)
    raw=wrapped_like(original,new_plain);(out/'recipe.bin').write_bytes(raw)
    manifest={'format':'mcgs-native-bounded-update-v1','input_sha256':export.index['sha256'],'operations':[{'action':'update','table':'System','key_column':'strName','key':key,'before':{'lbContext':export.fp['fingerprints']['System'][key]['lbContext']},'values':{'lbContext':{'blob':'recipe.bin','sha256':sha(raw)}}}]}
    save(out/'manifest.json',manifest)
    proof={'input_sha256':export.index['sha256'],'group':name,'row':row,'column':column,'other_fields_and_cells_preserved':True,'inverse_exact':True,'native_compile_verified':False,'native_runtime_verified':False,'source_written':False}
    save(out/'preparation.json',proof)
    return {'manifest':str(out/'manifest.json'),**proof}

def controls_patch(export,spec,output):
    import control_patch as cp
    from picture_resources import uses_picture_reference
    from 当前存盘浏览样式 import needs_saved_data_variables
    if set(spec)!={'input_sha256','controls'} or spec['input_sha256']!=export.index['sha256']:
        raise ValueError('Control spec requires current input_sha256 and controls')
    if not isinstance(spec['controls'],list) or not spec['controls']:raise ValueError('Empty controls list')
    family=export.index.get('project_family')
    variables={}
    edits=[change.get('edits',{}) for change in spec['controls']]
    needs_browser_catalog=any(needs_saved_data_variables(change) for change in edits)
    if needs_browser_catalog or any('binding' in change for change in edits):
        plain=unwrapped(export.blob('System','ObjData','lbContext'))
        if family=='Pro' or needs_browser_catalog:rows=pro_format().variables(plain)
        else:
            _,objects_rows=objects.parse(plain)
            rows=[{'name':r.name.value,'kind':r.kind,'id':r.id} for r in objects_rows]
        variables={v['name']:v for v in rows}
    references=picture_reference_index(export) if uses_picture_reference(edits) else None
    windows={};originals={};plain_originals={};paths=[];replacements={}
    for change in spec['controls']:
        if set(change)!={'window','path','sha256','edits'}:raise ValueError('Control operation requires window/path/sha256/edits')
        key=str(change['window']);path=change['path']
        for oldkey,oldpath in paths:
            if oldkey==key and (path[:len(oldpath)]==oldpath or oldpath[:len(path)]==path):raise ValueError('Duplicate or overlapping control paths')
        paths.append((key,path))
        if key not in windows:
            original=export.blob('WndUser',key,'lbObjects');plain=unwrapped(original);w=WindowArchive.parse(plain)
            if w.to_bytes()!=plain:raise ValueError('Window original roundtrip differs')
            windows[key]=w;originals[key]=original;plain_originals[key]=plain;replacements[key]=[]
        w=windows[key];record=cp.at_path(w.controls,path)
        if sha(record.payload)!=change['sha256']:raise ValueError('Control preimage SHA differs')
        replacement=cp.edit(record,change['edits'],variables,references)
        if replacement.payload==record.payload:raise ValueError('Control operation has no change')
        cp.replace_path(w.controls,path,replacement)
        replacements[key].append((path,record,replacement))
    serialized={}
    for key,w in windows.items():
        after=w.to_bytes()
        if WindowArchive.parse(after).to_bytes()!=after:raise ValueError('Changed window roundtrip differs')
        for path,record,replacement in reversed(replacements[key]):cp.replace_path(w.controls,path,record)
        if w.to_bytes()!=plain_originals[key]:raise ValueError('Control inverse changed another record or window field')
        for path,record,replacement in replacements[key]:cp.replace_path(w.controls,path,replacement)
        if w.to_bytes()!=after:raise ValueError('Control replacement replay differs')
        serialized[key]=after
    out=Path(output).resolve();out.mkdir(parents=True,exist_ok=False);operations=[]
    for key,w in windows.items():
        filename='window-'+key+'.bin';raw=wrapped_like(originals[key],serialized[key]);(out/filename).write_bytes(raw)
        operations.append({'action':'update','table':'WndUser','key_column':'iID','key':int(key),'before':{'lbObjects':export.fp['fingerprints']['WndUser'][key]['lbObjects']},'values':{'lbObjects':{'blob':filename,'sha256':sha(raw)}}})
    save(out/'manifest.json',{'format':'mcgs-native-bounded-update-v1','input_sha256':export.index['sha256'],'operations':operations})
    proof={'control_count':len(paths),'window_count':len(windows),'outside_target_records_exact':True,'window_fields_and_events_exact':True,'animations_preserved':not any('animations' in change['edits'] for change in spec['controls']),'inverse_replacement_exact':True,'source_written':False,'native_compile_verified':False,'native_runtime_verified':False}
    save(out/'preparation.json',proof)
    return {'manifest':str(out/'manifest.json'),**proof}


def picture_reference_index(export):
    from picture_resources import PictureResource
    identities={}
    used_names=set()
    for table,key in export.rows:
        if table=='System' and re.fullmatch(r'MCGS_PICTURE_DATA_[0-9]+',key):
            q=PictureResource.parse(unwrapped(export.blob(table,key,'lbContext')))
            identity=q.name.value
            folded=identity.casefold()
            if not identity or folded in used_names:raise ValueError('Empty or ambiguous library picture reference name')
            used_names.add(folded)
            identities[identity]=key
    return identities


def resource_inspect(export,key):
    from picture_resources import PictureResource,raster_details
    from 原生界面样式 import CommonEnvelope,GroupArchive
    if not re.fullmatch(r'MCGS_PICTURE_DATA_[0-9]+',key):raise ValueError('Expected an existing picture data row key')
    plain=unwrapped(export.blob('System',key,'lbContext'));q=PictureResource.parse(plain)
    result={'key':key,'sha256':sha(plain),'name':q.name.value,'identity':q.identity.value,
        'kind':q.kind,'width':q.width,'height':q.height,'payload_bytes':len(q.payload),
        'roundtrip_equal':True,'source_written':False,'native_compile_verified':False}
    if q.kind==16:
        try:
            group,end=q.vector();children=[]
            def visit(records,path):
                for i,r in enumerate(records):
                    current=path+[i];cm=CommonEnvelope.parse(r)
                    children.append({'path':current,'kind':r.type_id,'sha256':sha(r.payload),'bounds':list(cm.rect)})
                    if r.type_id==0x503a:visit(GroupArchive.parse(r).children,current)
            visit(group.children,[])
            result.update(format='native-VECT',children=children,padding_bytes=len(q.payload)-end)
        except ValueError as exc:result.update(format='opaque',edit_gap=str(exc))
    else:
        try:
            info=raster_details(q.payload)
            result.update(format=info['format'],raster=info,dimensions_match=(q.width,q.height)==(info['width'],info['height']))
        except (ValueError,OSError) as exc:result.update(format='opaque',edit_gap=str(exc))
    return result


def resources_patch(export,spec,output):
    """Change existing raster/vector resources; retain their names and identities."""
    from picture_resources import PictureResource,image_hex
    if not isinstance(spec,dict) or set(spec)!={'input_sha256','resources'} or spec['input_sha256']!=export.index['sha256']:
        raise ValueError('Resource spec requires current input_sha256 and resources')
    if not isinstance(spec['resources'],list) or not spec['resources']:raise ValueError('Empty resources list')
    rows=[];seen=set()
    for item in spec['resources']:
        if not isinstance(item,dict) or set(item)!={'key','sha256','edits'}:raise ValueError('Resource requires key/sha256/edits')
        key=item['key']
        if not isinstance(key,str) or not re.fullmatch(r'MCGS_PICTURE_DATA_[0-9]+',key) or key in seen:
            raise ValueError('Resource key must identify a unique existing picture data row')
        seen.add(key)
        raw=export.blob('System',key,'lbContext');plain=unwrapped(raw)
        if sha(plain)!=item['sha256']:raise ValueError('Resource plaintext preimage SHA differs')
        q=PictureResource.parse(plain);edits=item['edits']
        if not isinstance(edits,dict):raise ValueError('Resource edits must be an object')
        if set(edits)=={'raster_hex'} and isinstance(edits['raster_hex'],str):q.replace_raster(image_hex(edits['raster_hex']))
        elif set(edits)=={'vector_children'}:q.edit_vector(edits['vector_children'])
        else:raise ValueError('Resource edit requires raster_hex or vector_children')
        after=q.to_bytes()
        if after==plain:raise ValueError('Resource operation has no change')
        reread=PictureResource.parse(after)
        # Restore only the permitted dimensions/payload for an exact identity proof.
        original=PictureResource.parse(plain)
        reread.width,reread.height,reread.payload=original.width,original.height,original.payload
        if reread.to_bytes()!=plain:raise ValueError('Resource identity or envelope changed unexpectedly')
        rows.append((key,wrapped_like(raw,after)))
    out=Path(output).resolve();out.mkdir(parents=True,exist_ok=False);operations=[]
    for index,(key,raw) in enumerate(rows):
        filename=f'resource-{index:04d}.bin';(out/filename).write_bytes(raw)
        operations.append({'action':'update','table':'System','key_column':'strName','key':key,
            'before':{'lbContext':export.fp['fingerprints']['System'][key]['lbContext']},
            'values':{'lbContext':{'blob':filename,'sha256':sha(raw)}}})
    save(out/'manifest.json',{'format':'mcgs-native-bounded-update-v1','input_sha256':export.index['sha256'],'operations':operations})
    proof={'resource_count':len(rows),'resource_identities_preserved':True,'other_resource_rows_exact':True,
        'source_written':False,'candidate_not_database_reread':True,'native_compile_verified':False,'native_runtime_verified':False}
    save(out/'preparation.json',proof)
    return {'manifest':str(out/'manifest.json'),**proof}


class BatchExport(Export):
    """One verified in-memory view per batch; the project baseline never changes."""
    def __init__(self, export):
        self.export=export
        self.index=copy.deepcopy(export.index)
        self.fp=copy.deepcopy(export.fp)
        self.rows=export.rows
        self.verified={}
        self.changed={}

    def blob(self,table,key,field):
        ident=(table,str(key),field)
        if ident in self.changed:return self.changed[ident]
        if ident not in self.verified:
            raw=self.export.blob(table,key,field)
            fingerprints=self.fp['fingerprints'].setdefault(table,{}).setdefault(str(key),{})
            if field not in fingerprints:fingerprints[field]=f'binary:{len(raw)}:{sha(raw)}'
            self.verified[ident]=raw
        return self.verified[ident]

    def accept(self,manifest):
        data=load(manifest)
        if data['input_sha256']!=self.index['sha256']:raise ValueError('Batch step baseline differs')
        for op in data['operations']:
            table,key=op['table'],str(op['key'])
            for field,info in op['values'].items():
                if op['before'][field]!=self.fp['fingerprints'][table][key][field]:
                    raise ValueError('Batch step before fingerprint differs')
                path=(manifest.parent/info['blob']).resolve()
                if not path.is_relative_to(manifest.parent):raise ValueError('Batch step BLOB path escapes')
                raw=path.read_bytes()
                if sha(raw)!=info['sha256']:raise ValueError('Batch step BLOB SHA differs')
                self.changed[table,key,field]=raw
                self.fp['fingerprints'][table][key][field]=f'binary:{len(raw)}:{sha(raw)}'


class ProjectBatchSource:
    """Expose only the archive rows used by the existing batch steps."""
    def __init__(self,data,baseline,family):
        self.index={'sha256':baseline,'project_family':family}
        self.fp={'fingerprints':{}}
        self.rows={}
        for table,key_column in (('WndUser','iID'),('Stgy','iStgyID'),('System','strName'),('WndDevice','iWndDevID')):
            for row in data[table]['rows']:
                key=str(row[key_column])
                if table=='Stgy' and key!='0':continue
                if table=='System' and not re.fullmatch(
                        r'ObjData|StgyAndTrigger|MCGS_RECIPE_.+|MCGS_PICTURE_DATA_[0-9]+',key):
                    continue
                identity=(table,key)
                if identity in self.rows:raise ValueError('Duplicate batch project row: '+table+'/'+key)
                self.rows[identity]=row

    def blob(self,table,key,field):
        if field!=('lbContext' if table=='System' else 'lbObjects'):
            raise ValueError('Unexpected batch project archive field')
        return base64.b64decode(self.rows[table,str(key)][field]['binary'],validate=True)


def prepare_batch(export,plan_path):
    """Plan the existing bounded steps against a single baseline and staged BLOBs."""
    plan_path=Path(plan_path).resolve();plan=load(plan_path)
    if set(plan)!={'input_sha256','steps'} or plan['input_sha256']!=export.index['sha256']:
        raise ValueError('Batch plan requires current input_sha256 and steps')
    if not isinstance(plan['steps'],list) or not plan['steps']:raise ValueError('Empty batch steps')
    view=BatchExport(export);proofs=[]
    with tempfile.TemporaryDirectory(prefix='mcgs-bounded-batch-') as temporary:
        for index,step in enumerate(plan['steps']):
            if not isinstance(step,dict):raise ValueError('Batch step must be an object')
            command=step.get('command');step_out=Path(temporary)/str(index)
            tick=time.perf_counter()
            if command=='controls':
                if set(step)!={'command','spec'}:raise ValueError('Controls batch step requires only spec')
                proof=controls_patch(view,load((plan_path.parent/step['spec']).resolve()),step_out)
            elif command=='resources':
                if set(step)!={'command','spec'}:raise ValueError('Resources batch step requires only spec')
                proof=resources_patch(view,load((plan_path.parent/step['spec']).resolve()),step_out)
            elif command=='strategy-source':
                if set(step)-{'command','strategy_name','source','action_path'} or not {'strategy_name','source'}<=set(step):
                    raise ValueError('Strategy batch step requires strategy_name/source and optional action_path')
                proof=strategy_source(view,step['strategy_name'],(plan_path.parent/step['source']).resolve(),step_out,step.get('action_path'))
            elif command=='recipe-cell':
                if set(step)!={'command','group','row','column','value'} or type(step['row'])is not int or type(step['column'])is not int or not isinstance(step['value'],str):
                    raise ValueError('Recipe batch step requires group/row/column/value')
                proof=recipe_cell(view,step['group'],step['row'],step['column'],step['value'],step_out)
            else:raise ValueError('Batch supports controls, resources, strategy-source and recipe-cell only')
            view.accept(step_out/'manifest.json')
            proof.pop('manifest',None)
            proofs.append({'command':command,'elapsed_ms':round((time.perf_counter()-tick)*1000,3),**proof})
    return view,proofs


def apply_project_batch(data,baseline,family,plan_path):
    source=ProjectBatchSource(data,baseline,family)
    view,proofs=prepare_batch(source,plan_path)
    changed=0
    for (table,key,field),raw in view.changed.items():
        if raw==view.verified[table,key,field]:continue
        source.rows[table,key][field]={'binary':base64.b64encode(raw).decode('ascii')}
        changed+=1
    return {'step_count':len(proofs),'fields':changed}


def batch_edit(export,plan_path,output):
    """Compose proven bounded edits, including repeated rows, into one manifest."""
    started=time.perf_counter()
    out=Path(output).resolve()
    if out.exists():raise ValueError('Batch output must be a new directory')
    view,proofs=prepare_batch(export,plan_path)
    blobs=[]
    keys={'System':'strName','Stgy':'iStgyID','WndUser':'iID','WndDevice':'iWndDevID'}
    for (table,key,field),raw in sorted(view.changed.items()):
        fingerprint=f'binary:{len(raw)}:{sha(raw)}'
        if fingerprint==export.fp['fingerprints'][table][key][field]:continue
        filename=f'blob-{len(blobs):04d}.bin'
        op={'action':'update','table':table,'key_column':keys[table],
            'key':key if table=='System' else int(key),
            'before':{field:export.fp['fingerprints'][table][key][field]},
            'values':{field:{'blob':filename,'sha256':sha(raw)}}}
        blobs.append((filename,raw,op))
    if not blobs:raise ValueError('Batch has no net change')
    out.mkdir(parents=True,exist_ok=False)
    for filename,raw,_ in blobs:(out/filename).write_bytes(raw)
    save(out/'manifest.json',{'format':'mcgs-native-bounded-update-v1','input_sha256':export.index['sha256'],
                             'operations':[op for _,_,op in blobs]})
    proof={'step_count':len(proofs),'fields':len(blobs),'steps':proofs,
           'elapsed_ms':round((time.perf_counter()-started)*1000,3),
           'single_baseline':True,'source_written':False,'candidate_not_database_reread':True,
           'native_compile_verified':False,'native_runtime_verified':False}
    save(out/'preparation.json',proof)
    return {'manifest':str(out/'manifest.json'),**proof}


def normalize_inputs(export,output):
    import control_patch as cp
    from mcs_input_text import InputRecord,InputMetadata
    from 原生界面样式 import CommonEnvelope,GroupArchive
    changes=[]
    def visit(controls,key,path=()):
        for i,record in enumerate(controls):
            current=list(path)+[i]
            if record.type_id==0x503a:visit(GroupArchive.parse(record).children,key,current)
            if record.type_id!=0x5025:continue
            q=InputRecord.parse(CommonEnvelope.parse(record).project_without_animations())
            try:InputMetadata.parse(q.common.metadata)
            except ValueError:
                changes.append({'window':int(key),'path':current,'sha256':sha(record.payload),'edits':{'repair_input_metadata':True}})
    for (table,key),row in export.rows.items():
        if table=='WndUser':visit(WindowArchive.parse(unwrapped(export.blob(table,key,'lbObjects'))).controls,key)
    if not changes:raise ValueError('No measured stale nested input metadata counts found')
    result=controls_patch(export,{'input_sha256':export.index['sha256'],'controls':changes},output)
    save(Path(output)/'repairs.json',{'scope':'only nested metadata length prefixes; exact primary/mirror appearance required','controls':changes})
    return result

def sync_tags_offline(export, xml_path, output, *, device_row='1', gvls=None, prefixes=None, globs=None, regexes=None,
                      explicit_tags=None, xml_mode='auto', bind_mode='native-import', rw_mode='native-rw',
                      reuse_existing_obj=False, device_name=None):
    import mcs_device_freetag as ft_codec
    out=Path(output).resolve()
    if out.exists():raise ValueError('Output directory must be new')
    row_key=str(device_row)
    if ('WndDevice',row_key) not in export.rows:raise ValueError(f'WndDevice row {row_key!r} not found in export')
    if ('System','ObjData') not in export.rows:raise ValueError('System/ObjData row not found in export')
    wd_raw=export.blob('WndDevice',row_key,'lbObjects')
    od_raw=export.blob('System','ObjData','lbContext')
    plan=ft_codec.plan_freetag_sync(
        wd_raw=wd_raw, od_raw=od_raw, xml_path=Path(xml_path).resolve(strict=True),
        gvls=gvls, prefixes=prefixes, globs=globs, regexes=regexes, explicit_tags=explicit_tags,
        xml_mode=xml_mode, bind_mode=bind_mode, rw_mode=rw_mode, reuse_existing_obj=reuse_existing_obj,
        device_name=device_name,
    )
    return write_device_patch(export, row_key, out, wd_raw, od_raw, plan,
                              xml_path=str(Path(xml_path).resolve()))


def write_device_patch(export, row_key, out, wd_raw, od_raw, plan, **details):
    out.mkdir(parents=True, exist_ok=False)
    operations=[]
    new_od_raw=plan.pop('new_od_raw')
    new_wd_raw=plan.pop('new_wd_raw')
    if new_od_raw != od_raw:
        od_name='System_ObjData_lbContext.bin'
        (out/od_name).write_bytes(new_od_raw)
        operations.append({
            'action':'update','table':'System','key_column':'strName','key':'ObjData',
            'before':{'lbContext':export.fp['fingerprints']['System']['ObjData']['lbContext']},
            'values':{'lbContext':{'blob':od_name,'sha256':sha(new_od_raw)}},
        })
    if new_wd_raw != wd_raw:
        wd_name=f'WndDevice_{row_key}_lbObjects.bin'
        (out/wd_name).write_bytes(new_wd_raw)
        operations.append({
            'action':'update','table':'WndDevice','key_column':'iWndDevID','key':int(row_key),
            'before':{'lbObjects':export.fp['fingerprints']['WndDevice'][row_key]['lbObjects']},
            'values':{'lbObjects':{'blob':wd_name,'sha256':sha(new_wd_raw)}},
        })
    manifest={'format':'mcgs-native-bounded-update-v1','input_sha256':export.index['sha256'],'operations':operations}
    save(out/'manifest.json', manifest)
    proof={
        **plan,
        'device_row':int(row_key),
        **details,
        'operation_count':len(operations),
        'source_written':False,
        'candidate_not_database_reread':True,
        'native_compile_verified':False,
        'native_runtime_verified':False,
    }
    save(out/'preparation.json', proof)
    return {'manifest':str(out/'manifest.json'),**proof}


def load_explicit_s7plus_tags(path, *, tia_plc=None, expected_sha256=None):
    if not path:
        return None
    from plc_export_tia_tags import read_explicit_selection
    selected, digest = read_explicit_selection(path, tia_plc=tia_plc)
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError('Siemens selection changed during loading')
    return selected


def s7plus_manifest_storage(manifest):
    provenance = manifest.get('provenance') or {}
    evidence = provenance.get('snapshot_files_sha256') or provenance.get('tia_snapshot_files_sha256') or {}
    return {key.replace('\\', '/'): value for key, value in evidence.items()}


def s7plus_snapshot_matches(manifest, staged_hashes, *, source_sha256=None):
    """Compare the complete inner snapshot after AGLink receipt validation."""
    from s7plus_aglink import TIA_PROJECT, STORAGE, expected_staging, normalized_files
    try:
        stated = normalized_files(s7plus_manifest_storage(manifest))
        copied = normalized_files(staged_hashes)
        archives = {k: v for k, v in stated.items() if Path(k).suffix.startswith('.zap')}
        outer = {k: v for k, v in copied.items() if Path(k).suffix.startswith('.zap')}
        if outer and source_sha256 is not None and list(outer.values()) != [source_sha256]:
            return False
        if archives:
            if len(stated) != 1 or not TIA_PROJECT.fullmatch(Path(next(iter(archives))).suffix):
                return False
            # Check both layers independently, including the complete PEData set.
            files = manifest['provenance'].get('zap_project_files_sha256')
            return copied == expected_staging(files, 's7plusinput.ap20' in copied, archives)
        files = {k: v for k, v in stated.items() if STORAGE.fullmatch(k)
                 or ('/' not in k and TIA_PROJECT.fullmatch(Path(k).suffix))}
        # An AP snapshot pins the inner bytes, independent of packaging.
        # _read_receipt binds the single ZAP hash to the source and its staged copy.
        return copied == expected_staging(files, 's7plusinput.ap20' in copied, outer or None)
    except ValueError:
        return False


def check_s7plus_manifest_source(manifest, cache_receipt, project_path, cache_path):
    if manifest is None:
        return
    from plc_export_tia_tags import require_writable_manifest
    require_writable_manifest(manifest)
    expected = (manifest.get("provenance") or {}).get("aglink_cache_sha256")
    if expected is not None and (not isinstance(expected, str) or len(expected) != 64
                                 or any(c not in '0123456789abcdef' for c in expected)):
        raise ValueError("Invalid Siemens manifest cache hash")
    if cache_receipt:
        from s7plus_native_source import _read_receipt
        _, evidence = _read_receipt(Path(cache_receipt), Path(project_path) if project_path else None,
                                    Path(cache_path) if cache_path else None)
        if expected and evidence['cache_sha256'] != expected:
            raise ValueError("Siemens manifest and cache receipt refer to different caches")
    if not s7plus_manifest_storage(manifest):
        if not expected:
            return "detached_manifest_no_fingerprint"
        if cache_path and sha(Path(cache_path).read_bytes()) != expected:
            raise ValueError("Siemens manifest and cache hash differ")
        return "manifest_cache_hash"
    if cache_receipt:
        if s7plus_snapshot_matches(manifest, evidence['staged_project_pre_post_sha256'],
                                   source_sha256=evidence['cache_source_sha256']):
            return 'manifest_snapshot_and_receipt'
        raise ValueError('Siemens manifest and cache receipt refer to different or unverified saved project bytes')
    if cache_path:
        if expected and sha(Path(cache_path).read_bytes()) == expected:
            return 'manifest_cache_hash'
        raise ValueError('Siemens manifest with a standalone cache needs a matching --cache-receipt or manifest cache hash')
    if project_path:
        from plc_export_tia_tags import check_snapshot
        check_snapshot(Path(project_path), s7plus_manifest_storage(manifest))
        return 'manifest_snapshot_and_project'
    raise ValueError('Siemens manifest lacks saved TIA provenance for the chosen source; supply a matching cache receipt')


def check_pro_patch_directions(plan):
    """An ADD can replace the device cache, affecting retained channels as well."""
    from pro_s7plus_sync import check_native_directions
    first = plan['before_stats'].get('channel_count')
    count = plan.get('added_channel_count')
    total = plan['after_stats'].get('channel_count')
    if (type(first) is not int or first < 0 or type(count) is not int or count < 0
            or plan.get('rebound_channel_count') or plan.get('retired_channels')
            or type(total) is not int or total != first + count):
        raise ValueError('Pro 通道的读写方向证据不完整')
    # Only the selected CPU was probed. Unselected slots must be accounted
    # for separately, at the original ordinal, with exact byte preservation.
    remaining = set(range(first))
    siblings = plan.get('retained_siblings', [])
    if not isinstance(siblings, list):
        raise ValueError('Pro 保留通道证据不完整')
    for row in siblings:
        if not isinstance(row, dict):
            raise ValueError('Pro 保留通道缺少原始字节证据')
        index, key = row.get('ch_index'), row.get('project_key')
        selected, roots = plan.get('selected_project_key'), plan.get('root_aliases', {})
        digest, parts = row.get('before_sha256'), row.get('parts')
        if (type(index) is not int or index not in remaining or not isinstance(roots, dict)
                or not isinstance(key, str) or not isinstance(selected, str)
                or key.casefold() == selected.casefold() or not roots.get(selected) or not roots.get(key)
                or not isinstance(roots[key], str) or not isinstance(roots[selected], str)
                or roots[key].casefold() == roots[selected].casefold()
                or not isinstance(parts, list) or len(parts) < 3 or parts[0] != roots[key]
                or not all(isinstance(p, str) and p for p in parts) or '.'.join(parts) != row.get('path')
                or not isinstance(digest, str) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest)
                or digest != row.get('after_sha256')):
            raise ValueError('Pro 其他 CPU 的原始槽位或字节证据不符')
        remaining.remove(index)
    for rows, indices in ((plan.get('retained_directions', []), remaining),
                          (plan.get('allocated_objects'), set(range(first, total)))):
        if not isinstance(rows, list) or len(rows) != len(indices):
            raise ValueError('Pro 通道的读写方向证据不完整')
        check_native_directions(rows)
        if (any(type(row.get('ch_index')) is not int for row in rows)
                or {row['ch_index'] for row in rows} != indices):
            raise ValueError('Pro 通道的读写方向证据与通道索引不符')


def s7plus_source_hashes(**paths):
    result = {}
    for label, value in paths.items():
        if value is not None:
            with Path(value).open('rb') as stream:
                result[label] = hashlib.file_digest(stream, 'sha256').hexdigest()
    return result


def sync_s7plus_offline(export, output, *, device_row='1', device_name=None, tags_manifest=None,
                       tia_project=None, tia_plc=None, aglink_cache=None, cache_receipt=None,
                       driver_dir=None, native_timeout=60, include_udts=False,
                       explicit_tags=None, tags_file=None, prefixes=None, globs=None, regexes=None,
                       direction_policy='tia', reuse_existing_obj=False, var_prefix=''):
    from mcs_device_s7plus import plan_s7plus_sync
    from s7plus_native_source import prepare_selection
    from plc_export_tia_tags import explicit_selection, load_manifest, require_writable_manifest

    family = s7plus_project_family(export)
    out = Path(output).resolve()
    if out.exists():
        raise ValueError('Output directory must be new')
    row_key = str(device_row)
    if not row_key.isascii() or not row_key.isdecimal() :
        raise ValueError('--device-row must identify a nonnegative WndDevice row')
    row_key = str(int(row_key))
    if ('WndDevice', row_key) not in export.rows:
        raise ValueError(f'WndDevice row {row_key!r} not found in export')
    if ('System', 'ObjData') not in export.rows:
        raise ValueError('System/ObjData row not found in export')
    wnd = export.blob('WndDevice', row_key, 'lbObjects')
    objdata = export.blob('System', 'ObjData', 'lbContext')
    if not is_s7plus_device(wnd):
        raise ValueError(f'WndDevice row {row_key!r} is not a Siemens S7Plus driver archive')
    if not any((tia_project, aglink_cache, cache_receipt)):
        raise ValueError('Siemens patch requires --tia-project, --aglink-cache or --cache-receipt')
    if native_timeout <= 0:
        raise ValueError('--native-timeout must be positive')
    sources = dict(tags_manifest=tags_manifest, aglink_cache=aglink_cache, cache_receipt=cache_receipt)
    if tags_file:
        sources['tags_file'] = tags_file
    if tia_project and (cache_receipt or not aglink_cache) and Path(tia_project).suffix.casefold().startswith('.zap'):
        sources['tia_archive'] = tia_project
    source_hashes = s7plus_source_hashes(**sources)
    manifest = load_manifest(Path(tags_manifest), tia_plc=tia_plc) if tags_manifest else None
    if tags_file:
        if explicit_tags is not None:
            raise ValueError('Specify only one explicit Siemens selection')
        explicit_tags = load_explicit_s7plus_tags(
            tags_file, tia_plc=tia_plc, expected_sha256=source_hashes['tags_file'])
    elif explicit_tags is not None:
        explicit_tags = explicit_selection(explicit_tags, tia_plc=tia_plc)
    symbolic = isinstance(explicit_tags, dict)
    if symbolic:
        if manifest is not None and manifest != explicit_tags:
            raise ValueError('Conflicting Siemens manifests: use a plain path list with --tags-manifest')
        manifest = explicit_tags
        explicit_tags = manifest['tags']
    attestation = check_s7plus_manifest_source(manifest, cache_receipt, tia_project, aglink_cache)
    out.parent.mkdir(parents=True, exist_ok=True)
    source_work = Path(tempfile.mkdtemp(prefix=f'{out.name}-native-', dir=out.parent))
    target = {}
    if family == 'Pro' and device_name is not None:
        from pro_device_archive import ProWndDeviceArchive
        archive = ProWndDeviceArchive.parse(wnd).select(name=device_name)
        target['selector'] = archive.selector(archive.target())
    elif device_name is not None:
        from mcs_device_s7plus import checked_archive
        archive = checked_archive(wnd).select(name=device_name)
        target['selector'] = archive._identity()[1]
    selection = prepare_selection(
        wd_raw=wnd, work_dir=source_work, project_family=family, **target,
        tia_project=Path(tia_project).resolve(strict=True) if tia_project else None,
        aglink_cache=Path(aglink_cache).resolve(strict=True) if aglink_cache else None,
        cache_receipt=Path(cache_receipt).resolve(strict=True) if cache_receipt else None,
        driver_dir=Path(driver_dir).resolve(strict=True) if driver_dir else None,
        timeout=native_timeout, tia_plc=tia_plc, manifest=manifest,
    )
    requested_directions = {}
    if symbolic:
        from mcs_device_s7plus import manifest_selection, _tree_paths, selection_cpu, select_root
        cpu = selection_cpu(selection, manifest, tia_plc)
        alias = select_root(selection.tree, cpu).name
        available = {path: parts for path, parts in _tree_paths(selection.tree)[0].items() if parts[0] == alias}
        if family == 'Pro':
            # Match explicit symbols against the same selected-root projection as the patch planner.
            from pro_s7plus_payload import table_manifest
            projected = table_manifest(manifest, available, selection.provenance.get('projected_prefixes'),
                                       cache=selection.cache, provenance=selection.provenance)
            explicit_tags = projected['tags']
        matched = manifest_selection(explicit_tags, available)
        if not matched:
            raise ValueError('No authorized Siemens symbol survived selection')
        explicit_tags = [path for path, _ in matched]
        requested_directions = {path: row['rw_dir'] for path, row in matched if 'rw_dir' in row}
    elif explicit_tags:
        from pro_s7plus_payload import project_path
        paths = []
        for item in explicit_tags:
            row = {'tag': item} if isinstance(item, str) else item
            path = row.get('tag') or row.get('plc_tag') or row.get('path')
            path = project_path(path, selection.provenance.get('projected_prefixes') or {})
            paths.append(path)
            if 'rw_dir' in row:
                requested_directions[path] = row['rw_dir']
        explicit_tags = paths
    expected_cache = ((manifest or {}).get('provenance') or {}).get('aglink_cache_sha256')
    if (expected_cache or attestation == 'manifest_cache_hash') and sha(selection.cache) != expected_cache:
        raise ValueError('Staged Siemens cache differs from its manifest hash')
    if attestation and attestation not in ('manifest_cache_hash', 'detached_manifest_no_fingerprint'):
        if not s7plus_snapshot_matches(manifest, selection.provenance.get('staged_project_pre_post_sha256', {}),
                                       source_sha256=selection.provenance.get('cache_source_sha256')):
            raise ValueError('Staged Siemens source changed after manifest validation')
        selection.provenance['cache_snapshot_matched'] = True
    if attestation:
        selection.provenance['manifest_source_attestation'] = attestation
    from mcs_device_s7plus import selection_cpu
    selected_cpu = selection_cpu(selection, manifest, tia_plc, explicit_tags)
    plan = plan_s7plus_sync(
        wd_raw=wnd, od_raw=objdata, selection=selection, manifest=manifest, project_family=family, **target,
        include_udts=include_udts, explicit_tags=explicit_tags,
        prefixes=prefixes, globs=globs, regexes=regexes, direction_policy=direction_policy,
        cpu=selected_cpu, reuse_existing_obj=reuse_existing_obj, var_prefix=var_prefix,
    )
    if plan.get('project_family', family) != family:
        raise ValueError('Siemens patch codec disagrees with the exported project family')
    if family == 'Pro':
        from pro_s7plus_sync import check_status, window_status
        status = window_status(export, objdata)
        check_status(status, plan['allocated_objects'])
        if status != window_status(export, plan['new_od_raw']):
            raise ValueError('Pro global device status objects changed')
    if (source_hashes != s7plus_source_hashes(**sources)
            or (aglink_cache and source_hashes['aglink_cache'] != sha(selection.cache))
            or ('tia_archive' in sources and source_hashes['tia_archive'] != selection.provenance.get('cache_source_sha256'))
            or (cache_receipt and source_hashes['cache_receipt'] != selection.provenance.get('cache_receipt_sha256'))):
        raise ValueError('Siemens manifest, archive, cache or receipt changed during patch preparation')
    require_writable_manifest(manifest)
    if family == 'Pro':
        projected = plan.get('projected_channels', {})
        requested_directions = {projected.get(path, path): direction
                                for path, direction in requested_directions.items()}
    for row in [*plan['allocated_objects'], *plan.get('retained_directions', [])]:
        if row['path'] in requested_directions:
            direction = requested_directions[row['path']]
            if (type(direction) is not int or direction not in (0, 1, 2)
                    or direction != row.get('planned_access', row.get('access'))):
                raise ValueError('Siemens patch differs from the explicit read/write direction')
    if family == 'Pro':
        check_pro_patch_directions(plan)
    plan.update(project_family=family, project_version=export.index.get('project_version'),
                wnddevice_sha256=sha(plan['new_wd_raw']), objdata_sha256=sha(plan['new_od_raw']),
                source_file_hashes=source_hashes)
    return write_device_patch(
        export, row_key, out, wnd, objdata, plan,
        driver_family='siemens-s7plus', native_source_work_dir=str(source_work),
        tags_manifest=str(Path(tags_manifest).resolve()) if tags_manifest else None,
        tia_plc=selected_cpu,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    check = commands.add_parser('audit')
    check.add_argument('--export', dest='export_dir', required=True)
    batch=commands.add_parser('batch-edit')
    batch.add_argument('--export',dest='export_dir',required=True)
    batch.add_argument('--plan',required=True)
    batch.add_argument('--out',required=True)
    patch = commands.add_parser('strategy-source')
    patch.add_argument('--export', dest='export_dir', required=True)
    patch.add_argument('--strategy-name', required=True)
    patch.add_argument('--source', required=True)
    patch.add_argument('--out', required=True)
    patch.add_argument('--action-path',help='Explicit existing script row,cell,action indexes')
    recipe=commands.add_parser('recipe-cell')
    recipe.add_argument('--export',dest='export_dir',required=True)
    recipe.add_argument('--group',required=True)
    recipe.add_argument('--row',type=int,required=True)
    recipe.add_argument('--column',type=int,required=True)
    recipe.add_argument('--value',required=True)
    recipe.add_argument('--out',required=True)
    controls=commands.add_parser('controls')
    controls.add_argument('--export',dest='export_dir',required=True)
    controls.add_argument('--spec',required=True)
    controls.add_argument('--out',required=True)
    resources=commands.add_parser('resources',help='Bounded existing native raster/VECT library edits')
    resources.add_argument('--export',dest='export_dir',required=True)
    resource_mode=resources.add_mutually_exclusive_group(required=True)
    resource_mode.add_argument('--spec',help='JSON edits with baseline and resource preimages')
    resource_mode.add_argument('--key',help='Inspect one existing resource and its vector child paths')
    resources.add_argument('--out',help='New candidate directory, required with --spec')
    normalize=commands.add_parser('normalize-inputs')
    normalize.add_argument('--export',dest='export_dir',required=True)
    normalize.add_argument('--out',required=True)
    sync_ft=commands.add_parser('sync-tags-offline',help='Bounded offline WndDevice + ObjData patch generator')
    sync_ft.add_argument('--export',dest='export_dir',required=True)
    sync_ft.add_argument('--driver',choices=['inovance-freetag','siemens-s7plus'],default='inovance-freetag')
    sync_ft.add_argument('--xml',help='Standard CODESYS/iFA <Symbolconfiguration> XML file')
    sync_ft.add_argument('--tags-manifest',help='Normalized Siemens TIA tag manifest')
    sync_ft.add_argument('--tia-project',help='Isolated TIA project, archive or local session')
    sync_ft.add_argument('--tia-plc',help='Exact Siemens PLC selector')
    sync_ft.add_argument('--aglink-cache',help='Existing native Siemens AGLINK cache')
    sync_ft.add_argument('--cache-receipt',help='Verified Siemens AGLINK cache receipt')
    sync_ft.add_argument('--s7plus-driver-dir',help='Siemens driver files; defaults to the project device UI directory')
    sync_ft.add_argument('--native-timeout',type=int,help='Isolated native helper timeout in seconds')
    sync_ft.add_argument('--include-udts',action='store_true',help='Include native UDT catalog paths in Siemens selection')
    sync_ft.add_argument('--import-all',action='store_true',help='Explicitly use the complete Siemens selection')
    sync_ft.add_argument('--out',required=True,help='New output directory for manifest.json + BLOBs')
    sync_ft.add_argument('--device-name',help='Device name or full path in the requested window')
    sync_ft.add_argument('--device-row',default='1',help='Target WndDevice iWndDevID row key (default 1)')
    sync_ft.add_argument('--gvl',action='append',default=[],help='Filter by GVL name (repeatable)')
    sync_ft.add_argument('--tag-prefix',action='append',default=[],help='Filter by PLC/HMI prefix (repeatable)')
    sync_ft.add_argument('--filter',action='append',default=[],help='Filter by glob wildcard (repeatable)')
    sync_ft.add_argument('--regex',action='append',default=[],help='Filter by regex (repeatable)')
    sync_ft.add_argument('--tags-file',help='Optional JSON file (list of tag strings or {tags:[...]}) to explicitly include')
    sync_ft.add_argument('--xml-mode',choices=['auto','replace-tree','incremental'])
    sync_ft.add_argument('--bind-mode',choices=['native-import','prebound'])
    sync_ft.add_argument('--rw-mode',choices=['native-rw','from-xml'])
    sync_ft.add_argument('--s7plus-direction-policy',choices=['tia','native'])
    sync_ft.add_argument('--reuse-existing-obj',action='store_true')
    sync_ft.add_argument('--var-prefix', default='')
    sync_ft.add_argument('--overwrite', '--force', action='store_true')
    args = parser.parse_args()
    if args.command == 'sync-tags-offline' and args.overwrite and Path(args.out).is_dir():
        from uuid import uuid4
        args.out = str(Path(args.out) / uuid4().hex)
    export = Export(args.export_dir)
    if args.command=='audit':result=audit(export)
    elif args.command=='batch-edit':result=batch_edit(export,args.plan,args.out)
    elif args.command=='normalize-inputs':result=normalize_inputs(export,args.out)
    elif args.command=='controls':result=controls_patch(export,load(Path(args.spec)),args.out)
    elif args.command=='sync-tags-offline' and args.driver=='siemens-s7plus':
        if any((args.xml,args.gvl,args.xml_mode,args.bind_mode,args.rw_mode)):
            raise ValueError('Siemens S7Plus does not accept Inovance XML/GVL/binding options')
        if args.import_all and any((args.tags_file,args.tag_prefix,args.filter,args.regex)):
            raise ValueError('Siemens --import-all is incompatible with explicit selections and filters')
        result=sync_s7plus_offline(
            export,args.out,device_row=args.device_row,device_name=args.device_name,tags_manifest=args.tags_manifest,
            tia_project=args.tia_project,tia_plc=args.tia_plc,aglink_cache=args.aglink_cache,
            cache_receipt=args.cache_receipt,driver_dir=args.s7plus_driver_dir,
            native_timeout=args.native_timeout if args.native_timeout is not None else 60,
            include_udts=args.include_udts,tags_file=args.tags_file,
            prefixes=args.tag_prefix,globs=args.filter,regexes=args.regex,
            direction_policy=args.s7plus_direction_policy or 'tia',
            reuse_existing_obj=args.reuse_existing_obj, var_prefix=args.var_prefix,
        )
    elif args.command=='sync-tags-offline':
        if args.xml is None:
            sync_ft.error('the following arguments are required: --xml')
        if any((args.tags_manifest,args.tia_project,args.tia_plc,args.aglink_cache,args.cache_receipt,
                args.s7plus_driver_dir,args.native_timeout,args.include_udts,args.import_all,
                args.s7plus_direction_policy)):
            raise ValueError('Siemens options require --driver siemens-s7plus')
        explicit=None
        if args.tags_file:
            raw_tags=load(Path(args.tags_file))
            if isinstance(raw_tags,list):explicit=[t if isinstance(t,str) else (t.get('plc_tag') or t.get('tag')) for t in raw_tags]
            elif isinstance(raw_tags,dict) and isinstance(raw_tags.get('tags'),list):
                explicit=[t if isinstance(t,str) else (t.get('plc_tag') or t.get('tag')) for t in raw_tags['tags']]
            else:raise ValueError('Unsupported --tags-file format')
            explicit=[t for t in explicit if t]
        result=sync_tags_offline(export,args.xml,args.out,device_row=args.device_row,gvls=args.gvl,
                                 device_name=args.device_name,
                                 prefixes=args.tag_prefix,globs=args.filter,regexes=args.regex,
                                 explicit_tags=explicit,xml_mode=args.xml_mode or 'auto',
                                 bind_mode=args.bind_mode or 'native-import',
                                 rw_mode=args.rw_mode or 'native-rw',reuse_existing_obj=args.reuse_existing_obj)
    elif args.command=='resources':
        if args.key:result=resource_inspect(export,args.key)
        elif not args.out:raise ValueError('resources --spec requires --out')
        else:result=resources_patch(export,load(Path(args.spec)),args.out)
    elif args.command=='recipe-cell':result=recipe_cell(export,args.group,args.row,args.column,args.value,args.out)
    else:
        path=[int(v) for v in args.action_path.split(',')] if args.action_path else None
        result=strategy_source(export,args.strategy_name,args.source,args.out,path)
    print(json.dumps(result, ensure_ascii=False, indent=2))

if __name__ == '__main__':
    if hasattr(sys.stdout,'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8',errors='replace')
    try:
        main()
    except Exception as error:
        print(json.dumps({'ok': False, 'error': str(error), 'mcs_written': False}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
