"""Stu native command routing against program-owned queue responses."""

from argparse import Namespace
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import stu_native_client as stu


class SubmissionError(ValueError):
    pass


class QueueTimeout(TimeoutError):
    def __init__(self, state):
        super().__init__('Outcome unknown')
        self.state = state


class StuNativeClientTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.project = self.root / '审核.MCS'
        self.project.touch()
        self.editor = self.root / 'Program/McgsSetStu.exe'
        self.scope = self.root / 'engine.scope.json'
        self.connection_file = self.root / 'connection.json'
        self.descriptor = {
            'status': 'connected', 'scope_config': str(self.scope), 'scope_sha256': 'a' * 64,
            'active_engine': {'engine_scope_sha256': 'a' * 64, 'sha256': 'b' * 64, 'bootstrap_scope_sha256': 'c' * 64},
            'target': {'editor': str(self.editor), 'pid': 17, 'ui_thread': 34, 'creation_filetime': 1234567890},
        }
        self.connection = self.read_connection()
        self.layout = SimpleNamespace(runtime_root=self.root)
        self.queue = Mock()
        self.queue.load_client.return_value = SimpleNamespace(SubmissionError=SubmissionError, QueueTimeout=QueueTimeout)

    def read_connection(self):
        self.connection_file.write_text(json.dumps(self.descriptor), encoding='utf-8')
        return stu.Connection.read(self.connection_file)

    def receipt(self, operation, **fields):
        return {
            'ok': True, 'op': operation, 'engine_family': 'McgsStu', 'project_path': str(self.project),
            'application_project_path': str(self.project), 'process_id': 17, 'thread_id': 34,
            'creation_filetime': 1234567890, 'engineering_delivery_scope_sha256': 'a' * 64,
            'bridge_bootstrap_scope_sha256': 'c' * 64, 'engine_sha256': 'b' * 64, 'read_only': True,
            'request_id': 'stu-request', 'queue_request_sha256': 'd' * 64, **fields,
        }

    def execute(self, operation, **fields):
        args = {'command': operation, 'project': self.project, 'out': None, 'id': 'stu-request', 'timeout': 9, **fields}
        return stu.execute(Namespace(**args), self.connection, self.layout, self.queue)

    def batch_spec(self, *changes):
        options = {'page_id': 2, 'page': '显示页', 'changes': list(changes)}
        path = self.root / 'changes.json'
        path.write_text(json.dumps(options, ensure_ascii=False), encoding='utf-8')
        return path, options

    def page_spec(self, options):
        spec = self.root / 'page-change.json'
        spec.write_text(json.dumps(options, ensure_ascii=False), encoding='utf-8')
        return spec

    def label(self, caption='确认', primary='确认', color=0x121314, **after):
        return {'control_name': '状态文字', 'native_type_id': 39,
                'before': {'caption': caption, 'caption_primary': primary, 'text_color_bgr': color}, 'after': after}

    def geometry(self, path=None, before=None, after=None, native_type=0x5008):
        return {'control_name': '控件41', 'native_type_id': native_type,
                'top_level_path': [28] if path is None else path,
                'before': {'rect': [219, 262, 297, 282] if before is None else before},
                'after': {'rect': [230, 262, 308, 282] if after is None else after}}

    def lifecycle_receipt(self, operation):
        closed = operation == stu.lifecycle.CLOSE
        action = 'close' if closed else 'open'
        confirm = 'close_confirmed_empty' if closed else 'open_confirmed_same_project'
        return self.receipt(operation, expected_project=str(self.project), read_only=False,
                            project_path=None if closed else str(self.project),
                            application_project_path=None if closed else str(self.project),
                            lifecycle_state='closed' if closed else 'open',
                            state_after={'roots_agree': True, 'current_root_present': not closed,
                                         'canonical_root_present': not closed, 'open_in_progress': False,
                                         'verified_same_project': not closed},
                            **{action + '_entered': True, action + '_returned': True, confirm: True})

    def lifecycle_queue(self):
        committed = {}
        reserved = self.root / 'client-submissions'
        reserved.mkdir()
        self.queue.load_client.return_value.RESERVED = set()
        self.queue.owned_file.side_effect = lambda path, exists=True: Path(path)
        self.queue.request_bytes.side_effect = lambda request, identifier, **kwargs: json.dumps(
            [identifier, request], sort_keys=True).encode()

        def write(path, value):
            path.parent.mkdir(exist_ok=True)
            with path.open('x', encoding='utf-8') as record:
                json.dump(value, record)

        self.queue.write_new.side_effect = write
        self.queue.read_json.side_effect = lambda path: (json.loads(path.read_text(encoding='utf-8')), None)
        self.queue.read_existing_result.side_effect = lambda identifier, digest: (
            {'ok': True, 'result': committed[identifier]} if identifier in committed
            else {'ok': False, 'status': 'no_correlated_response_yet'})

        def submit(request, identifier, timeout):
            (reserved / (identifier + '.json')).touch(exist_ok=False)
            outcome = self.lifecycle_receipt(request['op'])
            committed[identifier] = outcome
            return outcome

        self.queue.submit.side_effect = submit
        return committed, reserved, submit

    def test_project_reopen_uses_separate_correlated_stages(self):
        self.lifecycle_queue()
        result = self.execute(stu.lifecycle.REOPEN)
        self.assertTrue(result['ok'])
        self.assertEqual(result['status'], 'same_project_reopened')
        self.assertEqual([call.args[1] for call in self.queue.submit.call_args_list],
                         ['stu-request-close', 'stu-request-open'])
        close, opened = [call.args[0] for call in self.queue.submit.call_args_list]
        self.assertIs(close['verify_reopen'], True)
        self.assertNotIn('verify_reopen', opened)
        self.assertEqual(close['expected_engine_sha256'], opened['expected_engine_sha256'])
        read = self.execute(stu.lifecycle.READ_REOPEN, continue_open=False)
        self.assertTrue(read['ok'])
        self.assertEqual(self.queue.submit.call_count, 2)

    def test_project_reopen_close_timeout_is_observed_before_any_open(self):
        committed, reserved, send = self.lifecycle_queue()

        def delayed_close(request, identifier, timeout):
            if request['op'] == stu.lifecycle.CLOSE:
                (reserved / (identifier + '.json')).touch(exist_ok=False)
                raise QueueTimeout({'request_id': identifier})
            return send(request, identifier, timeout)

        self.queue.submit.side_effect = delayed_close
        first = self.execute(stu.lifecycle.REOPEN)
        self.assertEqual(first['status'], 'close_not_confirmed')
        blocked = self.execute(stu.lifecycle.READ_REOPEN, continue_open=True)
        self.assertEqual(blocked['status'], 'close_not_confirmed')
        self.assertEqual(self.queue.submit.call_count, 1)
        committed['stu-request-close'] = self.lifecycle_receipt(stu.lifecycle.CLOSE)
        seen = self.execute(stu.lifecycle.READ_REOPEN, continue_open=False)
        self.assertEqual(seen['open']['status'], 'not_submitted')
        resumed = self.execute(stu.lifecycle.READ_REOPEN, continue_open=True)
        self.assertEqual(resumed['status'], 'same_project_reopened')
        self.assertEqual([call.args[0]['op'] for call in self.queue.submit.call_args_list],
                         [stu.lifecycle.CLOSE, stu.lifecycle.OPEN])

    def test_project_reopen_does_not_resubmit_an_open_after_timeout(self):
        committed, reserved, send = self.lifecycle_queue()

        def delayed_open(request, identifier, timeout):
            if request['op'] == stu.lifecycle.OPEN:
                (reserved / (identifier + '.json')).touch(exist_ok=False)
                raise QueueTimeout({'request_id': identifier})
            return send(request, identifier, timeout)

        self.queue.submit.side_effect = delayed_open
        first = self.execute(stu.lifecycle.REOPEN)
        self.assertEqual(first['status'], 'open_not_confirmed')
        pending = self.execute(stu.lifecycle.READ_REOPEN, continue_open=True)
        self.assertEqual(pending['open']['status'], 'no_correlated_response_yet')
        self.assertEqual(self.queue.submit.call_count, 2)
        committed['stu-request-open'] = self.lifecycle_receipt(stu.lifecycle.OPEN)
        finished = self.execute(stu.lifecycle.READ_REOPEN, continue_open=True)
        self.assertTrue(finished['ok'])
        self.assertEqual(self.queue.submit.call_count, 2)

    def test_rejects_pro_and_wrong_selected_scope(self):
        self.descriptor['target']['editor'] = str(self.editor.with_name('McgsSetPro.exe'))
        with self.assertRaisesRegex(ValueError, 'McgsSetStu'):
            self.read_connection()
        self.descriptor['target']['editor'] = str(self.editor)
        self.descriptor['active_engine']['engine_scope_sha256'] = 'c' * 64
        with self.assertRaisesRegex(ValueError, 'different scope'):
            self.read_connection()

    def test_bind_supplies_a_text_path_to_the_shared_scope_parser(self):
        layout = SimpleNamespace(editor_executable=self.editor)
        configure = Mock(return_value=layout)
        queue = SimpleNamespace()
        with patch.dict(sys.modules, {'native_delivery_config': SimpleNamespace(configure=configure),
                                       'edit_batch_client': queue}):
            self.assertEqual(stu.bind(self.connection), (layout, queue))
        configure.assert_called_once_with(str(self.scope), 'a' * 64)

    def test_control_catalog_submits_exact_family_and_page_once(self):
        receipt = self.receipt('control-catalog')
        self.queue.submit.return_value = receipt
        self.assertEqual(self.execute('control-catalog', page_id=0, page='显示页'), receipt)
        self.queue.submit.assert_called_once_with({
            'op': 'control-catalog', 'expected_project': str(self.project), 'expected_engine_family': 'McgsStu',
            'expected_process_id': 17, 'expected_ui_thread_id': 34, 'expected_creation_filetime': 1234567890,
            'options': {'page_id': 0, 'page': '显示页'},
        }, 'stu-request', 9)

    def test_view_activation_checks_native_page_identity_and_active_flag(self):
        view = {'page_id': 2, 'page': '显示页', 'exact_page_is_active': True, 'opened_new_view': False}
        self.queue.submit.return_value = self.receipt('page-view-open', page_view=view)
        self.assertEqual(stu.exit_status(self.execute('page-view-open', page_id=2, page='显示页')), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], {'page_id': 2, 'page': '显示页'})
        self.queue.submit.assert_called_once()
        self.assertEqual(stu.exit_status(self.receipt('page-view-open', page_view=dict(view, exact_page_is_active=False))), 2)
        result = self.execute('page-view-open', page_id=3, page='显示页')
        self.assertEqual(result['mismatches'], ['page_view'])

    def test_label_batch_submits_one_options_body_and_reports_saves_separately(self):
        spec, options = self.batch_spec(self.label(caption='前值', primary='前值', text_color_bgr=0x112233))
        self.queue.submit.return_value = self.receipt('label-properties-batch', read_only=False, write_attempted=True,
            completed_count=1, view_refresh_verified=True, page_save_verified=True, root_save_verified=False)
        result = self.execute('label-properties-batch', spec=spec)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.queue.submit.assert_called_once()
        self.assertTrue(result['write_attempted'])
        self.assertTrue(result['page_save_verified'])
        self.assertFalse(result['root_save_verified'])
        self.assertEqual(stu.exit_status(result), 2)
        self.assertEqual(stu.exit_status(dict(result, root_save_verified=True)), 0)

    def test_stock_trigger_ids_can_repeat_across_verified_distinct_owners(self):
        raw_system_id = 1246576928
        records = [
            {'trigger_id': raw_system_id, 'block_id': i, 'block_name': name, 'native_type': i,
             'native_class': kind, 'note': '', 'raw_common_fields': [0, 0, 0]}
            for i, (name, kind) in enumerate((('启动策略', 'CTriggerStart'), ('退出策略', 'CTriggerEnd')))
        ]
        native = self.receipt(stu.TRIGGER_CATALOG_COMMAND, triggers=records, trigger_count=2,
                              unavailable=[], all_requested_features_available=True)
        self.queue.submit.return_value = native
        self.assertEqual(stu.exit_status(self.execute(stu.TRIGGER_CATALOG_COMMAND)), 0)
        self.queue.submit.return_value = dict(native, triggers=[records[0], dict(records[1], block_id=0)])
        self.assertFalse(self.execute(stu.TRIGGER_CATALOG_COMMAND)['ok'])

    def test_label_batch_guards_both_original_captions_and_the_color_word(self):
        inconsistent = self.label(caption='编辑器值', primary='主语言值')
        inconsistent['after'] = {'caption': '新的值'}
        high_byte_change = self.label(color=-1, text_color_bgr=0x112233)
        duplicate = self.label(text_color_bgr=0x112233)
        for changes in ((inconsistent,), (high_byte_change,), (duplicate, duplicate)):
            with self.subTest(changes=changes):
                spec, _ = self.batch_spec(*changes)
                with self.assertRaises(ValueError):
                    self.execute('label-properties-batch', spec=spec)
        self.queue.submit.assert_not_called()

    def test_no_change_uses_no_save_and_preserves_the_original_full_color(self):
        change = self.label(color=-1)
        change['after'] = {'caption': '确认'}
        spec, options = self.batch_spec(change)
        self.queue.submit.return_value = self.receipt('label-properties-batch', status='no_changes', read_only=True,
            write_attempted=False, completed_count=0, view_refresh_verified=False, page_save_verified=False,
            root_save_verified=False)
        result = self.execute('label-properties-batch', spec=spec)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.assertFalse(result['write_attempted'])
        self.assertEqual(stu.exit_status(result), 0)

    def test_geometry_batch_sends_native_paths_and_exact_rectangles_once(self):
        changes = (self.geometry(), self.geometry(path=[16], before=[-12, -8, 2, 3], after=[-9, -8, 5, 3],
                                                  native_type=0x5025))
        spec, options = self.batch_spec(*changes)
        actual = [self.geometry_result(row) for row in changes]
        self.queue.submit.return_value = self.geometry_receipt(actual)
        result = self.execute('control-geometry-batch', spec=spec)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.queue.submit.assert_called_once()
        self.assertEqual(result['changes'], actual)
        self.assertEqual(stu.exit_status(result), 0)

    def geometry_result(self, entry, **fields):
        return {**{key: entry[key] for key in ('top_level_path', 'control_name', 'native_type_id', 'before')},
                'native_class': stu.NATIVE_CONTROL_RTTI[entry['native_type_id']], 'actual': entry['after'], **fields}

    def geometry_receipt(self, rows):
        return self.receipt(stu.GEOMETRY_COMMAND, status='applied_and_saved', read_only=False,
            write_attempted=True, native_result_may_be_partial=False, completed_count=len(rows),
            page_view={'page_id': 2, 'page': '显示页', 'exact_page_is_active': True},
            view_refresh_verified=True, page_save_verified=True, root_save_verified=True, changes=rows)

    def test_geometry_preserves_directed_line_endpoints_and_static_shape_style(self):
        line = self.geometry(native_type=0x5002, before=[20, 10, 20, 60], after=[65, 60, 30, 60])
        rect = self.geometry(path=[29], native_type=0x5004, after=[30, 60, 100, 91])
        spec, _ = self.batch_spec(line, rect)
        actual = [self.geometry_result(entry, original_style_preserved=True) for entry in (line, rect)]
        self.queue.submit.return_value = self.geometry_receipt(actual)
        result = self.execute(stu.GEOMETRY_COMMAND, spec=spec)
        self.assertEqual(stu.exit_status(result), 0)
        for wrong in (dict(actual[0], actual={'rect': [30, 60, 65, 60]}),
                      dict(actual[0], original_style_preserved=False), dict(actual[0], top_level_path=[49])):
            self.queue.submit.return_value = self.geometry_receipt([wrong, actual[1]])
            failure = self.execute(stu.GEOMETRY_COMMAND, spec=spec)
            self.assertEqual(failure['mismatches'], ['geometry_changes'])
            self.assertEqual(failure['native_receipt']['changes'][0], wrong)

    def test_geometry_rejects_nested_paths_and_unrepresentable_rectangles(self):
        for changes in ((self.geometry(path=[57, 3]),), (self.geometry(path=[False]),),
                        (self.geometry(), self.geometry()), (self.geometry(after=[1, 2, 1, 3]),),
                        (self.geometry(after=[-0x80000000, 2, 3, 4]),), (self.geometry(before=[0, 1, 2, 0x80000000]),)):
            with self.subTest(changes=changes):
                spec, _ = self.batch_spec(*changes)
                with self.assertRaises(ValueError):
                    self.execute('control-geometry-batch', spec=spec)
        self.queue.submit.assert_not_called()

    def test_geometry_saved_and_partial_results_stay_distinct(self):
        spec, _ = self.batch_spec(self.geometry())
        partial = {'ok': False, 'operation_phase': 'root-save', 'write_attempted': True,
                   'native_result_may_be_partial': True, 'view_refresh_verified': True, 'page_save_verified': True,
                   'root_save_verified': False, 'changes': [{'top_level_path': [28], 'actual': {'rect': [230, 262, 308, 282]}}]}
        self.queue.submit.return_value = partial
        result = self.execute('control-geometry-batch', spec=spec)
        self.assertEqual(result, partial)
        self.assertEqual(stu.exit_status(result), 1)
        self.queue.submit.assert_called_once()

    def clone_receipt(self, changes):
        cloned = []
        for offset, source in enumerate(changes):
            row = {key: source[key] for key in ('control_name', 'native_type_id', 'top_level_path', 'before')}
            row['actual'] = {'control_name': f'原厂名称{offset}', 'native_type_id': source['native_type_id'],
                             'native_class': '.?AVCDrawLabel@@', 'top_level_path': [61 + offset],
                             'rect': source['after']['rect'], 'original_payload_preserved': True}
            cloned.append(row)
        view = {'page_id': 2, 'page': '显示页', 'exact_page_is_active': True}
        return self.receipt(stu.CLONE_COMMAND, status='applied_and_saved', read_only=False, write_attempted=True,
                            changes=cloned, completed_count=len(cloned), page_view=view, view_refresh_verified=True,
                            page_save_verified=True, root_save_verified=True)

    def test_clone_submits_repeated_source_and_identical_target_rectangles_once(self):
        source = self.geometry()
        spec, options = self.batch_spec(source, deepcopy(source))
        self.queue.submit.return_value = self.clone_receipt(options['changes'])
        result = self.execute(stu.CLONE_COMMAND, spec=spec)
        self.queue.submit.assert_called_once()
        body = self.queue.submit.call_args.args[0]
        self.assertEqual(body['op'], stu.CLONE_COMMAND)
        self.assertEqual(body['options'], options)
        self.assertEqual([row['actual']['top_level_path'] for row in result['changes']], [[61], [62]])
        self.assertEqual(stu.exit_status(result), 0)

    def test_clone_accepts_only_a_native_top_level_source_and_rectangle_target(self):
        custom_name = self.geometry()
        custom_name['after']['control_name'] = '不能指定复制名称'
        for source in (custom_name, self.geometry(path=[9, 0]), self.geometry(after=[0, 0, 0, 1])):
            with self.subTest(source=source):
                spec, _ = self.batch_spec(source)
                with self.assertRaises(ValueError):
                    self.execute(stu.CLONE_COMMAND, spec=spec)
        self.queue.submit.assert_not_called()

    def test_clone_checks_exact_requested_target_and_original_append_identity(self):
        spec, options = self.batch_spec(self.geometry(), self.geometry(path=[16]))
        receipt = self.clone_receipt(options['changes'])
        cases = (
            ('top_level_path', [61]),
            ('control_name', '原厂名称0'),
            ('native_type_id', 0x5025),
            ('native_class', '.?AVCDrawEdit@@'),
            ('rect', [230, 262, 309, 282]),
            ('original_payload_preserved', False),
        )
        for key, value in cases:
            with self.subTest(key=key):
                changed = deepcopy(receipt)
                changed['changes'][1]['actual'][key] = value
                self.queue.submit.return_value = changed
                result = self.execute(stu.CLONE_COMMAND, spec=spec)
                self.assertFalse(result['ok'])
                self.assertEqual(result['mismatches'], ['clone_changes'])
                self.assertEqual(result['native_receipt'], changed)
                self.assertFalse(result['automatic_retry'])
        changed = deepcopy(receipt)
        changed['page_view']['page_id'] = 1
        self.queue.submit.return_value = changed
        self.assertEqual(self.execute(stu.CLONE_COMMAND, spec=spec)['mismatches'], ['page_view'])
        self.assertEqual(self.queue.submit.call_count, len(cases) + 1)

    def test_clone_activation_refresh_and_both_saves_are_independent(self):
        source = self.geometry()
        receipt = self.clone_receipt([source])
        self.assertEqual(stu.exit_status(receipt), 0)
        receipt['page_view']['exact_page_is_active'] = False
        self.assertEqual(stu.exit_status(receipt), 2)
        receipt['page_view']['exact_page_is_active'] = True
        for flag in ('view_refresh_verified', 'page_save_verified', 'root_save_verified'):
            with self.subTest(flag=flag):
                self.assertEqual(stu.exit_status(dict(receipt, **{flag: False})), 2)
        self.assertEqual(stu.exit_status(dict(receipt, completed_count=0, status='no_changes')), 2)

    def test_clone_timeout_and_partial_outcome_reuse_original_request_without_replay(self):
        source = self.geometry()
        spec, _ = self.batch_spec(source)
        state = {'request_id': 'stu-request', 'queue_request_sha256': 'd' * 64, 'automatic_retry': False}
        self.queue.submit.side_effect = QueueTimeout(state)
        initial = self.execute(stu.CLONE_COMMAND, spec=spec)
        self.assertEqual(initial['transport_state'], state)
        partial = self.clone_receipt([source, source])
        partial.update(ok=False, native_result_may_be_partial=True, completed_count=1,
                       view_refresh_verified=False, page_save_verified=False, root_save_verified=False)
        partial['changes'][1]['actual'] = None
        self.queue.read_existing_result.return_value = {'ok': True, 'status': 'correlated_response_observed',
                                                        'result': partial}
        seen = self.execute('request-result', request_sha256='d' * 64)
        self.assertEqual(seen['result'], partial)
        self.assertEqual(stu.exit_status(seen), 1)
        self.queue.submit.assert_called_once()
        self.queue.read_existing_result.assert_called_once_with('stu-request', 'd' * 64)

    def creation_sources(self):
        return (
            {'native_type_id': 0x5008, 'after': {'rect': [12, 10, 65, 36]}},
            {'native_type_id': 0x5025, 'after': {'rect': [30, 40, 105, 56]}},
            {'native_type_id': 0x5027, 'after': {'rect': [30, 65, 104, 95]}},
        )

    def creation_receipt(self, changes):
        result = []
        for offset, requested in enumerate(changes):
            native_type = requested['native_type_id']
            result.append({'native_type_id': native_type, 'phase': 'verified',
                           'actual': {'control_name': f'控件{offset + 200}', 'top_level_path': [12 + offset],
                                      'native_type_id': native_type, 'native_class': stu.NATIVE_CONTROL_RTTI[native_type],
                                      'rect': requested['after']['rect'], 'original_defaults_preserved': True}})
        view = {'page_id': 2, 'page': '显示页', 'exact_page_is_active': True}
        return self.receipt(stu.CREATE_COMMAND, status='applied_and_saved', read_only=False, write_attempted=True,
                            changes=result, completed_count=len(result), page_view=view, view_refresh_verified=True,
                            page_save_verified=True, root_save_verified=True)

    def test_native_creation_submits_three_native_types_and_repeated_targets_once(self):
        choices = self.creation_sources()
        spec, options = self.batch_spec(*choices, deepcopy(choices[0]))
        self.queue.submit.return_value = self.creation_receipt(options['changes'])
        result = self.execute(stu.CREATE_COMMAND, spec=spec)
        self.queue.submit.assert_called_once()
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.assertEqual([row['actual']['top_level_path'] for row in result['changes']], [[12], [13], [14], [15]])
        self.assertTrue(all(row['actual']['original_defaults_preserved'] for row in result['changes']))
        self.assertEqual(stu.exit_status(result), 0)

    def test_native_creation_checks_type_and_rectangle_without_accepting_initial_values(self):
        source = self.creation_sources()[0]
        for change in (dict(source, native_type_id=True), dict(source, native_type_id=0x5009),
                       dict(source, before={'rect': [0, 0, 0, 0]}),
                       dict(source, after={'rect': [2, 4, 6, 8], 'caption': 'override'}),
                       dict(source, after={'rect': [-0x80000000, 0, 1, 1]})):
            with self.subTest(change=change):
                spec, _ = self.batch_spec(change)
                with self.assertRaises(ValueError):
                    self.execute(stu.CREATE_COMMAND, spec=spec)
        self.queue.submit.assert_not_called()

    def test_native_creation_preserves_ordered_horizontal_and_vertical_line_endpoints(self):
        line = 0x5002
        choices = (
            {'native_type_id': line, 'after': {'rect': [180, 110, 60, 110]}},
            {'native_type_id': line, 'after': {'rect': [100, 170, 100, 30]}},
            {'native_type_id': 0x5004, 'after': {'rect': [20, 20, 80, 60]}},
        )
        spec, options = self.batch_spec(*choices)
        good = self.creation_receipt(options['changes'])
        self.queue.submit.return_value = good
        result = self.execute(stu.CREATE_COMMAND, spec=spec)
        self.assertEqual(stu.exit_status(result), 0)
        reversed_response = deepcopy(good)
        reversed_response['changes'][0]['actual']['rect'] = [60, 110, 180, 110]
        self.queue.submit.return_value = reversed_response
        self.assertEqual(self.execute(stu.CREATE_COMMAND, spec=spec)['mismatches'], ['creation_changes'])
        for invalid in ([10, 10, 10, 10], [-0x80000000, 0, 0, 0]):
            bad_spec, _ = self.batch_spec({'native_type_id': line, 'after': {'rect': invalid}})
            with self.assertRaisesRegex(ValueError, 'distinct ordered endpoints'):
                self.execute(stu.CREATE_COMMAND, spec=bad_spec)

    def test_native_creation_receipt_requires_original_defaults_and_exact_append(self):
        choices = self.creation_sources()
        spec, _ = self.batch_spec(*choices)
        receipt = self.creation_receipt(choices)
        invalid = (
            ('original_defaults_preserved', False),
            ('rect', [30, 40, 105, 57]),
            ('top_level_path', [12]),
            ('control_name', '控件200'),
            ('native_class', '.?AVCDrawLabel@@'),
        )
        for key, value in invalid:
            with self.subTest(key=key):
                changed = deepcopy(receipt)
                changed['changes'][1]['actual'][key] = value
                self.queue.submit.return_value = changed
                result = self.execute(stu.CREATE_COMMAND, spec=spec)
                self.assertEqual(result['mismatches'], ['creation_changes'])
                self.assertEqual(result['native_receipt'], changed)
                self.assertFalse(result['automatic_retry'])
        wrong_page = deepcopy(receipt)
        wrong_page['page_view']['page'] = '另一个页面'
        self.queue.submit.return_value = wrong_page
        self.assertEqual(self.execute(stu.CREATE_COMMAND, spec=spec)['mismatches'], ['page_view'])

    def test_native_creation_timeout_preserves_partial_results_and_save_flags(self):
        choices = self.creation_sources()
        spec, _ = self.batch_spec(*choices)
        state = {'request_id': 'stu-request', 'queue_request_sha256': 'd' * 64, 'automatic_retry': False}
        self.queue.submit.side_effect = QueueTimeout(state)
        initial = self.execute(stu.CREATE_COMMAND, spec=spec)
        self.assertEqual(initial['transport_state'], state)
        receipt = self.creation_receipt(choices)
        for flag in ('view_refresh_verified', 'page_save_verified', 'root_save_verified'):
            self.assertEqual(stu.exit_status(dict(receipt, **{flag: False})), 2)
        inactive = dict(receipt['page_view'], exact_page_is_active=False)
        self.assertEqual(stu.exit_status(dict(receipt, page_view=inactive)), 2)
        partial = dict(receipt, ok=False, native_result_may_be_partial=True, completed_count=1,
                       view_refresh_verified=False, page_save_verified=False, root_save_verified=False)
        for row in partial['changes'][1:]:
            row['actual'] = None
        self.queue.read_existing_result.return_value = {'ok': True, 'status': 'correlated_response_observed',
                                                        'result': partial}
        seen = self.execute('request-result', request_sha256='d' * 64)
        self.assertEqual(seen['result'], partial)
        self.assertEqual(stu.exit_status(seen), 1)
        self.queue.submit.assert_called_once()
        self.queue.read_existing_result.assert_called_once_with('stu-request', 'd' * 64)

    def created_page_receipt(self, operation, **fields):
        outcome = dict(status='applied_and_saved', read_only=False, write_attempted=True,
                       new_page_id=37, new_page_name='原厂新页', page_count=5, top_level_control_count=0,
                       native_saved=True, page_save_verified=True, native_page_save_called=False,
                       root_save_verified=True, post_save_page_readback_verified=True,
                       original_active_view_preserved=True, completed_count=1)
        if operation == stu.PAGE_COPY_COMMAND:
            outcome.update(source_page_id=2, source_page_name='原完整页名称', top_level_control_count=3,
                           copy_mode='native-page-archive')
        return self.receipt(operation, **(outcome | fields))

    def test_native_page_create_submits_exact_count_and_reports_only_actual_page_save(self):
        options = {'page_name': '原厂新页', 'expected_page_count': 4}
        native = self.created_page_receipt(stu.PAGE_CREATE_COMMAND)
        self.queue.submit.return_value = native
        result = self.execute(stu.PAGE_CREATE_COMMAND, spec=self.page_spec(options))
        self.assertEqual(result, native)
        self.assertTrue(result['page_save_verified'])
        self.assertFalse(result['native_page_save_called'])
        self.assertEqual(stu.exit_status(result), 0)
        self.queue.submit.assert_called_once()
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.assertEqual(self.queue.submit.call_args.args[0]['expected_project'], str(self.project))

    def test_native_page_copy_checks_source_and_distinct_new_page(self):
        options = {'page_name': '原厂新页', 'expected_page_count': 4,
                   'source_page_id': 2, 'source_page_name': '原完整页名称'}
        spec = self.page_spec(options)
        original = self.created_page_receipt(stu.PAGE_COPY_COMMAND)
        self.queue.submit.return_value = original
        self.assertEqual(stu.exit_status(self.execute(stu.PAGE_COPY_COMMAND, spec=spec)), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        invalid = ({'source_page_id': 3}, {'source_page_name': '同 ID 其它源'},
                   {'new_page_id': 2}, {'new_page_name': '自动替换了新页'}, {'page_count': 6},
                   {'copy_mode': 'other'}, {'top_level_control_count': False})
        for mismatch in invalid:
            with self.subTest(mismatch=mismatch):
                native = dict(original, **mismatch)
                self.queue.submit.return_value = native
                failure = self.execute(stu.PAGE_COPY_COMMAND, spec=spec)
                self.assertEqual(failure['mismatches'], ['created_page'])
                self.assertEqual(failure['native_receipt'], native)
                self.assertFalse(failure['automatic_retry'])

    def test_native_page_create_and_copy_reject_ambiguous_specs_before_submission(self):
        create = {'page_name': '新页', 'expected_page_count': 4}
        copy_page = dict(create, source_page_id=2, source_page_name='完整源页名')
        for operation, options in (
                (stu.PAGE_CREATE_COMMAND, dict(create, expected_page_count=True)),
                (stu.PAGE_CREATE_COMMAND, dict(create, page_name='')),
                (stu.PAGE_CREATE_COMMAND, dict(create, width=1024)),
                (stu.PAGE_COPY_COMMAND, create),
                (stu.PAGE_COPY_COMMAND, dict(copy_page, source_page_id=-1)),
                (stu.PAGE_COPY_COMMAND, dict(copy_page, source_page_name=''))):
            with self.subTest(operation=operation, options=options):
                with self.assertRaises(ValueError):
                    self.execute(operation, spec=self.page_spec(options))
        self.queue.submit.assert_not_called()

    def test_native_page_creation_timeout_and_unsaved_results_are_not_repeated(self):
        spec = self.page_spec({'page_name': '原厂新页', 'expected_page_count': 4})
        request = {'request_id': 'stu-request', 'queue_request_sha256': 'd' * 64, 'automatic_retry': False}
        self.queue.submit.side_effect = QueueTimeout(request)
        initial = self.execute(stu.PAGE_CREATE_COMMAND, spec=spec)
        self.assertEqual(initial['transport_state'], request)
        native = self.created_page_receipt(stu.PAGE_CREATE_COMMAND)
        for flag in ('native_saved', 'page_save_verified', 'root_save_verified',
                     'post_save_page_readback_verified', 'original_active_view_preserved'):
            self.assertEqual(stu.exit_status(dict(native, **{flag: False})), 2)
        self.assertEqual(stu.exit_status(dict(native, completed_count=True)), 2)
        self.assertEqual(stu.exit_status(dict(native, native_page_save_called=None)), 2)
        self.assertEqual(stu.exit_status(dict(native, top_level_control_count=1)), 2)
        partial = dict(native, ok=False, native_saved=False, page_save_verified=False, root_save_verified=False,
                       native_result_may_be_partial=True)
        self.queue.read_existing_result.return_value = {'ok': True, 'status': 'correlated_response_observed',
                                                        'result': partial}
        seen = self.execute('request-result', request_sha256='d' * 64)
        self.assertEqual(seen['result'], partial)
        self.assertEqual(stu.exit_status(seen), 1)
        self.queue.submit.assert_called_once()
        self.queue.read_existing_result.assert_called_once_with('stu-request', 'd' * 64)

    def test_page_properties_read_reports_logical_dimensions_and_the_full_color_word(self):
        display = {'page_id': 21, 'page': '公共窗口_主页', 'width': 1024, 'height': 600,
                   'background_color_bgr': 0xff123456}
        native = self.receipt(stu.PAGE_PROPERTIES_READ_COMMAND, page_properties=display)
        self.queue.submit.return_value = native
        result = self.execute(stu.PAGE_PROPERTIES_READ_COMMAND, page_id=21, page='公共窗口_主页')
        self.assertEqual(result, native)
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], {'page_id': 21, 'page': '公共窗口_主页'})
        self.assertEqual(self.execute(stu.PAGE_PROPERTIES_READ_COMMAND, page_id=20, page='公共窗口_主页')['mismatches'],
                         ['page_properties'])

    def test_page_background_edit_checks_exact_color_active_view_and_each_save(self):
        options = {'page_id': 21, 'page': '公共窗口_主页', 'before': {'background_color_bgr': 3223857},
                   'after': {'background_color_bgr': 0xf2eee7}}
        spec = self.page_spec(options)
        view = {'page_id': 21, 'page': '公共窗口_主页', 'exact_page_is_active': True}
        before = {'page_id': 21, 'page': '公共窗口_主页', 'width': 1024, 'height': 600, **options['before']}
        native = self.receipt(stu.PAGE_BACKGROUND_EDIT_COMMAND, status='applied_and_saved',
            read_only=False, write_attempted=True, page_view=view, before=before,
            page_properties={**before, **options['after']}, completed_count=1,
            view_refresh_verified=True, page_save_verified=True, root_save_verified=True)
        self.queue.submit.return_value = native
        result = self.execute(stu.PAGE_BACKGROUND_EDIT_COMMAND, spec=spec)
        self.queue.submit.assert_called_once()
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.assertEqual(stu.exit_status(result), 0)
        for flag in ('view_refresh_verified', 'page_save_verified', 'root_save_verified'):
            self.assertEqual(stu.exit_status(dict(result, **{flag: False})), 2)
        self.assertEqual(stu.exit_status(dict(result, page_view=dict(view, exact_page_is_active=False))), 2)
        changed = dict(native, page_properties=dict(native['page_properties'], width=1025))
        self.queue.submit.return_value = changed
        rejection = self.execute(stu.PAGE_BACKGROUND_EDIT_COMMAND, spec=spec)
        self.assertEqual(rejection['mismatches'], ['page_background'])
        self.assertEqual(rejection['native_receipt'], changed)
        self.assertFalse(rejection['automatic_retry'])

    def test_page_background_no_change_stays_read_only_and_nonordinary_colors_are_rejected(self):
        options = {'page_id': 21, 'page': '公共窗口_主页', 'before': {'background_color_bgr': 3223857},
                   'after': {'background_color_bgr': 3223857}}
        display = {'page_id': 21, 'page': '公共窗口_主页', 'width': 1024, 'height': 600, **options['before']}
        self.queue.submit.return_value = self.receipt(stu.PAGE_BACKGROUND_EDIT_COMMAND, status='no_changes',
            write_attempted=False, before=display, page_properties=display, completed_count=0,
            view_refresh_verified=False, page_save_verified=False, root_save_verified=False)
        self.assertEqual(stu.exit_status(self.execute(stu.PAGE_BACKGROUND_EDIT_COMMAND, spec=self.page_spec(options))), 0)
        for after in ({'background_color_bgr': True}, {'background_color_bgr': 0x101ffff}, {'width': 2048}):
            with self.subTest(after=after), self.assertRaises(ValueError):
                self.execute(stu.PAGE_BACKGROUND_EDIT_COMMAND, spec=self.page_spec(dict(options, after=after)))
        self.queue.submit.assert_called_once()

    def test_page_description_uses_current_identity_and_verifies_exact_native_save(self):
        page = {'page_id': 21, 'page': '公共窗口_主页'}
        before = {**page, 'description': '原说明'}
        after = {**page, 'description': '试验\r\n说明'}
        self.queue.submit.return_value = self.receipt(stu.PAGE_DESCRIPTION_READ_COMMAND, page_description=before)
        result = self.execute(stu.PAGE_DESCRIPTION_READ_COMMAND, **page)
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], page)
        native = self.receipt(stu.PAGE_DESCRIPTION_EDIT_COMMAND, status='applied_and_saved',
            read_only=False, write_attempted=True, native_result_may_be_partial=False,
            page_view={**page, 'exact_page_is_active': True}, before=before, page_description=after,
            adjacent_string_preserved=True, completed_count=1,
            view_refresh_verified=True, page_save_verified=True, root_save_verified=True)
        self.queue.submit.return_value = native
        options = {**page, 'before': {'description': before['description']},
                   'after': {'description': after['description']}}
        spec = self.page_spec(options)
        result = self.execute(stu.PAGE_DESCRIPTION_EDIT_COMMAND, spec=spec)
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.assertEqual(stu.exit_status(dict(result, page_save_verified=False)), 2)
        for broken in (dict(native, before=dict(before, description='其他')),
                       dict(native, page_description=dict(after, description='其他')),
                       dict(native, adjacent_string_preserved=False)):
            self.queue.submit.return_value = broken
            failure = self.execute(stu.PAGE_DESCRIPTION_EDIT_COMMAND, spec=spec)
            self.assertEqual(failure['mismatches'], ['page_description'])
            self.assertEqual(failure['native_receipt'], broken)
            self.assertFalse(failure['automatic_retry'])

    def test_page_description_no_op_and_validation(self):
        selection = {'page_id': 21, 'page': '公共窗口_主页'}
        empty = {'description': ''}
        stored = {**selection, **empty}
        options = {**selection, 'before': empty, 'after': empty}
        self.queue.submit.return_value = self.receipt(stu.PAGE_DESCRIPTION_EDIT_COMMAND, status='no_changes',
            write_attempted=False, native_result_may_be_partial=False,
            before=stored, page_description=stored, adjacent_string_preserved=True, completed_count=0,
            view_refresh_verified=False, page_save_verified=False, root_save_verified=False)
        result = self.execute(stu.PAGE_DESCRIPTION_EDIT_COMMAND, spec=self.page_spec(options))
        self.assertEqual(stu.exit_status(result), 0)
        self.assertNotIn('page_view', result)
        for after in ({'description': '\0'}, {'description': '𠀀' * 16385}, {'text': ''}):
            with self.assertRaises(ValueError):
                self.execute(stu.PAGE_DESCRIPTION_EDIT_COMMAND, spec=self.page_spec(dict(options, after=after)))
        self.queue.submit.assert_called_once()

    def data_selector(self):
        return {'name': '十进制输入右上', 'native_id': 16, 'native_type': 2}

    def test_page_rename_checks_registered_paths_and_exact_saved_page(self):
        selection = {'page_id': 44, 'page': '原页面'}
        before = {'target_linker': 'MCGS.用户窗口.原页面', 'status': 0, 'first_reference_linker': ''}
        self.queue.submit.return_value = self.receipt(stu.PAGE_REFERENCE_READ_COMMAND, page_id=44,
                                                     before_reference=before, registered_incoming_edges=[])
        self.assertEqual(stu.exit_status(self.execute(stu.PAGE_REFERENCE_READ_COMMAND, **selection)), 0)
        options = {**selection, 'expected_reference': before, 'after': '新页面'}
        native = self.receipt(stu.PAGE_RENAME_COMMAND, page_id=44, before_reference=before,
            after_reference=dict(before, target_linker='MCGS.用户窗口.新页面'), old_reference_after=before,
            old_name='原页面', new_name='新页面', read_only=False, status='applied_and_saved',
            registered_incoming_edges=[], complete_registered_graph_preserved=True,
            write_attempted=True, native_result_may_be_partial=False, original_active_view_preserved=True,
            root_save_verified=True, page_save_verified=True, saved_page_ids=[44], completed_count=1)
        self.queue.submit.return_value = native
        spec = self.page_spec(options)
        result = self.execute(stu.PAGE_RENAME_COMMAND, spec=spec)
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.assertEqual(stu.exit_status(dict(native, saved_page_ids=[43, 44])), 2)
        self.queue.submit.return_value = dict(native, after_reference=before)
        mismatch = self.execute(stu.PAGE_RENAME_COMMAND, spec=spec)
        self.assertEqual(mismatch['mismatches'], ['registered_reference'])
        self.assertFalse(mismatch['automatic_retry'])

    def test_reference_rename_checks_each_selected_strategy_and_preserves_legacy_contract(self):
        selection = self.data_selector()
        old = {'target_linker': 'MCGS.实时数据库.十进制输入右上', 'status': 1,
               'first_reference_linker': 'MCGS.用户策略.记录窗口'}
        consumer = {'block_id': 10, 'block_name': '记录窗口', 'row_index': 1, 'source_sha256_utf16le': '1' * 64}
        options = {**selection, 'after': '审计变量', 'expected_reference': old, 'expected_consumer': consumer}
        native = self.receipt(stu.DATA_RENAME_COMMAND, record=self.data_record(name='审计变量'),
            before_reference=old, after_reference=dict(old, target_linker='MCGS.实时数据库.审计变量'),
            old_reference_after=dict(old, status=0, first_reference_linker=''), old_name=selection['name'], new_name='审计变量',
            registered_incoming_edges=[{'source': old['first_reference_linker'], 'target': old['target_linker']}],
            complete_registered_graph_preserved=True,
            strategy_consumer={**{key: consumer[key] for key in ('block_id', 'block_name', 'row_index')},
                               'source_before_sha256_utf16le': '1' * 64, 'source_after_sha256_utf16le': '2' * 64},
            status='applied_and_saved', read_only=False, write_attempted=True, native_result_may_be_partial=False,
            root_save_verified=True, data_module_saved=True, project_saved=True, unselected_native_records_verified=True,
            original_active_view_preserved=True, completed_count=1)
        self.queue.submit.return_value = native
        spec = self.page_spec(options)
        self.assertEqual(stu.exit_status(self.execute(stu.DATA_RENAME_COMMAND, spec=spec)), 0)
        self.queue.submit.return_value = dict(native, strategy_consumer=dict(native['strategy_consumer'], row_index=2))
        self.assertEqual(self.execute(stu.DATA_RENAME_COMMAND, spec=spec)['mismatches'], ['registered_reference'])
        self.queue.submit.return_value = dict(native, registered_incoming_edges=[
            *native['registered_incoming_edges'], {'source': '第二个消费者', 'target': old['target_linker']}])
        self.assertEqual(self.execute(stu.DATA_RENAME_COMMAND, spec=spec)['mismatches'], ['registered_reference'])
        with self.assertRaises(ValueError):
            self.execute(stu.DATA_RENAME_COMMAND, spec=self.page_spec(dict(options, expected_reference=dict(old, status=2))))
        with self.assertRaises(ValueError):
            self.execute(stu.DATA_RENAME_COMMAND, spec=self.page_spec(
                {key: value for key, value in options.items() if key != 'expected_consumer'}))

        another = dict(consumer, block_id=11, block_name='第二策略', source_sha256_utf16le='3' * 64)
        options.pop('expected_consumer')
        options.update(expected_reference=dict(old, status=2), expected_consumers=[consumer, another])
        second = 'MCGS.用户策略.第二策略'
        report = dict(native, before_reference=options['expected_reference'],
                      after_reference=dict(native['after_reference'], status=2),
                      registered_incoming_edges=[*native['registered_incoming_edges'],
                                                 {'source': second, 'target': old['target_linker']}],
                      strategy_consumers=[dict(native['strategy_consumer'], source_linker=second,
                                               block_id=11, block_name='第二策略', source_before_sha256_utf16le='3' * 64),
                                          dict(native['strategy_consumer'], source_linker=old['first_reference_linker'])])
        report.pop('strategy_consumer')
        self.queue.submit.return_value = report
        spec = self.page_spec(options)
        self.assertEqual(stu.exit_status(self.execute(stu.DATA_RENAME_COMMAND, spec=spec)), 0)
        self.queue.submit.return_value = dict(report, strategy_consumers=report['strategy_consumers'][:1])
        self.assertEqual(self.execute(stu.DATA_RENAME_COMMAND, spec=spec)['mismatches'], ['registered_reference'])
        with self.assertRaises(ValueError):
            self.execute(stu.DATA_RENAME_COMMAND, spec=self.page_spec(dict(options, expected_consumers=[consumer, consumer])))

    def test_control_reference_rename_binds_the_label_and_checks_zero_edges_and_saves(self):
        selection = {'page_id': 1, 'page': 'AuditMain', 'top_level_path': [1],
                     'control_name': 'AuditTitle', 'native_type_id': 0x5008}
        before = {'target_linker': 'MCGS.用户窗口.AuditMain.AuditTitle', 'status': 0, 'first_reference_linker': ''}
        control = {'name': 'AuditTitle', 'native_type_id': 0x5008, 'top_level_path': [1],
                   'native_class': '.?AVCDrawLabel@@', 'document_owned': True}
        fields = {'page_id': 1, 'page': 'AuditMain', 'before_reference': before,
                  'registered_incoming_edges': [], 'registered_outgoing_edges': []}
        self.queue.submit.return_value = self.receipt(stu.CONTROL_REFERENCE_READ_COMMAND, control=control, **fields)
        self.assertEqual(stu.exit_status(self.execute(stu.CONTROL_REFERENCE_READ_COMMAND, spec=self.page_spec(selection))), 0)
        options = dict(selection, after='NewTitle', expected_reference=before)
        native = self.receipt(stu.CONTROL_RENAME_COMMAND, control=dict(control, name='NewTitle'), **fields,
                              after_reference=dict(before, target_linker='MCGS.用户窗口.AuditMain.NewTitle'),
                              old_reference_after=before, old_name='AuditTitle', new_name='NewTitle',
                              read_only=False, status='applied_and_saved', native_result_may_be_partial=False,
                              reference_scope_zero_edges=True, complete_registered_graph_preserved=True,
                              page_save_verified=True, root_save_verified=True, write_attempted=True,
                              target_view_closed=True, saved_page_ids=[1])
        self.queue.submit.return_value = native
        spec = self.page_spec(options)
        self.assertEqual(stu.exit_status(self.execute(stu.CONTROL_RENAME_COMMAND, spec=spec)), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.queue.submit.return_value = dict(native, saved_page_ids=[2])
        self.assertEqual(self.execute(stu.CONTROL_RENAME_COMMAND, spec=spec)['mismatches'], ['control_reference'])
        with self.assertRaises(ValueError):
            self.execute(stu.CONTROL_RENAME_COMMAND, spec=self.page_spec(dict(options, top_level_path=[1, 0])))

    def test_serial_baud_receipt_requires_the_same_parent_and_all_other_native_fields(self):
        options = {'path': ['通用父设备_串口0'], 'native_id': 4, 'field': 'baud_rate', 'before': 9600, 'after': 19200}
        record = {'path': options['path'], 'name': options['path'][0], 'driver_key': '通用父设备_串口',
                  'native_class': 'CDevHalComm', 'native_id': 4, 'port_number': 1, 'baud_rate': 9600,
                  'data_bits': 8, 'stop_bits': '1', 'parity': 'none', 'child_driver_count': 0,
                  'native_codes': {'port_number': 1, 'baud_rate': 6, 'data_bits': 1, 'stop_bits': 0, 'parity': 0}}
        self.queue.submit.return_value = self.receipt(
            stu.SERIAL_READ_COMMAND, record=record, status='serial_config_read',
            explicit_driver_runtime_calls=0, write_attempted=False, native_result_may_be_partial=False)
        self.assertEqual(stu.exit_status(self.execute(stu.SERIAL_READ_COMMAND,
                                                     spec=self.page_spec({'path': options['path']}))), 0)
        after = dict(record, baud_rate=19200, native_codes=dict(record['native_codes'], baud_rate=8))
        check = {'ok': True, 'native_compile_executed': True, 'native_compile_verified': True,
                 'compile_result': 0, 'compile_valid': 1, 'errors': 0, 'warnings': 0}
        native = self.receipt(stu.SERIAL_EDIT_COMMAND, previous_record=record, record=after, status='serial_config_saved',
                              modified_field='baud_rate', device_document_saved=True, project_saved=True,
                              read_only=False, explicit_driver_runtime_calls=0, write_attempted=True,
                              native_result_may_be_partial=False, original_check=check)
        self.queue.submit.return_value = native
        spec = self.page_spec(options)
        self.assertEqual(stu.exit_status(self.execute(stu.SERIAL_EDIT_COMMAND, spec=spec)), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.assertTrue(stu.serial_record_matches(dict(record, driver_key='通用串口父设备')))
        self.assertFalse(stu.serial_record_matches(dict(record, native_class='CDevHalTcpip')))
        self.queue.submit.return_value = dict(native, record=dict(after, child_driver_count=1))
        self.assertEqual(self.execute(stu.SERIAL_EDIT_COMMAND, spec=spec)['mismatches'], ['serial_device'])
        self.queue.submit.return_value = dict(native, original_check=dict(check, native_compile_verified=False, errors=1))
        self.assertEqual(self.execute(stu.SERIAL_EDIT_COMMAND, spec=spec)['mismatches'], ['serial_device'])
        faster = dict(after, baud_rate=38400, native_codes=dict(after['native_codes'], baud_rate=9))
        self.queue.submit.return_value = dict(native, record=faster)
        edit = self.page_spec(dict(options, after=38400))
        self.assertEqual(stu.exit_status(self.execute(stu.SERIAL_EDIT_COMMAND, spec=edit)), 0)
        # The same channel is not proof of the requested rate.
        self.queue.submit.return_value = native
        self.assertEqual(self.execute(stu.SERIAL_EDIT_COMMAND, spec=edit)['mismatches'], ['serial_device'])
        with self.assertRaises(ValueError):
            self.execute(stu.SERIAL_EDIT_COMMAND, spec=self.page_spec(dict(options, after=0)))

    def test_control_rename_requires_the_complete_expected_consumer_set_and_saved_pages(self):
        chosen = {'page_id': 35, 'page': 'History', 'top_level_path': [1],
                  'control_name': 'Records', 'native_type_id': 0x5033}
        target = 'MCGS.用户窗口.History.Records'
        owners = ['MCGS.用户窗口.Home', 'MCGS.用户策略.Report']
        before = {'target_linker': target, 'status': 1, 'first_reference_linker': owners[0]}
        consumers = [
            {'kind': 'page-open', 'owner': owners[0], 'page_id': 55, 'page': 'Home',
             'source_sha256_utf16le': '1' * 64},
            {'kind': 'strategy-prog', 'owner': owners[1], 'block_id': 54, 'block_name': 'Report',
             'row_index': 0, 'source_sha256_utf16le': '2' * 64},
        ]
        options = dict(chosen, after='NewRecords', expected_reference=before,
                       expected_graph_sha256='a' * 64, expected_consumers=consumers)
        control = {'name': 'NewRecords', 'native_type_id': 0x5033, 'top_level_path': [1],
                   'native_class': '.?AVCDrawSaveData@@', 'document_owned': True}
        native = self.receipt(stu.CONTROL_RENAME_COMMAND, page_id=35, page='History', control=control,
                              before_reference=before, after_reference=dict(before, target_linker='MCGS.用户窗口.History.NewRecords',
                                                                           first_reference_linker=owners[1]),
                              old_reference_after=dict(before, status=0, first_reference_linker=''), old_name='Records',
                              new_name='NewRecords', registered_incoming_edges=[{'source': owner, 'target': target} for owner in owners],
                              registered_outgoing_edges=[], reference_consumers=consumers,
                              reference_consumers_after=[dict(row, source_sha256_utf16le='3' * 64) for row in consumers],
                              registered_graph_sha256='a' * 64, registered_graph_sha256_after='b' * 64,
                              read_only=False, status='applied_and_saved', native_result_may_be_partial=False,
                              complete_registered_graph_preserved=True, page_save_verified=True, root_save_verified=True,
                              write_attempted=True, target_view_closed=True, saved_page_ids=[35, 55],
                              strategy_save_verified=True)
        self.queue.submit.return_value = native
        spec = self.page_spec(options)
        self.assertEqual(stu.exit_status(self.execute(stu.CONTROL_RENAME_COMMAND, spec=spec)), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.queue.submit.return_value = dict(native, saved_page_ids=[35])
        self.assertEqual(self.execute(stu.CONTROL_RENAME_COMMAND, spec=spec)['mismatches'], ['control_reference'])
        self.queue.submit.return_value = dict(native, registered_incoming_edges=native['registered_incoming_edges'][:1])
        self.assertEqual(self.execute(stu.CONTROL_RENAME_COMMAND, spec=spec)['mismatches'], ['control_reference'])
        self.queue.submit.return_value = dict(native, after_reference=dict(native['after_reference'], first_reference_linker='unknown'))
        self.assertEqual(self.execute(stu.CONTROL_RENAME_COMMAND, spec=spec)['mismatches'], ['control_reference'])

    def test_recipe_reference_rename_binds_old_and_new_archive_digests_separately(self):
        before = {'target_linker': 'MCGS.配方.AuditRecipeOld', 'status': 0, 'first_reference_linker': ''}
        options = {'group_name': 'AuditRecipeOld', 'after': 'AuditRecipeNew', 'expected_recipe_index': 0,
                   'expected_reference': before, 'expected_archive_sha256': 'a' * 64, 'expected_index_sha256': 'b' * 64}
        original = {'group_name': 'AuditRecipeOld', 'recipe_index': 0, 'recipe_count': 1,
                    'before_reference': before, 'registered_incoming_edges': [],
                    'recipe_archive_sha256': 'a' * 64, 'recipe_index_sha256': 'b' * 64,
                    'consumer_scope': {'user_pages': 1, 'pages_with_controls': 0, 'pages_with_source': 0,
                                       'pages_with_dispatch': 0, 'strategy_blocks': 3, 'strategies_with_rows': 0,
                                       'event_triggers': 0},
                    'no_recipe_consumers_verified': True}
        self.queue.submit.return_value = self.receipt(stu.RECIPE_REFERENCE_READ_COMMAND,
                                                     record={'group_name': 'AuditRecipeOld'}, **original)
        self.assertEqual(stu.exit_status(self.execute(stu.RECIPE_REFERENCE_READ_COMMAND,
                                                     spec=self.page_spec({'group_name': 'AuditRecipeOld'}))), 0)
        native = self.receipt(stu.RECIPE_RENAME_COMMAND, record={'group_name': 'AuditRecipeNew'}, **original,
                              old_name='AuditRecipeOld', new_name='AuditRecipeNew', old_reference_after=before,
                              after_reference=dict(before, target_linker='MCGS.配方.AuditRecipeNew'),
                              before_recipe_archive_sha256='a' * 64, before_recipe_index_sha256='b' * 64,
                              saved_recipe_archive_sha256='c' * 64, saved_recipe_index_sha256='d' * 64,
                              write_attempted=True, recipe_save_verified=True, root_save_verified=True,
                              project_saved=True, native_index_verified=True, target_recipe_payload_preserved=True,
                              old_named_blob_preserved=True, read_only=False, native_result_may_be_partial=False,
                              status='applied_and_saved')
        self.queue.submit.return_value = native
        spec = self.page_spec(options)
        self.assertEqual(stu.exit_status(self.execute(stu.RECIPE_RENAME_COMMAND, spec=spec)), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.queue.submit.return_value = dict(native, saved_recipe_index_sha256='b' * 64)
        self.assertEqual(self.execute(stu.RECIPE_RENAME_COMMAND, spec=spec)['mismatches'], ['recipe_reference'])
        self.queue.submit.return_value = dict(native, consumer_scope=dict(original['consumer_scope'], pages_with_source=1))
        self.assertEqual(self.execute(stu.RECIPE_RENAME_COMMAND, spec=spec)['mismatches'], ['recipe_reference'])
        with self.assertRaises(ValueError):
            self.execute(stu.RECIPE_RENAME_COMMAND, spec=self.page_spec(dict(options, expected_index_sha256='x')))

    def test_recipe_reference_consumer_receipts_bind_controls_scripts_and_saved_pages(self):
        owner = 'MCGS.用户窗口.Folder.Directory'
        before = {'target_linker': 'MCGS.配方.OldGroup', 'status': 1, 'first_reference_linker': owner}
        consumers = {
            'recipe_controls': [{'page_id': 45, 'page_name': 'Folder', 'control_name': 'Directory',
                                 'reference_linker': owner, 'recipe_name': 'OldGroup', 'plugin_image_sha256': '1' * 64}],
            'script_literal_references': [
                {'kind': 'strategy', 'owner_id': 25, 'owner_name': 'Load', 'index': 0,
                 'literal_count': 10, 'source_sha256_utf16le': '2' * 64},
                {'kind': 'close', 'owner_id': 46, 'owner_name': 'Window', 'index': 2,
                 'literal_count': 2, 'source_sha256_utf16le': '3' * 64},
            ],
        }
        fields = dict(group_name='OldGroup', recipe_index=110, recipe_count=113, before_reference=before,
                      record={'group_name': 'OldGroup'}, recipe_archive_sha256='a' * 64, recipe_index_sha256='b' * 64,
                      consumer_scope={'user_pages': 2, 'pages_with_controls': 1, 'pages_with_source': 1,
                                      'pages_with_dispatch': 0, 'strategy_blocks': 1, 'strategies_with_rows': 1,
                                      'event_triggers': 0}, no_recipe_consumers_verified=False,
                      registered_incoming_edges=[{'source': owner, 'target': before['target_linker']}],
                      referenced_consumers_supported=True, recipe_consumers=consumers, unsupported_recipe_consumer_reasons=[])
        read_options = {'group_name': 'OldGroup', 'include_referenced_consumers': True}
        original = self.receipt(stu.RECIPE_REFERENCE_READ_COMMAND, **fields)
        self.queue.submit.return_value = original
        self.assertEqual(stu.exit_status(self.execute(stu.RECIPE_REFERENCE_READ_COMMAND, spec=self.page_spec(read_options))), 0)
        self.queue.submit.return_value = dict(original, referenced_consumers_supported=False,
                                              unsupported_recipe_consumer_reasons=['dynamic recipe selector'])
        self.assertEqual(stu.exit_status(self.execute(stu.RECIPE_REFERENCE_READ_COMMAND, spec=self.page_spec(read_options))), 0)
        options = dict(group_name='OldGroup', after='NewGroup', expected_recipe_index=110, expected_reference=before,
                       expected_archive_sha256='a' * 64, expected_index_sha256='b' * 64, expected_consumers=consumers)
        updated = {
            'recipe_controls': [dict(row, recipe_name='NewGroup') for row in consumers['recipe_controls']],
            'script_literal_references': [dict(row, source_sha256_utf16le='4' * 64)
                                          for row in consumers['script_literal_references']],
        }
        updates = [dict(row, source_after_sha256_utf16le='4' * 64) for row in consumers['script_literal_references']]
        native = self.receipt(stu.RECIPE_RENAME_COMMAND, **dict(fields, record={'group_name': 'NewGroup'}),
                              old_name='OldGroup', new_name='NewGroup', old_reference_after=dict(before, status=0, first_reference_linker=''),
                              after_reference=dict(before, target_linker='MCGS.配方.NewGroup'),
                              before_recipe_archive_sha256='a' * 64, before_recipe_index_sha256='b' * 64,
                              saved_recipe_archive_sha256='c' * 64, saved_recipe_index_sha256='d' * 64,
                              recipe_consumers_after=updated, script_updates=updates, saved_page_ids=[45, 46],
                              write_attempted=True, recipe_save_verified=True, root_save_verified=True,
                              project_saved=True, native_index_verified=True, target_recipe_payload_preserved=True,
                              old_named_blob_preserved=True, read_only=False, native_result_may_be_partial=False,
                              status='applied_and_saved', complete_registered_graph_preserved=True, strategy_save_verified=True)
        self.queue.submit.return_value = native
        spec = self.page_spec(options)
        self.assertEqual(stu.exit_status(self.execute(stu.RECIPE_RENAME_COMMAND, spec=spec)), 0)
        self.queue.submit.return_value = dict(native, script_updates=updates[:1])
        self.assertEqual(self.execute(stu.RECIPE_RENAME_COMMAND, spec=spec)['mismatches'], ['recipe_reference'])
        self.queue.submit.return_value = dict(native, saved_page_ids=[45])
        self.assertEqual(self.execute(stu.RECIPE_RENAME_COMMAND, spec=spec)['mismatches'], ['recipe_reference'])

    def test_trigger_catalog_distinguishes_complete_records_and_partial_results(self):
        known = {'trigger_id': 5, 'block_id': 4, 'block_name': '策略', 'native_type': 2, 'native_class': 'CTriggerLoop',
                 'note': '循环', 'raw_common_fields': [0, 0, 0],
                 'schedule': {'native_mode': 0, 'native_calendar_period': 123, 'interval_ms': 1000,
                              'month': 1, 'day': 1, 'hour': 0, 'minute': 0, 'second': 0}}
        native = self.receipt(stu.TRIGGER_CATALOG_COMMAND, triggers=[known], trigger_count=1,
                              unavailable=[], all_requested_features_available=True)
        self.queue.submit.return_value = native
        self.assertEqual(stu.exit_status(self.execute(stu.TRIGGER_CATALOG_COMMAND)), 0)
        self.queue.submit.return_value = dict(native, all_requested_features_available=False,
                                              unavailable=[{'block_id': 5, 'reason': 'unknown'}])
        result = self.execute(stu.TRIGGER_CATALOG_COMMAND)
        self.assertEqual(result['triggers'], [known])
        self.assertEqual(stu.exit_status(result), 2)

    def data_record(self, **fields):
        return {**self.data_selector(), 'index': 11, 'comment': '', 'unit': '', 'initial_text': '30', **fields}

    def test_data_catalog_default_and_filtered_options_share_the_bound_queue(self):
        result = self.receipt(stu.DATA_CATALOG_COMMAND, records=[self.data_record()], data_count=28)
        self.queue.submit.return_value = result
        self.assertEqual(self.execute(stu.DATA_CATALOG_COMMAND), result)
        self.assertNotIn('options', self.queue.submit.call_args.args[0])
        options = {'name': '十进制', 'offset': 0, 'limit': 20}
        self.assertEqual(self.execute(stu.DATA_CATALOG_COMMAND, spec=self.page_spec(options)), result)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)

    def test_data_read_rejects_wrong_native_id_and_matches_exact_type(self):
        spec = self.page_spec(self.data_selector())
        self.queue.submit.return_value = self.receipt(stu.DATA_READ_COMMAND, record=self.data_record(native_id=17))
        self.assertEqual(self.execute(stu.DATA_READ_COMMAND, spec=spec)['mismatches'], ['variable_record'])
        self.queue.submit.return_value = self.receipt(stu.DATA_READ_COMMAND, record=self.data_record())
        self.assertEqual(stu.exit_status(self.execute(stu.DATA_READ_COMMAND, spec=spec)), 0)

    def test_explicit_unsaved_data_edit_requires_consistent_receipt(self):
        options = {**self.data_selector(), 'before': {'comment': ''}, 'after': {'comment': 'text'},
                   'save': False, 'allow_dirty': True}
        self.queue.submit.return_value = self.receipt(
            stu.DATA_EDIT_COMMAND, status='applied_unsaved', read_only=False, write_attempted=True,
            data_module_saved=False, project_saved=False, unselected_native_records_verified=True,
            modified_fields=['comment'], record=self.data_record(**options['after']))
        result = self.execute(stu.DATA_EDIT_COMMAND, spec=self.page_spec(options))
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(stu.exit_status(dict(result, project_saved=True)), 2)
        result = self.execute(stu.DATA_EDIT_COMMAND, spec=self.page_spec(dict(options, save=True)))
        self.assertEqual(result['mismatches'], ['variable_record'])

    def test_data_batch_updates_only_requested_metadata_with_one_save_per_scope(self):
        options = {**self.data_selector(), 'before': {'comment': '', 'unit': ''},
                   'after': {'comment': '输入测试备注', 'unit': 's'}}
        spec = self.page_spec(options)
        native = self.receipt(stu.DATA_EDIT_COMMAND, status='applied_and_saved', read_only=False,
                              write_attempted=True, data_module_saved=True, project_saved=True,
                              unselected_native_records_verified=True,
                              modified_fields=['unit', 'comment'], record=self.data_record(**options['after']))
        self.queue.submit.return_value = native
        result = self.execute(stu.DATA_EDIT_COMMAND, spec=spec)
        self.queue.submit.assert_called_once()
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.assertEqual(result['record']['initial_text'], '30')
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(stu.exit_status(dict(result, project_saved=False)), 2)
        self.assertEqual(stu.exit_status(dict(result, unselected_native_records_verified=False)), 2)
        self.queue.submit.return_value = dict(native, modified_fields=['comment'])
        mismatch = self.execute(stu.DATA_EDIT_COMMAND, spec=spec)
        self.assertEqual(mismatch['mismatches'], ['variable_record'])
        self.assertEqual(mismatch['native_receipt']['modified_fields'], ['comment'])
        self.assertFalse(mismatch['automatic_retry'])

    def test_data_edit_no_change_and_unsupported_fields_are_distinct(self):
        options = {**self.data_selector(), 'before': {'comment': ''}, 'after': {'comment': ''}}
        spec = self.page_spec(options)
        self.queue.submit.return_value = self.receipt(stu.DATA_EDIT_COMMAND, status='no_changes',
            write_attempted=False, data_module_saved=False, project_saved=False, modified_fields=[],
            record=self.data_record())
        result = self.execute(stu.DATA_EDIT_COMMAND, spec=spec)
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(stu.exit_status(dict(result, data_module_saved=True)), 2)
        for invalid in (dict(options, native_type=-1), dict(options, native_id=True),
                        dict(options, after={'unit': ''}),
                        dict(options, before={'address': '30'}, after={'address': '31'}),
                        dict(options, before={'initial_text': '30'}, after={'initial_text': 31})):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.execute(stu.DATA_EDIT_COMMAND, spec=self.page_spec(invalid))
        self.queue.submit.assert_called_once()

    def test_data_edit_initial_value_checks_exact_native_result(self):
        options = {**self.data_selector(), 'before': {'initial_text': '30'}, 'after': {'initial_text': '31.25'}}
        native = self.receipt(stu.DATA_EDIT_COMMAND, status='applied_and_saved', read_only=False,
                              write_attempted=True, data_module_saved=True, project_saved=True,
                              unselected_native_records_verified=True,
                              modified_fields=['initial_text'], record=self.data_record(initial_text='31.25'))
        self.queue.submit.return_value = native
        spec = self.page_spec(options)
        self.assertEqual(stu.exit_status(self.execute(stu.DATA_EDIT_COMMAND, spec=spec)), 0)
        self.queue.submit.return_value = dict(native, record=self.data_record(initial_text='31.250'))
        self.assertEqual(self.execute(stu.DATA_EDIT_COMMAND, spec=spec)['mismatches'], ['variable_record'])

    def test_recipe_catalog_summary_and_exact_read_paging(self):
        summary = {'group_name': 'AuditStuMemo', 'row_count': 2, 'column_count': 2}
        catalog = self.receipt(stu.RECIPE_CATALOG_COMMAND, recipe_count=1, recipes=[summary])
        self.queue.submit.return_value = catalog
        self.assertEqual(stu.exit_status(self.execute(stu.RECIPE_CATALOG_COMMAND)), 0)
        self.assertNotIn('options', self.queue.submit.call_args.args[0])
        self.assertEqual(stu.exit_status(dict(catalog, recipe_count=2)), 2)
        record = {**summary, 'columns': [{'index': 0, 'variable_name': '', 'caption': '配方名称', 'native_kind': 3},
                                         {'index': 1, 'variable_name': '字符型输入', 'caption': '备注', 'native_kind': 3}],
                  'rows': [['审计行', '原值']], 'row_offset': 1}
        options = {'group_name': 'AuditStuMemo', 'offset': 1, 'limit': 1}
        spec = self.page_spec(options)
        self.queue.submit.return_value = self.receipt(stu.RECIPE_READ_COMMAND, record=record)
        self.assertEqual(stu.exit_status(self.execute(stu.RECIPE_READ_COMMAND, spec=spec)), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.queue.submit.return_value = self.receipt(stu.RECIPE_READ_COMMAND, record=dict(record, row_offset=0))
        self.assertEqual(self.execute(stu.RECIPE_READ_COMMAND, spec=spec)['mismatches'], ['recipe_record'])

    def recipe_cell_receipt(self, options, **overrides):
        changed = options['expected'] != options['after']
        body = {key: value for key, value in options.items() if key != 'after'}
        body.update(value=options['after'], changed=changed, native_named_recipe_readback=True,
                    other_target_recipe_bytes_preserved=True, recipe_save_verified=changed,
                    root_save_verified=changed, project_saved=changed, read_only=not changed,
                    write_attempted=changed, native_result_may_be_partial=False,
                    status='applied_and_saved' if changed else 'no_changes')
        return self.receipt(stu.RECIPE_CELL_COMMAND, **(body | overrides))

    def test_recipe_cell_edit_checks_exact_target_readback_and_separate_saves(self):
        options = {'group_name': 'AuditStuMemo', 'row_index': 0, 'column_index': 1, 'expected': '原值', 'after': '验收值'}
        spec = self.page_spec(options)
        native = self.recipe_cell_receipt(options)
        self.queue.submit.return_value = native
        result = self.execute(stu.RECIPE_CELL_COMMAND, spec=spec)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.queue.submit.assert_called_once()
        self.assertEqual(stu.exit_status(result), 0)
        for flag in ('recipe_save_verified', 'root_save_verified', 'project_saved',
                     'native_named_recipe_readback', 'other_target_recipe_bytes_preserved'):
            self.assertEqual(stu.exit_status(dict(result, **{flag: False})), 2)
        for mismatch in ({'group_name': 'Other'}, {'column_index': 0}, {'value': '别的值'}, {'expected': '不是原值'}):
            self.queue.submit.return_value = dict(native, **mismatch)
            rejected = self.execute(stu.RECIPE_CELL_COMMAND, spec=spec)
            self.assertEqual(rejected['mismatches'], ['recipe_cell'])
            self.assertEqual(rejected['native_receipt'], dict(native, **mismatch))
            self.assertFalse(rejected['automatic_retry'])

    def test_recipe_cell_no_change_requires_readback_and_reports_no_saves(self):
        options = {'group_name': 'AuditStuMemo', 'row_index': 0, 'column_index': 1, 'expected': '', 'after': ''}
        self.queue.submit.return_value = self.recipe_cell_receipt(options)
        result = self.execute(stu.RECIPE_CELL_COMMAND, spec=self.page_spec(options))
        self.queue.submit.assert_called_once()
        self.assertEqual(stu.exit_status(result), 0)
        self.assertFalse(result['changed'])
        self.assertEqual(stu.exit_status(dict(result, root_save_verified=True)), 2)
        self.assertEqual(stu.exit_status(dict(result, native_named_recipe_readback=False)), 2)

    def test_recipe_rejects_unknown_shapes_before_submitting_and_keeps_unknown_outcome(self):
        valid = {'group_name': 'AuditStuMemo', 'row_index': 0, 'column_index': 1, 'expected': '原值', 'after': '验收值'}
        for invalid in (dict(valid, row_index=True), dict(valid, column_index=-1), dict(valid, after=123),
                        dict(valid, group_name=''), dict(valid, expected={'value': '原值'})):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.execute(stu.RECIPE_CELL_COMMAND, spec=self.page_spec(invalid))
        with self.assertRaises(ValueError):
            self.execute(stu.RECIPE_READ_COMMAND, spec=self.page_spec({'group_name': 'AuditStuMemo', 'limit': 0}))
        self.queue.submit.assert_not_called()
        state = {'request_id': 'stu-request', 'queue_request_sha256': 'd' * 64, 'automatic_retry': False}
        self.queue.submit.side_effect = QueueTimeout(state)
        self.assertEqual(self.execute(stu.RECIPE_CELL_COMMAND, spec=self.page_spec(valid))['transport_state'], state)
        partial = self.recipe_cell_receipt(valid, ok=False, project_saved=False, native_result_may_be_partial=True)
        self.queue.read_existing_result.return_value = {'ok': True, 'status': 'correlated_response_observed',
                                                        'result': partial}
        seen = self.execute('request-result', request_sha256='d' * 64)
        self.assertEqual(seen['result'], partial)
        self.assertEqual(stu.exit_status(seen), 1)
        self.queue.submit.assert_called_once()
        self.queue.read_existing_result.assert_called_once_with('stu-request', 'd' * 64)

    def strategy_receipt(self, operation, source, **overrides):
        summary = {'block_id': 3, 'block_name': '公共窗口按钮恢复', 'block_comment': '',
                   'row_count': 1, 'changed': False}
        digest = hashlib.sha256(source.encode('utf-16-le')).hexdigest()
        base = {'strategy': summary, 'row_index': 0, 'source': source, 'source_sha256_utf16le': digest}
        if operation == stu.STRATEGY_EDIT_COMMAND:
            base.update(source_before_sha256_utf16le='e' * 64, source_after=source,
                        source_after_sha256_utf16le=digest, source_requested_sha256_utf16le=digest,
                        source_normalization='exact', read_only=False, write_attempted=True,
                        status='applied_and_saved', native_script_compile_passed=True, native_strategy_compiled=True,
                        native_strategy_saved=True, root_save_verified=True, native_saved=True,
                        native_project_compile_required=True, unselected_strategy_nodes_verified=True,
                        original_project_compile_state_before=1, original_project_compile_state_after=1)
        return self.receipt(operation, **(base | overrides))

    def test_strategy_catalog_and_read_return_exact_selector_and_utf16le_source(self):
        source = '状态监控=0\r\n参数设置=0'
        read = self.strategy_receipt(stu.STRATEGY_READ_COMMAND, source)
        self.queue.submit.return_value = self.receipt(stu.STRATEGY_CATALOG_COMMAND, strategy_count=1,
                                                     strategies=[read['strategy']])
        self.assertEqual(stu.exit_status(self.execute(stu.STRATEGY_CATALOG_COMMAND)), 0)
        self.assertNotIn('options', self.queue.submit.call_args.args[0])
        options = {'block_id': 3, 'block_name': '公共窗口按钮恢复', 'row_index': 0}
        spec = self.page_spec(options)
        self.queue.submit.return_value = read
        self.assertEqual(stu.exit_status(self.execute(stu.STRATEGY_READ_COMMAND, spec=spec)), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.queue.submit.return_value = dict(read, source_sha256_utf16le='f' * 64)
        self.assertEqual(self.execute(stu.STRATEGY_READ_COMMAND, spec=spec)['mismatches'], ['strategy_source'])

    def test_language_catalog_uses_current_native_definitions_and_exact_text_selector(self):
        text = {'text_id': 10437, 'translations': [{'language_id': 0, 'text': '验收文字'}]}
        definitions = [{'language_id': 0, 'name': '中文', 'font_primary': '宋体', 'font_alternate': '宋体'}]
        receipt = self.receipt(stu.LANGUAGE_CATALOG_COMMAND, language_definitions=definitions,
                               configured_language_ids=[0], current_language_id=0, preview_language_id=0,
                               language_dirty=0, next_project_text_id=10438, project_text_count=3, project_texts=[text])
        self.queue.submit.return_value = receipt
        spec = self.page_spec({'text_id': 10437})
        result = self.execute(stu.LANGUAGE_CATALOG_COMMAND, spec=spec)
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], {'text_id': 10437})
        self.assertEqual(self.execute(stu.LANGUAGE_CATALOG_COMMAND, spec=self.page_spec({'text_id': 10436}))['mismatches'],
                         ['language_state'])
        self.assertEqual(stu.exit_status(dict(result, configured_language_ids=[1])), 2)
        for invalid in ({'text_id': 10437, 'offset': 1}, {'text_id': 0}, {'limit': 1025}, {'offset': True}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.execute(stu.LANGUAGE_CATALOG_COMMAND, spec=self.page_spec(invalid))

    def language_saved(self, operation, **result):
        return self.receipt(operation, configured_language_ids=[0, 1], current_language_id=0, preview_language_id=0,
                            next_project_text_id=10438, language_id=1, read_only=False, write_attempted=True,
                            native_result_may_be_partial=False, automatic_retry=False, language_module_saved=True,
                            root_save_verified=True, unselected_translations_verified=True, language_selectors_preserved=True,
                            status='applied_and_saved', **result)

    def test_language_text_write_uses_null_preimage_and_checks_exact_saved_translation(self):
        options = {'text_id': 10437, 'language_id': 1, 'before': None, 'after': 'Fixture translation 确认'}
        native = self.language_saved(stu.LANGUAGE_TEXT_COMMAND, text_id=10437, text=options['after'])
        self.queue.submit.return_value = native
        result = self.execute(stu.LANGUAGE_TEXT_COMMAND, spec=self.page_spec(options))
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(stu.exit_status(dict(result, language_module_saved=False)), 2)
        self.queue.submit.return_value = dict(native, text='A different saved value')
        mismatch = self.execute(stu.LANGUAGE_TEXT_COMMAND, spec=self.page_spec(options))
        self.assertEqual(mismatch['mismatches'], ['language_state'])
        self.assertEqual(mismatch['native_receipt']['text'], 'A different saved value')
        self.assertFalse(mismatch['automatic_retry'])
        for invalid in (dict(options, before=options['after']), dict(options, after='a\0b'),
                        dict(options, language_id=True), dict(options, before=1)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.execute(stu.LANGUAGE_TEXT_COMMAND, spec=self.page_spec(invalid))
        self.assertEqual(self.queue.submit.call_count, 2)

    def test_language_add_preserves_existing_order_and_has_a_separate_font_refresh_receipt(self):
        options = {'language_id': 1, 'language_name': '英语', 'expected_configured_language_ids': [0]}
        native = self.language_saved(stu.LANGUAGE_ADD_COMMAND, language_name='英语', native_font_mapping_refreshed=True)
        self.queue.submit.return_value = native
        result = self.execute(stu.LANGUAGE_ADD_COMMAND, spec=self.page_spec(options))
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.assertEqual(stu.exit_status(dict(result, native_font_mapping_refreshed=False)), 2)
        self.queue.submit.return_value = dict(native, configured_language_ids=[1, 0])
        self.assertEqual(self.execute(stu.LANGUAGE_ADD_COMMAND, spec=self.page_spec(options))['mismatches'], ['language_state'])
        with self.assertRaises(ValueError):
            self.execute(stu.LANGUAGE_ADD_COMMAND, spec=self.page_spec(dict(options, expected_configured_language_ids=[0, 1])))

    def picture_record(self, **values):
        return {'index': 1, 'name': '验收图片', 'content_hash': 'NativeImageDigest', 'image_kind': 2,
                'cached_bytes': 125, 'file_format': 'png', 'reference_only': False, **values}

    def test_picture_catalog_keeps_original_index_and_range(self):
        native = self.receipt(stu.PICTURE_CATALOG_COMMAND, picture_count=2, records=[self.picture_record()],
                              picture_module_dirty=0, root_document_dirty=0, automatic_retry=False)
        self.queue.submit.return_value = native
        spec = self.page_spec({'offset': 1, 'limit': 1})
        self.assertEqual(stu.exit_status(self.execute(stu.PICTURE_CATALOG_COMMAND, spec=spec)), 0)
        self.queue.submit.return_value = dict(native, records=[self.picture_record(index=0)])
        self.assertEqual(self.execute(stu.PICTURE_CATALOG_COMMAND, spec=spec)['mismatches'], ['picture_state'])

    def test_picture_import_copy_and_replace_require_separate_native_save_and_archive_proofs(self):
        sha = 'e' * 64
        source = str(self.root / 'source.png')
        for operation, options, index, count, identity in (
                (stu.PICTURE_IMPORT_COMMAND, {'source_file': source, 'source_sha256': sha}, 1, 2, False),
                (stu.PICTURE_COPY_COMMAND, {'source_name': '原图片', 'source_content_hash': 'NativeImageDigest'}, 1, 2, False),
                (stu.PICTURE_REPLACE_COMMAND, {'source_file': source, 'source_sha256': sha, 'expected_content_hash': 'OldDigest'}, 0, 1, True)):
            with self.subTest(command=operation):
                spec = self.page_spec({'name': '验收图片', 'expected_count': 1, **options})
                native = self.receipt(operation, picture_count=count, record=self.picture_record(index=index), file_sha256=sha,
                          native_catalog_preserved=True, native_archive_readback_verified=True, native_module_saved=True,
                          root_saved=True, native_object_identity_preserved=identity, input_header_normalized=False,
                          read_only=False, write_attempted=True, native_result_may_be_partial=False, automatic_retry=False,
                          status='applied_and_saved')
                self.queue.submit.return_value = native
                self.assertEqual(stu.exit_status(self.execute(operation, spec=spec)), 0)
                self.assertEqual(stu.exit_status(dict(native, root_saved=False)), 2)
                self.queue.submit.return_value = dict(native, native_archive_readback_verified=False)
                mismatch = self.execute(operation, spec=spec)
                self.assertEqual(mismatch['mismatches'], ['picture_state'])
                self.assertIn('native_receipt', mismatch)
                self.assertFalse(mismatch['automatic_retry'])

    def test_picture_export_confirms_the_exact_created_file_bytes(self):
        path = self.root / 'export.png'
        payload = b'fixture image bytes'
        path.write_bytes(payload)
        spec = self.page_spec({'name': '验收图片', 'expected_content_hash': 'NativeImageDigest', 'destination_file': str(path)})
        self.queue.submit.return_value = self.receipt(stu.PICTURE_EXPORT_COMMAND, picture_count=2, record=self.picture_record(),
            destination_file=str(path), file_written=True, file_bytes=len(payload), file_sha256=hashlib.sha256(payload).hexdigest(),
            automatic_retry=False)
        self.assertEqual(stu.exit_status(self.execute(stu.PICTURE_EXPORT_COMMAND, spec=spec)), 0)
        path.write_bytes(b'other file contents')
        mismatch = self.execute(stu.PICTURE_EXPORT_COMMAND, spec=spec)
        self.assertEqual(mismatch['mismatches'], ['picture_export_file'])
        self.assertTrue(mismatch['native_receipt']['file_written'])

    def test_page_generation_requires_the_exact_active_page_and_original_saves(self):
        options = {'page_id': 24, 'page': '验收窗口', 'expected_top_level_count': 3}
        native = self.receipt(stu.PAGE_GENERATE_COMMAND, page_id=24, page='验收窗口', top_level_control_count=3,
                              page_view={'page_id': 24, 'page': '验收窗口', 'exact_page_is_active': True},
                              native_page_generate_return=True, native_selected_page_generated=True, view_refresh_verified=True,
                              page_save_verified=True, root_save_verified=True, write_attempted=True, completed_count=1,
                              read_only=False, native_result_may_be_partial=False, automatic_retry=False, status='applied_and_saved')
        self.queue.submit.return_value = native
        spec = self.page_spec(options)
        self.assertEqual(stu.exit_status(self.execute(stu.PAGE_GENERATE_COMMAND, spec=spec)), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.queue.submit.return_value = dict(native, top_level_control_count=2)
        retry = self.execute(stu.PAGE_GENERATE_COMMAND, spec=spec)
        self.assertEqual(retry['mismatches'], ['generated_page'])
        self.assertFalse(retry['automatic_retry'])

    def test_strategy_edit_needs_exact_original_source_and_separate_native_results(self):
        source = "状态监控=0\r\n' Stu 原厂策略验收"
        options = {'block_id': 3, 'block_name': '公共窗口按钮恢复', 'row_index': 0,
                   'expected_source_sha256_utf16le': 'e' * 64, 'source': source}
        spec = self.page_spec(options)
        successful = self.strategy_receipt(stu.STRATEGY_EDIT_COMMAND, source)
        self.queue.submit.return_value = successful
        result = self.execute(stu.STRATEGY_EDIT_COMMAND, spec=spec)
        self.assertEqual(stu.exit_status(result), 0)
        self.queue.submit.assert_called_once()
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        for flag in ('native_script_compile_passed', 'native_strategy_compiled', 'native_strategy_saved',
                     'root_save_verified', 'native_saved', 'native_project_compile_required',
                     'unselected_strategy_nodes_verified'):
            self.assertEqual(stu.exit_status(dict(result, **{flag: False})), 2)
        self.queue.submit.return_value = self.strategy_receipt(stu.STRATEGY_EDIT_COMMAND, source + '\r\n')
        mismatch = self.execute(stu.STRATEGY_EDIT_COMMAND, spec=spec)
        self.assertEqual(mismatch['mismatches'], ['strategy_source'])
        self.assertEqual(mismatch['native_receipt']['source'], source + '\r\n')
        self.assertFalse(mismatch['automatic_retry'])

    def test_strategy_accepts_only_the_original_right_trim_projection(self):
        stored = '状态监控=0'
        requested = stored + '\r\n \t'
        before = hashlib.sha256(stored.encode('utf-16-le')).hexdigest()
        request_hash = hashlib.sha256(requested.encode('utf-16-le')).hexdigest()
        option = {'block_id': 3, 'block_name': '公共窗口按钮恢复', 'row_index': 0,
                  'expected_source_sha256_utf16le': before, 'source': requested}
        projected = self.strategy_receipt(stu.STRATEGY_EDIT_COMMAND, stored,
            source_before_sha256_utf16le=before, source_requested_sha256_utf16le=request_hash,
            source_normalization='native_trim_right', status='no_changes', read_only=True, write_attempted=False,
            native_script_compile_passed=False, native_strategy_compiled=False, native_strategy_saved=False,
            root_save_verified=False, native_saved=False, native_project_compile_required=False)
        self.queue.submit.return_value = projected
        self.assertEqual(stu.exit_status(self.execute(stu.STRATEGY_EDIT_COMMAND, spec=self.page_spec(option))), 0)
        bad = dict(option, source=' ' + stored + '\t')
        altered = dict(projected, source_requested_sha256_utf16le=hashlib.sha256(bad['source'].encode('utf-16-le')).hexdigest())
        self.queue.submit.return_value = altered
        self.assertEqual(self.execute(stu.STRATEGY_EDIT_COMMAND, spec=self.page_spec(bad))['mismatches'], ['strategy_source'])

    def test_strategy_unchanged_source_keeps_compile_and_save_flags_false(self):
        source = '状态监控=0'
        digest = hashlib.sha256(source.encode('utf-16-le')).hexdigest()
        options = {'block_id': 3, 'block_name': '公共窗口按钮恢复', 'row_index': 0,
                   'expected_source_sha256_utf16le': digest, 'source': source}
        self.queue.submit.return_value = self.strategy_receipt(stu.STRATEGY_EDIT_COMMAND, source,
            source_before_sha256_utf16le=digest, status='no_changes', read_only=True, write_attempted=False,
            native_script_compile_passed=False, native_strategy_compiled=False, native_strategy_saved=False,
            root_save_verified=False, native_saved=False, native_project_compile_required=False)
        result = self.execute(stu.STRATEGY_EDIT_COMMAND, spec=self.page_spec(options))
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(stu.exit_status(dict(result, native_strategy_compiled=True)), 2)
        self.assertEqual(stu.exit_status(dict(result, read_only=None)), 2)

    def test_strategy_source_edit_revalidates_input_and_preserves_unknown_queue_result(self):
        options = {'block_id': 3, 'block_name': '公共窗口按钮恢复', 'row_index': 0,
                   'expected_source_sha256_utf16le': 'e' * 64, 'source': '状态监控=0'}
        for invalid in (dict(options, row_index=True), dict(options, block_name=''),
                        dict(options, expected_source_sha256_utf16le='wrong'), dict(options, source='\0')):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.execute(stu.STRATEGY_EDIT_COMMAND, spec=self.page_spec(invalid))
        self.queue.submit.assert_not_called()
        state = {'request_id': 'stu-request', 'queue_request_sha256': 'd' * 64, 'automatic_retry': False}
        self.queue.submit.side_effect = QueueTimeout(state)
        unknown = self.execute(stu.STRATEGY_EDIT_COMMAND, spec=self.page_spec(options))
        self.assertEqual(unknown['transport_state'], state)
        partial = self.strategy_receipt(stu.STRATEGY_EDIT_COMMAND, options['source'], ok=False,
                                        native_saved=False, native_result_may_be_partial=True)
        self.queue.read_existing_result.return_value = {'ok': True, 'status': 'correlated_response_observed',
                                                        'result': partial}
        result = self.execute('request-result', request_sha256='d' * 64)
        self.assertEqual(result['result'], partial)
        self.assertEqual(stu.exit_status(result), 1)
        self.queue.submit.assert_called_once()
        self.queue.read_existing_result.assert_called_once_with('stu-request', 'd' * 64)

    def test_visibility_edit_matches_the_exact_existing_animation_and_owner_flag(self):
        selector = {'page_id': 21, 'page': '公共窗口_主页', 'top_level_path': [1],
                    'control_name': '标签', 'native_type_id': 0x5008, 'animation_index': 0}
        options = dict(selector, expected_expression='1', expected_mode=0, mode=1)
        page = {key: selector[key] for key in ('page_id', 'page')}
        record = {key: value for key, value in selector.items() if key not in page}
        record.update(native_class='CAniVisible', expression='1', mode=1)
        native = self.receipt(
            stu.VISIBILITY_EDIT_COMMAND, **page, record=record, changed=True, before_mode=0,
            before_owner_flags=4, applied_owner_flags=5, status='applied_and_saved',
            page_view=dict(page, exact_page_is_active=True), read_only=False, write_attempted=True,
            native_result_may_be_partial=False, completed_count=1, view_refresh_verified=True,
            page_save_verified=True, root_save_verified=True,
        )
        self.queue.submit.return_value = native
        spec = self.page_spec(options)
        result = self.execute(stu.VISIBILITY_EDIT_COMMAND, spec=spec)
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(self.queue.submit.call_args.args[0]['options'], options)
        self.assertEqual(stu.exit_status(dict(result, applied_owner_flags=1)), 2)
        self.assertEqual(stu.exit_status(dict(result, page_view=dict(page, exact_page_is_active=False))), 2)
        self.queue.submit.return_value = dict(native, record=dict(record, animation_index=1))
        self.assertEqual(self.execute(stu.VISIBILITY_EDIT_COMMAND, spec=spec)['mismatches'], ['visibility'])

    def test_visibility_can_observe_an_unknown_mode_but_cannot_write_it(self):
        page = {'page_id': 21, 'page': '公共窗口_主页'}
        record = {'top_level_path': [1], 'control_name': '标签', 'native_type_id': 0x5008, 'animation_index': 0}
        self.queue.submit.return_value = self.receipt(
            stu.VISIBILITY_READ_COMMAND, **page, record=dict(record, native_class='CAniVisible', expression='1', mode=17),
        )
        self.assertEqual(stu.exit_status(self.execute(stu.VISIBILITY_READ_COMMAND, spec=self.page_spec({**page, **record}))), 0)
        invalid = {**page, **record, 'expected_expression': '1', 'expected_mode': 17, 'mode': 0}
        with self.assertRaisesRegex(ValueError, 'modes of 0 or 1'):
            self.execute(stu.VISIBILITY_EDIT_COMMAND, spec=self.page_spec(invalid))
        self.queue.submit.assert_called_once()

    def test_rejects_unexposed_edits_and_wrong_family_files(self):
        with self.assertRaisesRegex(ValueError, 'does not expose'):
            self.execute('write-label')
        other_product = self.project.with_suffix('.MCP')
        other_product.touch()
        with self.assertRaisesRegex(ValueError, r'Stu \.MCS'):
            self.execute('inspect', project=other_product)
        self.queue.submit.assert_not_called()

    def test_rejects_positive_reply_for_another_process_or_project(self):
        self.queue.submit.return_value = self.receipt('inspect', process_id=19, project_path=str(self.root / 'Other.MCS'))
        result = self.execute('inspect')
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], 'native_receipt_identity_mismatch')
        self.assertEqual(set(result['mismatches']), {'process_id', 'project_path'})
        self.assertEqual(result['queue_request_sha256'], 'd' * 64)
        self.assertFalse(result['automatic_retry'])
        self.queue.submit.assert_called_once()

    def test_timeout_is_returned_verbatim_and_result_read_does_not_submit(self):
        state = {'request_id': 'stu-request', 'queue_request_sha256': 'd' * 64, 'automatic_retry': False}
        self.queue.submit.side_effect = QueueTimeout(state)
        result = self.execute('page-catalog')
        self.assertEqual(result['transport_state'], state)
        self.assertFalse(result['automatic_retry'])
        self.queue.submit.assert_called_once()
        self.project.unlink()
        receipt = self.receipt('page-catalog')
        self.queue.read_existing_result.return_value = {'ok': True, 'status': 'correlated_response_observed', 'result': receipt}
        result = self.execute('request-result', request_sha256='d' * 64)
        self.assertEqual(result['result'], receipt)
        self.queue.read_existing_result.assert_called_once_with('stu-request', 'd' * 64)
        self.queue.submit.assert_called_once()

    def test_compile_exit_status_reports_actual_native_check(self):
        self.queue.submit.return_value = self.receipt('compile', native_compile_verified=True, errors=1, read_only=False)
        issue = self.execute('compile')
        self.assertTrue(issue['ok'])
        self.assertEqual(stu.exit_status(issue), 2)
        self.assertEqual(stu.exit_status(dict(issue, errors=0)), 0)

    def test_device_catalog_accepts_optional_spec_and_verifies_read_only_receipt(self):
        self.queue.submit.return_value = self.receipt('device-catalog', device_count=1, devices=[{'name': '设备0'}])
        result = self.execute(stu.DEVICE_CATALOG_COMMAND)
        self.assertEqual(stu.exit_status(result), 0)
        spec = self.page_spec({'device': '设备0', 'include_channels': True})
        filtered = self.execute(stu.DEVICE_CATALOG_COMMAND, spec=spec)
        self.assertEqual(stu.exit_status(filtered), 0)
        self.assertEqual(self.queue.submit.call_args_list[-1].args[0]['options'], {'device': '设备0', 'include_channels': True})
        with self.assertRaisesRegex(ValueError, 'Device catalog'):
            self.execute(stu.DEVICE_CATALOG_COMMAND, spec=self.page_spec({'include_channels': 'yes'}))

    def test_data_create_batch_validates_scalar_types_and_exit_status(self):
        spec = self.page_spec({'items': [{'name': '设备0_TagA', 'native_type': 2, 'comment': 'c', 'unit': 'MPa'}], 'save': True})
        self.queue.submit.return_value = self.receipt(
            stu.DATA_CREATE_BATCH_COMMAND, read_only=False, status='created_and_saved',
            native_result_may_be_partial=False, items=[{'name': '设备0_TagA', 'created': True}],
        )
        result = self.execute(stu.DATA_CREATE_BATCH_COMMAND, spec=spec)
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(stu.exit_status(dict(result, native_result_may_be_partial=True)), 2)
        with self.assertRaisesRegex(ValueError, 'native_type'):
            self.execute(stu.DATA_CREATE_BATCH_COMMAND, spec=self.page_spec({'items': [{'name': 'Bad', 'native_type': 9}]}))

    def test_device_freetag_import_validates_options_and_checks_completion(self):
        xml_abs = str(self.root / 'plc.xml')
        spec = self.page_spec({
            'device': '设备0', 'xml_path': xml_abs,
            'tags': ['Application.GVL.A', {'tag': 'Application.GVL.B', 'var_name': '设备0_B', 'native_type': 2}],
            'skip_existing_channels': True, 'save': True, 'compile': False,
        })
        self.queue.submit.return_value = self.receipt(
            stu.DEVICE_FREETAG_IMPORT_COMMAND, read_only=False, status='imported_and_saved',
            device='设备0', full_path=['设备0'],
            native_result_may_be_partial=False, xml_loaded_and_parsed=True, tag_tree_updated=True,
        )
        result = self.execute(stu.DEVICE_FREETAG_IMPORT_COMMAND, spec=spec)
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(stu.exit_status(dict(result, tag_tree_updated=False)), 2)
        with self.assertRaisesRegex(ValueError, 'xml_path must be an absolute path'):
            self.execute(stu.DEVICE_FREETAG_IMPORT_COMMAND, spec=self.page_spec({'device': '设备0', 'xml_path': 'rel.xml'}))

    s7plus_device = '-装配站-A'

    def s7plus_source(self, name='symbols.aglink'):
        path = self.root / name
        path.touch()
        return str(path)

    def s7plus_receipt(self, operation, **fields):
        importing = operation == stu.DEVICE_S7PLUS_IMPORT_COMMAND
        defaults = {'device': self.s7plus_device, 'saved': False, 'read_only': not importing,
                    'write_attempted': importing, 'native_result_may_be_partial': False}
        defaults.update(aglink_loaded=True, apply_available=True, operation_phase='complete',
                        channels=[{'tag': 'PLC.Tags.Sample', 'rw_dir': 2,
                                   'existing_channel': False, 'create_variable': True}],
                        channels_before_count=0, selected_count=1, planned_channels_added=1,
                        planned_variables_created=1, existing_channels_preserved=0,
                        selected_existing_bindings_preserved=0)
        if importing:
            defaults.update(bindings_verified=True, tree_published=True, variables_created=1, batch_size=2000,
                            channels_added=1, channels_after_count=1, bound_channels_after_count=1)
        return self.receipt(operation, **(defaults | fields))

    def s7plus_catalog(self, *names, **overrides):
        devices = [
            dict(name='Network', ui_module='Tcp.ui', is_tag_device=False),
            dict(name='Sibling', ui_module='FreeTag.ui', is_tag_device=True),
            *(dict(name=name, ui_path='Drivers/Siemens_S7-Plus.Tag.9.ui', is_tag_device=True)
              for name in names),
        ]
        fields = dict(device_count=len(devices), total_device_count=len(devices),
                      devices=devices, write_attempted=False)
        return self.receipt(stu.DEVICE_CATALOG_COMMAND, **(fields | overrides))

    def test_s7plus_selector_recognizes_plus_sign_and_ignores_backup_siblings(self):
        catalog = self.s7plus_catalog('Target', 'Backup')
        target, backup = catalog['devices'][-2:]
        target['ui_path'] = r'Drivers\Siemens_S7+.Tag.9.UI'
        del backup['ui_path']
        backup['ui_module'] = 'Siemens_S7Plus.Tag.9.ui.bak'
        for op in stu.DEVICE_S7PLUS_COMMANDS:
            with self.subTest(op=op):
                self.assertEqual(stu.select_tag_device(catalog, op), 'Target')
        backup['ui_module'] = 'Siemens_S7Plus.Tag.9.ui'
        with self.assertRaises(ValueError):
            stu.select_tag_device(catalog, stu.DEVICE_S7PLUS_PLAN_COMMAND)

    def test_s7plus_selector_never_imports_from_backup_or_directory_name(self):
        spec = self.page_spec({'cache_file': self.s7plus_source()})
        for driver in ('Siemens_S7Plus.Tag.9.ui.bak', 'Siemens_S7+.Tag.9.UI.BAK', 'S7Plus/Other.ui'):
            with self.subTest(driver=driver):
                catalog = self.s7plus_catalog('Only')
                catalog['devices'][-1]['ui_path'] = driver
                self.queue.submit.reset_mock()
                self.queue.submit.return_value = catalog
                with self.assertRaises(ValueError):
                    self.execute(stu.DEVICE_S7PLUS_IMPORT_COMMAND, spec=spec)
                self.queue.submit.assert_called_once()
                self.assertEqual(self.queue.submit.call_args.args[0]['op'], stu.DEVICE_CATALOG_COMMAND)

    def test_s7plus_plan_probe_uses_read_only_catalog_before_selecting_unique_device(self):
        plan = stu.DEVICE_S7PLUS_PLAN_COMMAND
        receipt = self.s7plus_receipt(plan, status='driver_probed', aglink_loaded=False, apply_available=False)
        self.queue.submit.side_effect = [self.s7plus_catalog(self.s7plus_device), receipt]
        self.assertEqual(self.execute(plan), receipt)
        self.assertEqual(stu.exit_status(receipt), 0)
        expected = {
            'device': self.s7plus_device, 'import_all': True, 'include_udts': False,
            'skip_existing_channels': True, 'auto_create_variables': True, 'bind_variables': True,
        }
        identity = {
            'expected_project': str(self.project), 'expected_engine_family': 'McgsStu',
            'expected_process_id': 17, 'expected_ui_thread_id': 34, 'expected_creation_filetime': 1234567890,
        }
        query, submit = self.queue.submit.call_args_list
        self.assertEqual(query.args[0], dict(identity, op=stu.DEVICE_CATALOG_COMMAND))
        self.assertNotEqual(query.args[1], 'stu-request')
        self.assertEqual(query.args[2], 9)
        self.assertEqual(submit.args, (dict(identity, op=plan, options=expected), 'stu-request', 9))

    def test_freetag_empty_device_selects_only_the_matching_driver(self):
        op = stu.DEVICE_FREETAG_IMPORT_COMMAND
        options = {'device': '', 'xml_path': str(self.root / 'input.xml'), 'compile': False, 'save': True}
        catalog = self.s7plus_catalog('Peer')
        catalog['devices'][1].update(name='-Line B', ui_module='AM600.Free_Tag.3.ui')
        result = self.receipt(op, read_only=False, status='imported_and_saved',
                              device='-Line B', full_path=['-Line B'],
                              native_result_may_be_partial=False, xml_loaded_and_parsed=True, tag_tree_updated=True)
        self.queue.submit.side_effect = [catalog, result]
        self.assertEqual(self.execute(op, spec=self.page_spec(options)), result)
        lookup, write = self.queue.submit.call_args_list
        self.assertEqual(lookup.args[0]['op'], stu.DEVICE_CATALOG_COMMAND)
        self.assertEqual(write.args[0]['op'], op)
        self.assertEqual(write.args[0]['options'], dict(options, device='-Line B'))

    def test_s7plus_empty_device_resolves_only_after_verified_catalog(self):
        spec = self.page_spec({'device': '', 'cache_file': self.s7plus_source()})
        op = stu.DEVICE_S7PLUS_IMPORT_COMMAND
        receipt = self.s7plus_receipt(op, status='imported_unsaved')
        self.queue.submit.side_effect = [self.s7plus_catalog(self.s7plus_device), receipt]
        self.assertEqual(self.execute(op, spec=spec), receipt)
        query, submit = self.queue.submit.call_args_list
        self.assertEqual(query.args[0]['op'], stu.DEVICE_CATALOG_COMMAND)
        self.assertEqual(submit.args[0]['op'], op)
        self.assertEqual(submit.args[0]['options']['device'], self.s7plus_device)
        self.assertEqual(submit.args[0]['expected_engine_sha256'], self.connection.engine_sha)

    def test_s7plus_ambiguous_incomplete_or_wrong_session_catalog_never_submits_import(self):
        spec = self.page_spec({'cache_file': self.s7plus_source()})
        for case, catalog in (
            ('none', self.s7plus_catalog()),
            ('multiple', self.s7plus_catalog('Left', 'Right')),
            ('duplicate', self.s7plus_catalog('Sibling')),
            ('truncated', self.s7plus_catalog('Left', total_device_count=10)),
            ('other project', self.s7plus_catalog('Left', project_path=str(self.root / 'other.MCS'))),
            ('other process', self.s7plus_catalog('Left', creation_filetime=111)),
            ('attempted write', self.s7plus_catalog('Left', write_attempted=True)),
        ):
            with self.subTest(case=case):
                self.queue.submit.reset_mock()
                self.queue.submit.return_value = catalog
                with self.assertRaises(ValueError):
                    self.execute(stu.DEVICE_S7PLUS_IMPORT_COMMAND, spec=spec)
                self.queue.submit.assert_called_once()
                self.assertEqual(self.queue.submit.call_args.args[0]['op'], stu.DEVICE_CATALOG_COMMAND)

    def test_s7plus_project_session_and_archive_extensions_passthrough(self):
        for suffix in ('.ap14', '.AP15_1', '.ap35_2', '.Als25', '.ams30_1', '.ZAP21', '.zap42_3'):
            with self.subTest(suffix=suffix):
                source = self.s7plus_source('新建 工程' + suffix)
                for op in stu.DEVICE_S7PLUS_COMMANDS:
                    spec = self.page_spec({'project_file': source, 'device': self.s7plus_device})
                    request = self.connection.request(op, self.project, spec=spec)
                    self.assertEqual(request['options']['project_file'], source)
                    self.assertEqual(request['options']['device'], self.s7plus_device)
                    self.assertNotIn('cache_file', request['options'])
        self.queue.submit.assert_not_called()

    def test_s7plus_plan_cli_preserves_exact_filter_and_normalizes_paths(self):
        plan = stu.DEVICE_S7PLUS_PLAN_COMMAND
        directory = self.root / 'TIA'
        project_source = self.s7plus_source('项目.ap20')
        options = {
            'device': '设备1', 'project_file': str(directory / '..' / '项目.ap20'),
            'cache_out': str(self.root / 'temp.aglink'), 'include_udts': True, 'skip_existing_channels': False,
            'path_prefixes': ['PLC."DB.设备"[0]', 'PLC.温度'],
        }
        spec = self.page_spec(options)
        self.queue.submit.return_value = self.s7plus_receipt(plan, device='设备1', status='planned')
        with patch.object(stu, 'bind', return_value=(self.layout, self.queue)), patch('builtins.print'):
            status = stu.main(['--connection', str(self.connection_file), plan, '--project',
                               str(self.project), '--spec', str(spec)])
        self.assertEqual(status, 0)
        request = self.queue.submit.call_args.args[0]
        self.assertEqual(request['options'], {
            **options, 'project_file': project_source, 'import_all': True,
            'auto_create_variables': True, 'bind_variables': True,
        })
        self.queue.submit.assert_called_once()

    def test_s7plus_import_cli_preserves_exact_tags_and_attests_engine(self):
        operation = stu.DEVICE_S7PLUS_IMPORT_COMMAND
        options = {
            'cache_file': self.s7plus_source(), 'device': self.s7plus_device,
            'tags': [{'tag': 'CPU-02."配方.一"[0]', 'var_name': '配方_一'}, {'tag': 'CPU-02.启动', 'rw_dir': 1}],
        }
        spec = self.page_spec(options)
        channels = [dict(row, existing_channel=False, create_variable=True) for row in options['tags']]
        self.queue.submit.return_value = self.s7plus_receipt(
            operation, status='imported_unsaved', channels=channels, selected_count=2, planned_channels_added=2,
            planned_variables_created=2, variables_created=2, channels_added=2, channels_after_count=2,
            bound_channels_after_count=2)
        with patch.object(stu, 'bind', return_value=(self.layout, self.queue)), patch('builtins.print'):
            status = stu.main(['--connection', str(self.connection_file), operation, '--project',
                               str(self.project), '--spec', str(spec)])
        self.assertEqual(status, 0)
        request = self.queue.submit.call_args.args[0]
        self.assertEqual(request['expected_engine_sha256'], 'b' * 64)
        self.assertEqual(request['options'], {
            **options, 'import_all': True, 'include_udts': False,
            'skip_existing_channels': True, 'auto_create_variables': True, 'bind_variables': True,
            'batch_size': 2000, 'save': False,
        })
        self.queue.submit.assert_called_once()

    def test_s7plus_import_accepts_batch_size_boundaries_and_explicit_flags(self):
        for size in (1, 12000, 0x7fffffff):
            with self.subTest(size=size):
                options = {
                    'cache_file': self.s7plus_source(), 'import_all': True,
                    'auto_create_variables': False, 'bind_variables': False, 'save': True, 'batch_size': size,
                }
                request = self.connection.request(stu.DEVICE_S7PLUS_IMPORT_COMMAND, self.project,
                                                  spec=self.page_spec(options))
                self.assertEqual(request['options'], {
                    'include_udts': False, 'skip_existing_channels': True, **options,
                })

    def test_s7plus_import_rejects_noninteger_and_out_of_range_batch_sizes(self):
        source = {'cache_file': self.s7plus_source(), 'import_all': True}
        for size in (0, 1 << 31, -1, 1.0, True, '2000', None):
            with self.subTest(size=size), self.assertRaisesRegex(ValueError, 'batch_size'):
                self.execute(stu.DEVICE_S7PLUS_IMPORT_COMMAND, spec=self.page_spec(dict(source, batch_size=size)))
        self.queue.submit.assert_not_called()

    def test_s7plus_rejects_unknown_and_wrong_scope_fields(self):
        cases = (
            (stu.DEVICE_S7PLUS_PLAN_COMMAND, {'symbols': []}),
            (stu.DEVICE_S7PLUS_PLAN_COMMAND, {'batch_size': 10}),
            (stu.DEVICE_S7PLUS_PLAN_COMMAND, {'save': False}),
            (stu.DEVICE_S7PLUS_PLAN_COMMAND, {'compile': False}),
            (stu.DEVICE_S7PLUS_IMPORT_COMMAND, {'xml_path': str(self.root / 'plc.xml')}),
            (stu.DEVICE_S7PLUS_PLAN_COMMAND, []),
        )
        for operation, options in cases:
            with self.subTest(operation=operation, options=options), self.assertRaisesRegex(ValueError, 'Unsupported option'):
                self.execute(operation, spec=self.page_spec(options))
        self.queue.submit.assert_not_called()

    def test_s7plus_rejects_nonboolean_flags_and_invalid_device_names(self):
        source = {'cache_file': self.s7plus_source(), 'import_all': True}
        for flag in ('import_all', 'include_udts', 'skip_existing_channels', 'auto_create_variables',
                     'bind_variables', 'save'):
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, flag):
                self.execute(stu.DEVICE_S7PLUS_IMPORT_COMMAND, spec=self.page_spec({**source, flag: 1}))
        for name in (' ', '\t', '设备\0', None, 0):
            with self.subTest(device=name), self.assertRaisesRegex(ValueError, 'device'):
                self.execute(stu.DEVICE_S7PLUS_PLAN_COMMAND, spec=self.page_spec({'device': name}))
        self.queue.submit.assert_not_called()

    def test_s7plus_rejects_relative_invalid_and_conflicting_paths(self):
        project, cache = self.s7plus_source('a.ap20'), self.s7plus_source('a.aglink')
        cases = (
            ('project_file', {'project_file': 'relative.ap20'}),
            ('cache_file', {'cache_file': 'relative.agl'}),
            ('cache_out', {'cache_out': 'relative.aglink'}),
            ('project_file', {'project_file': self.s7plus_source('a.zap21.tmp')}),
            ('project_file', {'project_file': self.s7plus_source('a.ap21_')}),
            ('existing file', {'project_file': str(self.root / 'missing.zap21')}),
            ('.aglink', {'cache_file': str(self.root / 'a.agl')}),
            ('existing file', {'cache_file': str(self.root / 'missing.aglink')}),
            ('cache_file', {'cache_file': None}),
            ('project_file', {'project_file': project + '\0'}),
            ('mutually exclusive', {'project_file': project, 'cache_file': cache}),
            ('requires an input source', {'cache_out': cache}),
            ('differ from the input source', {'cache_file': cache, 'cache_out': cache}),
            ('new .aglink', {'project_file': project, 'cache_out': cache}),
            ('existing directory', {'project_file': project,
                                     'cache_out': str(self.root / 'missing' / 'out.aglink')}),
        )
        for reason, options in cases:
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, reason):
                self.execute(stu.DEVICE_S7PLUS_PLAN_COMMAND, spec=self.page_spec(options))
        self.queue.submit.assert_not_called()

    def test_s7plus_rejects_missing_source_or_disabled_selection(self):
        plan, operation = stu.DEVICE_S7PLUS_COMMANDS
        source = {'cache_file': self.s7plus_source()}
        cases = (
            (operation, {'import_all': True}, 'one source'),
            (plan, {'tags': [{'tag': 'A'}]}, 'one source'),
            (plan, {**source, 'import_all': False}, 'sources require'),
            (operation, {**source, 'import_all': False}, 'sources require'),
        )
        for command, options, reason in cases:
            with self.subTest(command=command, options=options), self.assertRaisesRegex(ValueError, reason):
                self.execute(command, spec=self.page_spec(options))
        self.queue.submit.assert_not_called()

    def test_s7plus_rejects_invalid_filter_rows_and_system_variable_names(self):
        source = {'cache_file': self.s7plus_source()}
        cases = (
            ('path_prefixes', 'A', 'path_prefixes'),
            ('path_prefixes', [], 'path_prefixes'),
            ('path_prefixes', ['PLC.', 'PLC'], 'unique'),
            ('path_prefixes', ['...'], 'non-empty'),
            ('path_prefixes', ['PLC.\0'], 'path_prefixes'),
            ('path_prefixes', [True], 'path_prefixes'),
            ('tags', ['A'], 'tag must be an object'),
            ('tags', [{'native_type': 1, 'tag': 'A'}], 'tag must be an object'),
            ('tags', [{'var_name': 'A'}], 'tag must be non-empty'),
            ('tags', [{'tag': 'A'}, {'tag': 'A'}], 'unique'),
            ('tags', [{'tag': 'A', 'var_name': '$Internal'}], 'var_name'),
            ('tags', [{'tag': 'A', 'var_name': ''}], 'var_name'),
            ('tags', [{'tag': 'A', 'var_name': None}], 'var_name'),
            ('tags', [{'tag': 'A', 'var_name': '𠀀' * 129}], 'var_name'),
            ('tags', [{'tag': 'A\nB'}], 'tag must be non-empty'),
        )
        for key, value, reason in cases:
            with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, reason):
                self.execute(stu.DEVICE_S7PLUS_PLAN_COMMAND, spec=self.page_spec({**source, key: value}))
        self.queue.submit.assert_not_called()

    def test_s7plus_explicit_empty_selection_never_expands_to_all(self):
        source = {'cache_file': self.s7plus_source(), 'tags': []}
        for op in stu.DEVICE_S7PLUS_COMMANDS:
            for overrides in ({}, {'import_all': True}, {'import_all': False}):
                with self.subTest(op=op, overrides=overrides):
                    if op == stu.DEVICE_S7PLUS_IMPORT_COMMAND:
                        with self.assertRaisesRegex(ValueError, 'empty tags'):
                            self.connection.request(op, self.project, spec=self.page_spec(source | overrides))
                        continue
                    request = self.connection.request(op, self.project, spec=self.page_spec(source | overrides))
                    self.assertEqual(request['options']['tags'], [])
                    self.assertIs(request['options']['import_all'], False)
        self.queue.submit.assert_not_called()

    def test_s7plus_distinct_channels_can_share_user_variables(self):
        for first, second in (('A', 'a'), ('@共享', '@共享'), ('!通信状态', '!通信状态'), ('𠀀' * 128, '备用')):
            tags = [{'tag': 'Line-A.Tags.T.X', 'var_name': first}, {'tag': 'Line-A.Tags.T.Y', 'var_name': second}]
            spec = self.page_spec({'cache_file': self.s7plus_source(), 'tags': tags})
            for op in stu.DEVICE_S7PLUS_COMMANDS:
                with self.subTest(op=op, first=first):
                    options = self.connection.request(op, self.project, spec=spec)['options']
                    self.assertEqual(options['tags'], tags)
                    self.assertTrue(options['bind_variables'])
        self.queue.submit.assert_not_called()

    def test_s7plus_accepts_prefix_and_tag_union_and_requires_binding_for_aliases(self):
        options = {'cache_file': self.s7plus_source(), 'path_prefixes': ['PLC.Blocks'],
                   'tags': [{'tag': 'PLC.Tags.B', 'var_name': 'B'}]}
        plan = stu.DEVICE_S7PLUS_PLAN_COMMAND
        request = self.connection.request(plan, self.project, spec=self.page_spec(options))
        self.assertEqual(request['options']['path_prefixes'], options['path_prefixes'])
        self.assertEqual(request['options']['tags'], options['tags'])
        with self.assertRaisesRegex(ValueError, 'var_name requires bind_variables'):
            self.execute(plan, spec=self.page_spec(dict(options, bind_variables=False)))
        self.queue.submit.assert_not_called()

    def test_s7plus_wire_selects_all_by_default_and_validates_direction(self):
        plan = stu.DEVICE_S7PLUS_PLAN_COMMAND
        source = {'cache_file': self.s7plus_source()}
        request = self.connection.request(plan, self.project, spec=self.page_spec(source))
        self.assertIs(request['options']['import_all'], True)
        for value in (0, 1, 2):
            selected = [{'tag': 'PLC.Tags.Sample', 'rw_dir': value}]
            request = self.connection.request(plan, self.project, spec=self.page_spec({**source, 'tags': selected}))
            self.assertEqual(request['options']['tags'], selected)
            self.assertIs(request['options']['import_all'], True)
        for value in (True, False, -1, 1.0, 3, "0", None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'rw_dir'):
                self.connection.request(plan, self.project,
                                        spec=self.page_spec({**source, 'tags': [{'tag': 'A', 'rw_dir': value}]}))

    def test_s7plus_rejects_native_direction_and_batch_mismatch(self):
        operation = stu.DEVICE_S7PLUS_IMPORT_COMMAND
        source = self.s7plus_source()
        spec = self.page_spec({'device': self.s7plus_device, 'cache_file': source, 'batch_size': 200,
                               'tags': [{'tag': 'PLC.Tags.Sample', 'rw_dir': 0}]})
        self.queue.submit.return_value = self.s7plus_receipt(operation, status='imported_unsaved')
        result = self.execute(operation, spec=spec)
        self.assertEqual(result['mismatches'], ['channels.rw_dir', 'batch_size'])
        self.assertEqual(result['native_receipt'], self.queue.submit.return_value)

    def test_s7plus_spec_rejects_duplicate_json_fields_including_nested_fields(self):
        spec = self.root / 'duplicate.json'
        cases = (
            ('{"import_all":true,"import_all":false}', 'import_all'),
            ('{"tags":[{"tag":"one","tag":"two"}]}', 'tag'),
        )
        for payload, field in cases:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'Duplicate S7Plus JSON field: ' + field):
                spec.write_text(payload, encoding='utf-8-sig')
                self.execute(stu.DEVICE_S7PLUS_PLAN_COMMAND, spec=spec)
        self.queue.submit.assert_not_called()

    def test_s7plus_plan_checks_receipt_read_only_and_attempted_write(self):
        operation = stu.DEVICE_S7PLUS_PLAN_COMMAND
        self.queue.submit.return_value = self.s7plus_receipt(operation, status='planned', read_only=False)
        mismatch = self.execute(operation, spec=self.page_spec({'device': self.s7plus_device}))
        self.assertEqual(mismatch['mismatches'], ['read_only'])
        self.assertFalse(mismatch['automatic_retry'])
        self.assertEqual(stu.exit_status(mismatch), 1)
        issue = self.s7plus_receipt(operation, status='planned', write_attempted=True)
        self.assertEqual(stu.exit_status(issue), 2)

    def test_s7plus_import_preserves_partial_receipt_and_rejects_unattested_outcomes(self):
        operation = stu.DEVICE_S7PLUS_IMPORT_COMMAND
        spec = self.page_spec({'device': self.s7plus_device, 'cache_file': self.s7plus_source(), 'import_all': True})
        receipt = self.s7plus_receipt(operation, status='imported_unsaved')
        self.assertEqual(stu.exit_status(dict(receipt, native_result_may_be_partial=True)), 2)
        self.assertEqual(stu.exit_status(dict(receipt, status='starting')), 2)
        self.assertEqual(stu.exit_status(dict(receipt, operation_phase='create_channels')), 2)
        self.assertEqual(stu.exit_status(dict(receipt, variables_created=0)), 2)
        self.assertEqual(stu.exit_status(dict(receipt, channels_after_count=2)), 2)
        self.queue.submit.return_value = dict(receipt, engine_sha256='x' * 64)
        result = self.execute(operation, spec=spec)
        self.assertEqual(result['mismatches'], ['engine_sha256'])
        self.assertEqual(result['native_receipt'], self.queue.submit.return_value)
        self.assertFalse(result['automatic_retry'])
        self.queue.submit.assert_called_once()

    def test_s7plus_qualified_target_uses_path_and_leaf_receipt(self):
        op = stu.DEVICE_S7PLUS_IMPORT_COMMAND
        data = dict(cache_file=self.s7plus_source(), device="LAN/-dev", cpu="CPU-02", allow_dirty=True,
                    root_aliases={"CPU-02": "校验.2"}, reuse_existing_obj=True, compile=False)
        response = self.s7plus_receipt(op, status="imported_unsaved", device="-Dev", full_path=["lan", "-Dev"],
                                       channels=[dict(tag="校验.2.Tags.Sample", project_key="CPU-02", rw_dir=2,
                                                      existing_channel=False, create_variable=True)],
                                       root_aliases=data["root_aliases"], live_project_key="CPU-02",
                                       selected_project_keys=["CPU-02"])
        self.queue.submit.return_value = response
        self.assertEqual(self.execute(op, spec=self.page_spec(data)), response)
        self.queue.submit.return_value = dict(response, full_path=["Bus", "-Dev"])
        self.assertIn("device", self.execute(op, spec=self.page_spec(data))["mismatches"])

    def test_s7plus_n10_overlapping_roots_use_native_project_key_for_each_leaf(self):
        roots = {"A/CPU": "Line-A", "B/CPU": "Line-A.Blocks"}
        tags = ["Line-A.Blocks.DB.Run", "Line-A.Blocks.Blocks.DB.Run"]
        cache = self.s7plus_source()
        for op in (stu.DEVICE_S7PLUS_PLAN_COMMAND, stu.DEVICE_S7PLUS_IMPORT_COMMAND):
            for index, cpu in enumerate(roots):
                with self.subTest(op=op, cpu=cpu):
                    options = dict(device="PLC", cache_file=cache, import_all=True, cpu=cpu, root_aliases=roots)
                    row = dict(tag=tags[index], project_key=cpu, rw_dir=2, existing_channel=False, create_variable=True)
                    status = "planned" if op == stu.DEVICE_S7PLUS_PLAN_COMMAND else "imported_unsaved"
                    receipt = self.s7plus_receipt(op, device="PLC", status=status, channels=[row],
                                                  selected_project_keys=[cpu], live_project_key=cpu, root_aliases=roots)
                    self.queue.submit.return_value = receipt
                    self.assertEqual(self.execute(op, spec=self.page_spec(options)), receipt)
                    wire = self.queue.submit.call_args.args[0]["options"]
                    self.assertEqual((wire["cpu"], wire["root_aliases"], wire["import_all"]), (cpu, roots, True))
                    other = list(roots)[1 - index]
                    for changes in (dict(channels=[dict(row, project_key=other, tag=tags[1-index])]),
                                    dict(channels=[{k: v for k, v in row.items() if k != "project_key"}]),
                                    dict(selected_project_keys=[other]), dict(live_project_key=other)):
                        self.queue.submit.reset_mock()
                        self.queue.submit.return_value = dict(receipt, **changes)
                        failure = self.execute(op, spec=self.page_spec(options))
                        self.assertIs(failure["ok"], False)
                        self.assertIn("channels.project_key", failure["mismatches"])
                        self.assertIs(failure["automatic_retry"], False)
                        self.queue.submit.assert_called_once()

    def test_s7plus_n20_full_device_path_is_segmented_and_verified(self):
        op = stu.DEVICE_S7PLUS_PLAN_COMMAND
        path = ["Bus", "COM2", "PLC"]
        spec = dict(device="Bus/COM2/PLC", full_path=path, cache_file=self.s7plus_source())
        response = self.s7plus_receipt(op, status="planned", device="PLC", full_path=path)
        self.queue.submit.return_value = response
        self.assertEqual(self.execute(op, spec=self.page_spec(spec)), response)
        self.assertEqual(self.queue.submit.call_args.args[0]["options"]["full_path"], path)
        for wrong in (["Bus/COM2", "PLC"], ["COM2", "PLC"], ["Bus", "COM1", "PLC"], None):
            self.queue.submit.return_value = dict(response, full_path=wrong)
            self.assertIn("full_path", self.execute(op, spec=self.page_spec(spec))["mismatches"])
        self.queue.submit.reset_mock()
        for wrong in ([], None, ["COM1", "PLC"], "COM2/PLC"):
            with self.assertRaises(ValueError):
                self.execute(op, spec=self.page_spec(dict(spec, full_path=wrong)))
        self.queue.submit.assert_not_called()

    def test_n20_detach_validates_parent_on_each_removed_channel(self):
        op = stu.DEVICE_CHANNEL_DELETE_COMMAND
        path = ["COM2", "PLC"]
        spec = dict(device="COM2/PLC", full_path=path, channels=["X", "Y"], save=False)
        removed = [dict(device="PLC", full_path=path, tag_name=t) for t in spec["channels"]]
        response = self.receipt(op, device="PLC", full_path=path, removed_channels=removed,
                                read_only=False, write_attempted=True, status="deleted_unsaved")
        self.queue.submit.return_value = response
        self.assertEqual(self.execute(op, spec=self.page_spec(spec)), response)
        self.assertEqual(self.queue.submit.call_args.args[0]["options"], spec)
        self.queue.submit.return_value = dict(response, removed_channels=[
            removed[0], dict(removed[1], full_path=["COM1", "PLC"])])
        failure = self.execute(op, spec=self.page_spec(spec))
        self.assertIn("removed_channels.full_path", failure["mismatches"])
        self.assertIs(failure["automatic_retry"], False)
        self.queue.submit.reset_mock()
        for changes in (dict(full_path=[]), dict(full_path=["COM1", "PLC"]), dict(save=True)):
            with self.assertRaises(stu.DeleteSpecError):
                self.execute(op, spec=self.page_spec(dict(spec, **changes)))
        self.queue.submit.assert_not_called()

    def test_empty_selection_requires_unchanged_read_only_receipt(self):
        receipt = self.s7plus_receipt(stu.DEVICE_S7PLUS_IMPORT_COMMAND, status="no_changes", read_only=True,
                                      tree_published=False, write_attempted=False, channels=[], selected_count=0,
                                      planned_variables_created=0, planned_channels_added=0, variables_created=0,
                                      channels_added=0, channels_after_count=0, bound_channels_after_count=0)
        self.assertEqual(stu.exit_status(receipt), 0)
        self.assertNotEqual(stu.exit_status(dict(receipt, write_attempted=True)), 0)

    def test_s7plus_import_rejects_unexpected_device_or_save_result(self):
        operation = stu.DEVICE_S7PLUS_IMPORT_COMMAND
        spec = self.page_spec({'device': self.s7plus_device, 'cache_file': self.s7plus_source(), 'import_all': True})
        receipt = self.s7plus_receipt(operation, status='imported_and_saved', saved=True, device='设备1')
        self.queue.submit.return_value = receipt
        result = self.execute(operation, spec=spec)
        self.assertEqual(result['mismatches'], ['device', 'saved'])
        self.assertEqual(result['native_receipt'], receipt)
        self.assertEqual(stu.exit_status(receipt), 0)
        self.assertEqual(stu.exit_status(dict(receipt, bindings_verified=False)), 2)
        self.queue.submit.assert_called_once()

    def test_s7plus_import_timeout_uses_request_result_without_replay(self):
        operation = stu.DEVICE_S7PLUS_IMPORT_COMMAND
        spec = self.page_spec({'device': self.s7plus_device, 'cache_file': self.s7plus_source(), 'import_all': True})
        state = {'request_id': 'stu-request', 'queue_request_sha256': 'd' * 64}
        self.queue.submit.side_effect = QueueTimeout(state)
        first = self.execute(operation, spec=spec)
        self.assertEqual(self.queue.submit.call_args.args[0]['op'], operation)
        self.assertEqual(first['transport_state'], state)
        self.assertFalse(first['automatic_retry'])
        receipt = self.s7plus_receipt(operation, status='imported_unsaved')
        self.queue.read_existing_result.return_value = {
            'ok': True, 'status': 'correlated_response_observed', 'result': receipt,
        }
        correlated = self.execute('request-result', request_sha256='d' * 64)
        self.assertEqual(correlated['result'], receipt)
        self.assertEqual(stu.exit_status(correlated), 0)
        self.queue.read_existing_result.assert_called_once_with('stu-request', 'd' * 64)
        self.queue.submit.assert_called_once()

    def test_project_save_checks_clean_dirty_flags_after_save(self):
        self.queue.submit.return_value = self.receipt(
            stu.PROJECT_SAVE_COMMAND, read_only=False, status='project_saved',
            native_result_may_be_partial=False, device_dirty_after=False, data_dirty_after=False, root_dirty_after=False,
        )
        result = self.execute(stu.PROJECT_SAVE_COMMAND, spec=self.page_spec({'save_device': True}))
        self.assertEqual(stu.exit_status(result), 0)
        self.assertEqual(stu.exit_status(dict(result, device_dirty_after=True)), 2)
        with self.assertRaisesRegex(ValueError, 'project-save'):
            self.execute(stu.PROJECT_SAVE_COMMAND, spec=self.page_spec({'unknown': True}))


if __name__ == '__main__':
    unittest.main()
