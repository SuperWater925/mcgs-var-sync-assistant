"""Regress the read-only CAniVisible preview on native control archives."""

from test_factory_data import requires_templates
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image, ImageFont


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'assets/pro-3.5-cli/scripts'))
import mcgs_file as project_file

PREVIEW_SPEC = importlib.util.spec_from_file_location('offline_preview', ROOT / 'tools/离线预览.py')
preview = importlib.util.module_from_spec(PREVIEW_SPEC)
PREVIEW_SPEC.loader.exec_module(preview)

from mcgs_preview_visibility import parse_runtime_values, unwrap_outer_parentheses, visibility_result


def fixture_font(height=24, *args, **kwargs):
    # These tests inspect output pixels and reports independently of UI font availability.
    return ImageFont.truetype('arial.ttf' if os.name == 'nt' else 'DejaVuSans.ttf', round(height))


def make_export(directory, controls):
    directory.mkdir()
    data = project_file.create_data({'pages': [
        {'name': 'States', 'width': 1024, 'height': 600, 'controls': controls},
    ]})
    window, = data['WndUser']['rows']
    raw = project_file.f.archive(window['lbObjects'])
    blob = 'window.bin'
    (directory / blob).write_bytes(raw)
    fingerprint = hashlib.sha256(raw).hexdigest()
    index = {'sha256': fingerprint, 'project_family': 'Pro', 'candidate_not_database_reread': True, 'rows': [
        {'table': 'WndUser', 'row_key': '1', 'iID': 1,
         'lbObjects': {'file': blob, 'sha256': fingerprint, 'bytes': len(raw)}},
    ]}
    (directory / 'index.json').write_text(json.dumps(index), encoding='utf-8')
    return fingerprint


def state_controls():
    colors = [0xEEEE44, 0x947230, 0x57A117, 0x1230D9, 0x333333]
    return [dict(type='label', name=f'State{n}', text=f'State {n}', bounds=[40, 52, 306, 126],
                 text_color=color, visible_when=f'设备状态N={n}') for n, color in enumerate(colors)]


def run_preview(export, output, *values_paths):
    args = ['--export-dir', str(export), '--output', str(output)]
    for path in values_paths:
        args.extend(['--runtime-values', str(path)])
    with redirect_stdout(io.StringIO()), patch.object(preview, 'fnt', side_effect=fixture_font):
        preview.main(args)
    if len(values_paths) > 1:
        report = '运行态预览索引.json'
    else:
        report = '状态渲染报告.json' if values_paths else '离线渲染报告.json'
    return json.loads((output / report).read_text(encoding='utf-8'))


class OfflineVisibilityPreview(unittest.TestCase):
    @requires_templates('Pro')
    def test_five_overlapping_native_labels_use_selected_state_only(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            export = root / 'export'
            initial = make_export(export, state_controls())
            values = root / 'state.json'
            values.write_text('{"设备状态N":2}', encoding='utf-8-sig')
            static = run_preview(export, root / 'static')
            runtime = run_preview(export, root / 'runtime', values)

            static_page, = static['all_pages']
            runtime_page, = runtime['all_pages']
            self.assertNotIn('preview_mode', static)
            self.assertNotIn('runtime_visibility', static_page)
            self.assertEqual(static_page['rendered_control_records'], 5)
            self.assertEqual(runtime_page['rendered_control_records'], 1)
            self.assertEqual(Path(static_page['image']).name, '01_States.png')
            self.assertEqual(Path(runtime_page['image']).name, '状态_01_States.png')
            self.assertEqual(Path(runtime['contact_sheet']).name, '状态_全部窗口_公共层合成总览.png')
            self.assertTrue((root / 'runtime/状态预览索引.html').is_file())
            self.assertEqual(runtime['preview_mode'], 'runtime_visibility')
            self.assertFalse(runtime['native_runtime_screenshot'])
            self.assertEqual(runtime['runtime_visibility']['result_counts'], {'hidden': 4, 'visible': 1})
            selected, = [row for row in runtime_page['runtime_visibility'] if row['result'] == 'visible']
            self.assertEqual((selected['control'], selected['control_path']), ('1/State2', [2]))
            self.assertEqual(selected['rules'], [{'expression': '设备状态N=2', 'mode': 0}])
            label_colors = {tuple(reversed(spec['text_color'].to_bytes(3))) for spec in state_controls()}
            with Image.open(static_page['image']) as image:
                colors = {color for _, color in image.crop((40, 52, 306, 126)).getcolors(20000)}
                self.assertIn((0x33, 0x33, 0x33), colors & label_colors)
            with Image.open(runtime_page['image']) as image:
                colors = {color for _, color in image.crop((40, 52, 306, 126)).getcolors(20000)}
                self.assertEqual(colors & label_colors, {(0x17, 0xA1, 0x57)})
            self.assertEqual(hashlib.sha256((export / 'window.bin').read_bytes()).hexdigest(), initial)

    @requires_templates('Pro')
    def test_unknown_child_conditions_are_reported_and_remain_drawn(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            export = root / 'export'
            make_export(export, [dict(type='group', name='Panel', bounds=[30, 40, 280, 180], children=[
                dict(type='label', name='Missing', bounds=[100, 100, 6000, 3000], text='Missing', visible_when='未知=1'),
                dict(type='label', name='Ambiguous', bounds=[100, 3100, 6000, 6000], text='Ambiguous', visible_when='Flag AND 1'),
                dict(type='label', name='Hidden', bounds=[100, 6100, 6000, 8900], text='Hidden', visible_when='Flag'),
            ])])
            values = root / 'state.json'
            values.write_text('{"Flag": false}', encoding='utf-8')
            report = run_preview(export, root / 'runtime', values)
            page, = report['all_pages']
            self.assertEqual(report['read_errors'], [])
            self.assertEqual(page['rendered_control_records'], 3)  # Group and two unresolved children.
            missing, unknown, hidden = page['runtime_visibility']
            self.assertEqual((missing['control_path'], missing['reason'], missing['variable']),
                             ([0, 0], 'missing_variable', '未知'))
            self.assertEqual((unknown['control_path'], unknown['reason']), ([0, 1], 'unsupported_expression'))
            self.assertEqual((hidden['control_path'], hidden['result']), ([0, 2], 'hidden'))

    @requires_templates('Pro')
    def test_batch_reuses_export_and_names_duplicate_stems_by_position(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            export = root / 'export'
            make_export(export, state_controls())
            states = []
            for n in (1, 4):
                folder = root / f'input-{n}'
                folder.mkdir()
                values = folder / 'state.json'
                values.write_text(json.dumps({'设备状态N': n}), encoding='utf-8')
                states.append(values)
            output = root / 'batch'
            with patch.object(preview, 'Project', wraps=preview.Project) as make_project:
                batch = run_preview(export, output, *states)
            make_project.assert_called_once()
            self.assertEqual(batch['preview_mode'], 'runtime_visibility_batch')
            self.assertEqual(batch['state_count'], 2)
            self.assertEqual([item['directory'] for item in batch['states']], ['001_state', '002_state'])
            for n, item in zip((1, 4), batch['states'], strict=True):
                report = json.loads((output / item['report']).read_text(encoding='utf-8'))
                page, = report['all_pages']
                active, = [row['control'] for row in page['runtime_visibility'] if row['result'] == 'visible']
                self.assertEqual(active, f'1/State{n}')
                self.assertTrue(Path(page['image']).is_file())
                self.assertTrue((output / item['gallery']).is_file())

    def test_invalid_batch_state_is_reported_before_any_outputs(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            valid, invalid = root / 'state-a.json', root / 'state-b.json'
            valid.write_text('{"Ready":true}', encoding='utf-8')
            invalid.write_text('[]', encoding='utf-8')
            stderr = io.StringIO()
            with redirect_stderr(stderr), self.assertRaises(SystemExit) as failure:
                preview.main(['--export-dir', str(root / 'export'), '--output', str(root / 'out'),
                              '--runtime-values', str(valid), '--runtime-values', str(invalid)])
            self.assertEqual(failure.exception.code, 2)
            self.assertIn(invalid.name, stderr.getvalue())
            self.assertFalse((root / 'out').exists())

    def test_evaluation_modes_and_limits(self):
        def check(expression, mode=0, **states):
            return visibility_result([dict(class_name='CAniVisible', expression=expression, mode=mode)], states)

        self.assertEqual(check('(( 状态 <= Target ))', 状态=-0.5, Target=-0.25)['result'], 'visible')
        self.assertEqual(check('状态<>0', 1, 状态=True)['result'], 'hidden')
        self.assertEqual(check('0.0', 1)['result'], 'visible')
        self.assertEqual(check('Flag', Flag='quoted')['reason'], 'unsupported_variable_value')
        self.assertEqual(check('Outside', 7)['reason'], 'unsupported_visibility_mode')
        self.assertEqual(check('Flag[1]')['reason'], 'unsupported_expression')
        rule = dict(class_name='CAniVisible', expression='Flag', mode=0)
        self.assertEqual(visibility_result([rule, rule], {'Flag': True})['reason'], 'multiple_visibility_animations')
        self.assertIsNone(visibility_result([dict(class_name='CAniOutput')], {}))

    def test_invalid_numbers_and_duplicate_state_names_cannot_match_zero(self):
        with self.assertRaisesRegex(ValueError, '变量名重复'):
            parse_runtime_values('{"Ready":1,"Ready":0}')
        rule = dict(class_name='CAniVisible', expression='Ready=0', mode=0)
        values = parse_runtime_values('{"Ready":1e-400}')
        result = visibility_result([rule], values)
        self.assertEqual((result['result'], result['reason']), ('unresolved', 'unsupported_variable_value'))
        result = visibility_result([{**rule, 'expression': '1e-400'}], {})
        self.assertEqual((result['result'], result['reason']), ('unresolved', 'unsupported_number'))

    def test_parentheses_only_unwrap_when_they_enclose_the_whole_condition(self):
        compound = '(A=1) And (B=2)'
        wrapped_compound = f'( {compound} )'
        single = '( ( A=1 ) )'
        unbalanced = '( A=1 ))'
        self.assertEqual(unwrap_outer_parentheses(compound), compound)
        self.assertEqual(unwrap_outer_parentheses(wrapped_compound), compound)
        self.assertEqual(unwrap_outer_parentheses(single), 'A=1')
        self.assertEqual(unwrap_outer_parentheses(unbalanced), unbalanced)

        values = {'A': 1, 'B': 2}
        for expression in (compound, wrapped_compound, unbalanced):
            with self.subTest(expression=expression):
                result = visibility_result([dict(class_name='CAniVisible', expression=expression, mode=0)], values)
                self.assertEqual((result['result'], result['reason']), ('unresolved', 'unsupported_expression'))
                self.assertEqual(result['rules'][0]['expression'], expression)
        result = visibility_result([dict(class_name='CAniVisible', expression=single, mode=0)], values)
        self.assertEqual(result['result'], 'visible')


if __name__ == '__main__':
    unittest.main()
