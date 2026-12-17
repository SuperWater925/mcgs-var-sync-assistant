"""Stu online delete specification, request, and receipt verification tests."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import stu_native_client as stu


CHANNEL = 'device-channel-delete'
DATA = 'data-delete-batch'
TAGS = {'device': '设备0', 'channels': ['PLC.Tags.默认变量表.Q13_7', 'PLC.Blocks.数据块_1.Static_10']}
VARIABLES = {'variables': [{'name': '变量甲', 'native_id': 7332}, {'name': '变量乙'}]}


class StuDeleteContractTests(unittest.TestCase):
    def assert_spec_rejected(self, operation, data, expected):
        text = data if isinstance(data, str) else json.dumps(data)
        with self.assertRaises(stu.DeleteSpecError) as ctx:
            stu.validate_delete_spec(operation, text)
        self.assertEqual(str(ctx.exception), expected)

    def test_valid_specs_pass(self):
        self.assertEqual(stu.validate_delete_spec(CHANNEL, json.dumps(TAGS)), TAGS)
        self.assertEqual(stu.validate_delete_spec(DATA, json.dumps(VARIABLES)), VARIABLES)
        full_data = dict(VARIABLES, delete_bound_channels=True, force_referenced=False, save=False)
        self.assertEqual(stu.validate_delete_spec(DATA, json.dumps(full_data)), full_data)

    def test_system_variables(self):
        for name in ('$Sys', '$InputUser1'):
            with self.subTest(name=name):
                self.assert_spec_rejected(DATA, {'variables': [{'name': 'v'}, {'name': name}]}, 'system_variable')

    def test_status_and_reserved_looking_labels_need_native_identity(self):
        variables = {'variables': [{'name': name} for name in ('InputSTime', 'InputETime', 'InputUser1',
                                                               'inputUSER2', '!通信状态', '@通讯状态')]}
        channels = dict(TAGS, channels=['Cell.Tags.x', '通讯状态'])
        self.assertEqual(stu.validate_delete_spec(DATA, json.dumps(variables)), variables)
        self.assertEqual(stu.validate_delete_spec(CHANNEL, json.dumps(channels)), channels)

    def test_force_referenced(self):
        for op, data in ((DATA, VARIABLES), (CHANNEL, TAGS)):
            self.assert_spec_rejected(op, dict(data, force_referenced=True), 'force_referenced_not_supported_online')

    def test_save_requested(self):
        for op, data in ((DATA, VARIABLES), (CHANNEL, TAGS)):
            self.assert_spec_rejected(op, dict(data, save=True), 'compile_and_readback_required')

    def test_exact_booleans(self):
        for key in ('force_referenced', 'save', 'delete_bound_channels'):
            for fake in (0, 1, 'false', None):
                with self.subTest(key=key, value=fake):
                    self.assert_spec_rejected(DATA, dict(VARIABLES, **{key: fake}), 'invalid_boolean')

    def test_nonempty_targets(self):
        for value in ([], None, 0, 'x', {}):
            self.assert_spec_rejected(CHANNEL, dict(TAGS, channels=value), 'empty_or_invalid_list')
            self.assert_spec_rejected(DATA, {'variables': value}, 'empty_or_invalid_list')

    def test_invalid_names(self):
        for name in ('', ' \t', 'a\0b', '\ud800', 'x\x7f', 1, None):
            self.assert_spec_rejected(CHANNEL, dict(TAGS, device=name), 'bad_name')
            self.assert_spec_rejected(CHANNEL, dict(TAGS, channels=[name]), 'bad_name')
            self.assert_spec_rejected(DATA, {'variables': [{'name': name}]}, 'bad_name')

    def test_casefolded_duplicates(self):
        self.assert_spec_rejected(CHANNEL, dict(TAGS, channels=['tagA', 'Taga']), 'duplicate_target')
        self.assert_spec_rejected(DATA, {'variables': [{'name': 'a'}, {'name': 'A', 'native_id': 5}]}, 'duplicate_target')

    def test_native_id_duplicates(self):
        self.assert_spec_rejected(DATA, {'variables': [{'name': 'x', 'native_id': 8}, {'name': 'y', 'native_id': 8}]},
                                  'duplicate_target')

    def test_invalid_native_id(self):
        for value in (True, False, '5', None, -1, 0xffffffff, 0x100000000, 7.0):
            self.assert_spec_rejected(DATA, {'variables': [{'name': 'a', 'native_id': value}]}, 'invalid_id')

    def test_duplicate_keys_even_in_items(self):
        self.assert_spec_rejected(DATA, '{"variables":[],"variables":[{"name":"x"}]}', 'duplicate_field')
        self.assert_spec_rejected(DATA, r'{"variables":[{"name":"x","\u006eame":"y"}]}', 'duplicate_field')
        self.assert_spec_rejected(CHANNEL, '{"device":"d","channels":["a"],"save":true,"save":false}', 'duplicate_field')

    def test_unknown_missing_or_wrong_fields(self):
        for data in ({}, [], {'variables': ['x']}, {'variables': [{}]}, dict(VARIABLES, op='overwrite'),
                     {'variables': [{'name': 'x', 'extra': 'bad'}]}):
            self.assert_spec_rejected(DATA, data, 'bad_fields')
        for data in ({'device': 'd'}, {'channels': ['a']}, dict(TAGS, delete_bound_channels=True)):
            self.assert_spec_rejected(CHANNEL, data, 'bad_fields')

    def test_bad_numbers(self):
        for value in ('NaN', 'Infinity', '-Infinity'):
            self.assert_spec_rejected(DATA, '{"variables":[{"name":"x","native_id":' + value + '}]}', 'bad_number')

    def test_project_is_not_a_spec(self):
        with self.assertRaisesRegex(ValueError, 'invalid_spec_path'):
            stu.delete_specification('mock.MCS', CHANNEL)
        with self.assertRaisesRegex(ValueError, 'invalid_spec_path'):
            stu.delete_specification('mock.mcp', DATA)

    def test_wire_commands_registered_and_pin_engine_sha(self):
        conn = stu.Connection(
            editor=Path(r'C:\McgsStu\Program\McgsSetStu.exe'),
            scope_file=Path(r'C:\Temp\scope.json'),
            scope_sha='a' * 64,
            engine_sha='b' * 64,
            bootstrap_sha='c' * 64,
            process_id=1234,
            thread_id=5678,
            creation_filetime=99999,
        )
        for op, payload in ((CHANNEL, TAGS), (DATA, VARIABLES)):
            self.assertIn(op, stu.COMMANDS)
            with patch.object(Path, 'read_text', return_value=json.dumps(payload)):
                req = conn.request(op, Path(r'C:\Temp\demo.MCS'), spec=Path('spec.json'))
            self.assertEqual(req['op'], op)
            self.assertEqual(req['expected_engine_sha256'], 'b' * 64)
            self.assertEqual(req['options'], payload)

    def test_receipt_exit_status_checks(self):
        good = {
            'op': DATA, 'ok': True, 'status': 'deleted_unsaved', 'read_only': False,
            'write_attempted': True, 'native_action_executed': True,
            'native_result_may_be_partial': False, 'saved': False,
            'project_closed': False, 'project_reopened': False,
            'survivor_ids_verified': True, 'survivor_channel_identity_verified': True,
            'remaining_device_edges': 0, 'dangling_bindings': [],
            'removed_channels': [], 'removed_variables': [{'name': 'v', 'native_id': 5, 'native_type': 2}],
        }
        self.assertEqual(stu.exit_status(good), 0)
        for bad_field, bad_val in (
            ('saved', True),
            ('project_closed', True),
            ('project_reopened', True),
            ('native_result_may_be_partial', True),
            ('survivor_ids_verified', False),
            ('remaining_device_edges', 1),
            ('dangling_bindings', [{'tag': 'x'}]),
        ):
            mutated = dict(good, **{bad_field: bad_val})
            self.assertEqual(stu.exit_status(mutated), 2, bad_field)


if __name__ == '__main__':
    unittest.main()
