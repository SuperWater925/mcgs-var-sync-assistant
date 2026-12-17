"""Checks for the OEM-observed standard-button data object actions."""

from test_factory_data import requires_templates
import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'scripts/native'), str(ROOT / 'assets/pro-3.5-cli/scripts')]

from control_factory import edit_control, make_control, new_group, primitive_record, record
from mcgs_file import create_data, edit_data, inspect_controls, inspect_data, project_family
from mcs_button_control import ButtonArchive
from native_format import archive, window

MODES = {
    'set_one': (0x80000000, 0, 0),
    'set_zero': (0x80000001, 0, 0),
    'toggle': (0x80000002, 0, 0),
    'press_one_release_zero': (0, 0x80000003, 1),
    'press_zero_release_one': (0, 0x80000004, 1),
}
EMPTY_ID = 0xffffffff
VARIABLES = {'Probe': {'id': 17, 'kind': 1}, 'Other': {'id': 23, 'kind': 1}}
NEUTRAL = {'mode': 'none', 'stage': None, 'variable': None, 'id': None, 'binding_status': 'none'}


class StandardButtonActionReadback(unittest.TestCase):
    def test_readback_keeps_phase_and_legacy_fields_independent(self):
        standard = primitive_record('button')
        button = ButtonArchive.parse(standard)
        phases = button.metadata.properties
        phases.flags_down.items[7] = 0x80000002
        phases.texts_down.items[7].value = '变量探针'
        phases.ids_down.items[7] = 17
        phases.ids_up.items[7] = 23
        button.action_modes.items[7] = 4
        button.action_texts.items[7].value = '独立旧字段'
        button.action_ids.items[7] = 31
        record = button.to_record()
        before = record.payload

        result, = inspect_controls([(record.type_id, record.payload)])

        self.assertEqual(result['button_data_object_action'], {
            'slot_index': 7,
            'down': {'flags_raw_uint32': 0x80000002, 'text': '变量探针', 'id_raw_uint32': 17},
            'up': {'flags_raw_uint32': 0, 'text': '', 'id_raw_uint32': 23},
            'legacy': {'mode_raw_uint32': 4, 'text': '独立旧字段', 'id_raw_uint32': 31},
        })
        self.assert_unknown(result, 'Unsupported native button data object action preimage')
        self.assertEqual(record.payload, before)

    def test_inspection_reports_unsupported_action_array_size(self):
        button = ButtonArchive.parse(primitive_record('button'))
        button.metadata.properties.flags_up.items.pop()
        record = button.to_record()

        result, = inspect_controls([(record.type_id, record.payload)])

        self.assertNotIn('button_data_object_action', result)
        self.assertIn('eight entries', result['button_data_object_action_unavailable'])
        self.assert_unknown(result, 'eight entries')

    def test_inspection_reports_opaque_button_semantics(self):
        result, = inspect_controls([(0x5027, b'')])
        self.assertEqual(result['properties'], 'opaque')
        self.assert_unknown(result, 'Unsupported common control')

    def assert_unknown(self, result, reason):
        semantics = result['button_data_object_action_semantics']
        self.assertIn(reason, semantics['reason'])
        self.assertEqual({key: value for key, value in semantics.items() if key != 'reason'}, {
            'mode': 'unknown', 'stage': None, 'variable': None, 'id': None, 'binding_status': 'unknown',
        })

    def assert_semantics(self, result, mode, name, ident, binding_status, *, stage=None):
        if stage is None:
            stage = 'press' if MODES[mode][0] else 'release'
        self.assertEqual(result['button_data_object_action_semantics'], {
            'mode': mode, 'stage': stage, 'variable': name, 'id': ident, 'binding_status': binding_status,
        })

    def assert_action(self, button, mode, name, ident):
        down, legacy, paired = MODES[mode]
        self.assertEqual(button.data_object_action_slot(), {
            'slot_index': 7,
            'down': {'flags_raw_uint32': down, 'text': name if down else '', 'id_raw_uint32': EMPTY_ID},
            'up': {'flags_raw_uint32': 0, 'text': '', 'id_raw_uint32': ident if down else EMPTY_ID},
            'legacy': {'mode_raw_uint32': legacy, 'text': name if legacy else '',
                       'id_raw_uint32': ident if legacy else EMPTY_ID},
        })
        self.assertEqual(button.metadata.properties.action_parameters[0], paired)

    def test_new_controls_write_the_five_observed_pro_modes(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                kind, payload = make_control({
                    'type': 'button', 'name': 'NativeAction', 'bounds': [10, 10, 90, 50],
                    'data_object_action': {'mode': mode, 'variable': 'Probe'},
                }, VARIABLES)
                self.assert_action(ButtonArchive.parse(record(kind, payload)), mode, 'Probe', 17)
                result, = inspect_controls([(kind, payload)])
                self.assert_semantics(result, mode, 'Probe', 17, 'unverified')

    @requires_templates('Stu')
    def test_stu_project_factory_and_existing_edit_use_current_boolean_ids(self):
        modes = list(MODES)
        names = [f'Action{index}' for index in range(len(modes))]
        controls = [
            {'type': 'button', 'name': name, 'bounds': [10, 10 + 50 * index, 110, 50 + 50 * index],
             'data_object_action': {'mode': mode, 'variable': 'Probe'}}
            for index, (name, mode) in enumerate(zip(names, modes, strict=True))
        ]
        controls.append({'type': 'button', 'name': 'Neutral', 'bounds': [10, 260, 110, 300]})
        data = create_data({
            'variables': [{'name': name, 'type': 'boolean', 'initial': '0'} for name in ('Probe', 'Other')],
            'pages': [{'name': 'Buttons', 'controls': controls}],
        }, 'Stu')
        self.assertEqual(project_family(data), 'Stu')
        before = copy.deepcopy(data)
        observed = inspect_data(data)
        ids = {row['name']: row['id'] for row in observed['variables'] if row['kind'] == 1}
        self.assertNotEqual(ids['Probe'], ids['Other'])
        page, = observed['pages']
        for item, mode in zip(page['controls'][:-1], modes, strict=True):
            self.assert_semantics(item, mode, 'Probe', ids['Probe'], 'verified')
        self.assertEqual(page['controls'][-1]['button_data_object_action_semantics'], NEUTRAL)
        _, original_records, _ = window(archive(data['WndUser']['rows'][0]['lbObjects']))
        for (kind, payload), mode in zip(original_records[:-1], modes, strict=True):
            self.assert_action(ButtonArchive.parse(record(kind, payload)), mode, 'Probe', ids['Probe'])

        replacement_modes = modes[1:] + modes[:1]
        data = edit_data(data, {'pages': [{'id': page['id'], 'controls': [
            {'name': item['name'], 'sha256': item['sha256'],
             'edits': {'data_object_action': {'mode': mode, 'variable': 'Other'}}}
            for item, mode in zip(page['controls'][:-1], replacement_modes, strict=True)
        ]}]})
        _, edited_records, _ = window(archive(data['WndUser']['rows'][0]['lbObjects']))
        for (kind, payload), mode in zip(edited_records[:-1], replacement_modes, strict=True):
            self.assert_action(ButtonArchive.parse(record(kind, payload)), mode, 'Other', ids['Other'])
        updated_page, = inspect_data(data)['pages']
        for item, mode in zip(updated_page['controls'][:-1], replacement_modes, strict=True):
            self.assert_semantics(item, mode, 'Other', ids['Other'], 'verified')
        self.assertEqual(updated_page['controls'][-1]['button_data_object_action_semantics'], NEUTRAL)
        self.assertEqual(edited_records[-1], original_records[-1])
        self.assertEqual({name for name in data if data[name] != before[name]}, {'WndUser'})

    def test_group_children_share_boolean_catalogue(self):
        child = make_control({
            'type': 'button', 'name': 'Child', 'bounds': [10, 10, 90, 50],
            'data_object_action': {'mode': 'toggle', 'variable': 'Probe'},
        }, VARIABLES)
        group = new_group('Group', [0, 0, 100, 60], [child], 'Pro')

        result, = inspect_controls([group], variables=VARIABLES)

        result_child, = result['children']
        self.assert_semantics(result_child, 'toggle', 'Probe', 17, 'verified')

    def test_action_mode_and_binding_status_are_independent(self):
        button = ButtonArchive.parse(primitive_record('button'))
        operation = {'mode': 'toggle', 'variable': 'Probe'}
        button.set_data_object_action(operation, VARIABLES)
        source = button.to_record()

        for catalogue in ({}, {'Probe': {'id': 23, 'kind': 1}}, {'Probe': {'id': 17, 'kind': 2}}):
            with self.subTest(catalogue=catalogue):
                result, = inspect_controls([(source.type_id, source.payload)], variables=catalogue)
                self.assert_semantics(result, 'toggle', 'Probe', 17, 'mismatch')

        button.metadata.properties.ids_up.items[7] = EMPTY_ID
        unresolved = button.to_record()
        result, = inspect_controls([(unresolved.type_id, unresolved.payload)], variables=VARIABLES)
        self.assert_semantics(result, 'toggle', 'Probe', None, 'unresolved')
        self.assertEqual(result['button_data_object_action']['up']['id_raw_uint32'], EMPTY_ID)
        with self.assertRaisesRegex(ValueError, 'Existing native button action variable identity differs'):
            button.set_data_object_action(operation, VARIABLES)

    def test_empty_flags_with_dirty_binding_are_unknown(self):
        button = ButtonArchive.parse(primitive_record('button'))
        button.action_ids.items[7] = 17
        source = button.to_record()

        result, = inspect_controls([(source.type_id, source.payload)], variables=VARIABLES)

        self.assertEqual(result['button_data_object_action']['legacy']['id_raw_uint32'], 17)
        self.assert_unknown(result, 'Inactive native button action fields are not empty')

    def test_switching_modes_clears_only_the_old_action_and_rebinds(self):
        standard = primitive_record('button')
        for before in MODES:
            for after in MODES:
                with self.subTest(before=before, after=after):
                    added = edit_control(standard.type_id, standard.payload, {
                        'data_object_action': {'mode': before, 'variable': 'Probe'},
                    }, VARIABLES, family='Pro')
                    changed = edit_control(standard.type_id, added, {
                        'data_object_action': {'mode': after, 'variable': 'Other'},
                    }, VARIABLES, family='Pro')
                    updated = ButtonArchive.parse(record(standard.type_id, changed))
                    self.assert_action(updated, after, 'Other', 23)
                    same = edit_control(standard.type_id, changed, {
                        'data_object_action': {'mode': after, 'variable': 'Other'},
                    }, VARIABLES, family='Pro')
                    self.assertEqual(same, changed)

    def test_action_preserves_unrelated_slots_scripts_and_safety_bytes(self):
        initial = ButtonArchive.parse(primitive_record('button'))
        p = initial.metadata.properties
        p.flags_down.items[1] = 1
        p.texts_down.items[1].value = 'OtherPage'
        p.press_script.value = 'Existing=1'
        p.press_compiled.value = b'private press cache'
        initial.release_script.value = 'Existing=0'
        initial.release_compiled.value = b'private release cache'
        initial.safety_mode = 1
        initial.caption_words[0] = 10000
        source = initial.to_record()
        changed = edit_control(source.type_id, source.payload, {
            'data_object_action': {'mode': 'press_one_release_zero', 'variable': 'Probe'},
        }, VARIABLES, family='Pro')
        observed = ButtonArchive.parse(record(source.type_id, changed))
        self.assert_action(observed, 'press_one_release_zero', 'Probe', 17)
        observed.action_modes.items[7] = 0
        observed.action_texts.items[7].value = ''
        observed.action_ids.items[7] = EMPTY_ID
        observed.metadata.properties.action_parameters[0] = 0
        self.assertEqual(observed.to_bytes(), source.payload)

    def test_replaces_observed_legacy_release_only_pro_preimages(self):
        for legacy_mode, mode in ((0x80000000, 'set_one'), (0x80000001, 'set_zero')):
            with self.subTest(legacy_mode=legacy_mode):
                button = ButtonArchive.parse(primitive_record('button'))
                button.action_modes.items[7] = legacy_mode
                button.action_texts.items[7].value = 'Probe'
                button.action_ids.items[7] = 17
                source = button.to_record()
                result, = inspect_controls([(source.type_id, source.payload)], variables=VARIABLES)
                self.assert_semantics(result, mode, 'Probe', 17, 'verified', stage='release')
                changed = edit_control(source.type_id, source.payload, {
                    'data_object_action': {'mode': 'press_one_release_zero', 'variable': 'Other'},
                }, VARIABLES, family='Pro')
                self.assert_action(ButtonArchive.parse(record(source.type_id, changed)),
                                   'press_one_release_zero', 'Other', 23)

    def test_rejects_unproved_preimage_nonboolean_binding_and_wrong_family(self):
        standard = primitive_record('button')
        requested = {'data_object_action': {'mode': 'toggle', 'variable': 'Probe'}}
        with self.assertRaisesRegex(ValueError, 'verified product family'):
            edit_control(standard.type_id, standard.payload, requested, VARIABLES, family='Other')
        with self.assertRaisesRegex(ValueError, 'existing Boolean variable'):
            edit_control(standard.type_id, standard.payload, requested,
                         {'Probe': {'id': 17, 'kind': 2}}, family='Pro')
        old = ButtonArchive.parse(standard)
        old.metadata.properties.flags_up.items[7] = 0x80000002
        unsupported = old.to_record()
        with self.assertRaisesRegex(ValueError, 'Unsupported native button data object action preimage'):
            edit_control(unsupported.type_id, unsupported.payload, requested, VARIABLES, family='Pro')


if __name__ == '__main__':
    unittest.main()
