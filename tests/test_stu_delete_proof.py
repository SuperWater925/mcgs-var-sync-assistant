"""Released Stu data-delete-batch protocol. No editor, connection or queue."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from uuid import uuid4

from engine.adapters.hmi.stu_delete_proof import validate_delete, validate_targets
from engine.adapters.hmi.stu_inventory import business_edges
from engine.adapters.hmi.mcgs_stu_freetag import _FreeTagSession, DRIVER
from engine.ir.models import BindingConfig


def delete_receipt(variables, channels, device, *, inventory=None, channel_indices=None):
    """Business fields only. The caller supplies its own project and session envelope."""
    listed = inventory[0] if inventory is not None else channels
    indices = {c[0]: n for n, c in enumerate(listed)}
    kinds = {c[2]: c[3] for c in channels}
    if inventory is not None:
        kinds.update({ident: v[1] for ident, v in inventory[1].items()})
    count = len(inventory[1]) if inventory is not None else 4 + len(variables)
    return dict(
        op="data-delete-batch", ok=True, request_id="test-" + uuid4().hex,
        queue_request_sha256="a" * 64, operation_phase="complete", status="deleted_unsaved",
        read_only=False, write_attempted=True, native_action_executed=True, native_result_may_be_partial=False,
        automatic_retry=False, saved=False, project_closed=False, project_reopened=False,
        remaining_device_edges=0, dangling_bindings=[], external_references=[],
        registered_incoming_edges=[dict(source="MCGS.设备窗口." + device, target="MCGS.数据对象." + name)
                                   for name in sorted({c[1] for c in channels})],
        survivor_ids_verified=True, survivor_channel_identity_verified=True,
        device_module_dirty=bool(channels), data_module_dirty=True, root_module_dirty=True,
        data_vector_count_before=count, data_view_vector_count_before=count,
        total_data_count_after=count - len(variables),
        removed_variables=[dict(v, native_type=kinds.get(v["native_id"], 2)) for v in variables],
        removed_channels=[dict(device=device, tag_name=path, var_name=name, vector_index=indices[path],
                               ch_index=(channel_indices or {}).get(path, indices[path]))
                          for path, name, *_ in channels],
        elapsed_ms=12.731,
    )


class DeleteProofTests(unittest.TestCase):
    def setUp(self):
        self.device = "设备0"
        self.variables = [{"name": "旧温度", "native_id": 17}, {"name": "保留字尾_", "native_id": 9},
                          {"name": "前次导入残留", "native_id": 41}]
        self.channels = [("PLC.Blocks.温区.Temp", "旧温度", 17, 2, 2),
                         ("PLC.Tags.状态.允许", "保留字尾_", 9, 1, 0),
                         ("PLC.Blocks.温区.TempCopy", "旧温度", 17, 2, 2)]
        self.indices = {row[0]: n + 4 for n, row in enumerate(self.channels)}
        self.inventory = ([("PLC.Blocks.Mode", "模式", 15, 1, 2)] + self.channels,
                          {17: ("旧温度", 2, ""), 15: ("模式", 1, ""), 9: ("保留字尾_", 1, ""),
                           41: ("前次导入残留", 3, "")}, [])
        self.proof = dict(inventory=self.inventory, channel_indices=self.indices)
        self.receipt = delete_receipt(self.variables, self.channels, self.device, **self.proof)

    def check(self, result):
        validate_delete(result, self.variables, self.channels, self.device, **self.proof)

    def test_native_order_multiple_bindings_and_unbound_scalar(self):
        self.receipt["removed_variables"].reverse()
        self.receipt["removed_channels"].reverse()
        self.check(self.receipt)
        orphan = self.variables[-1:]
        standalone = delete_receipt(orphan, [], self.device, **self.proof)
        self.assertFalse(standalone["device_module_dirty"])
        validate_delete(standalone, orphan, [], self.device, **self.proof)

    def test_scalar_edge_requires_verified_device_and_exact_target(self):
        source, root = "MCGS.设备窗口.设备0", "MCGS.数据对象.旧温度"
        state = dict(target_linker=root, first_reference_linker=source, status=1)
        for owner, suffix, valid in ((source, ".PV.Value", False), (source, "", True),
                                     (source, "设定.PV", False), (source, ".", False),
                                     (source, "..PV", False), ("MCGS.设备窗口.设备1", ".PV", False),
                                     ("MCGS.用户窗口.设备0", ".PV", False)):
            with self.subTest(owner=owner, suffix=suffix):
                edges = [dict(source=owner, target=root + suffix)]
                graph = dict(before_reference=state, registered_incoming_edges=edges)
                response = dict(self.receipt, registered_incoming_edges=edges)
                self.assertTrue(business_edges(graph, self.device, "旧温度", verified_binding=False))
                self.assertEqual(business_edges(graph, self.device, "旧温度", verified_binding=True),
                                 () if valid else (owner,))
                if valid:
                    self.check(response)
                else:
                    with self.assertRaisesRegex(ValueError, "未授权"):
                        self.check(response)
        graph = dict(before_reference=state, registered_incoming_edges=[
            dict(source=source, target=root + ".PV"), dict(source="画面1", target=root)])
        self.assertIn("画面1", business_edges(graph, self.device, "旧温度", verified_binding=True))

    def test_independent_dotted_scalar_is_neither_parent_nor_suffix(self):
        rows = [("Tag" + str(i), name, i, 2, 2) for i, name in enumerate(("A", "B", "A.B"), 1)]
        inventory = (rows, {r[2]: (r[1], 2, "") for r in rows}, [])
        for row in rows:
            targets = [dict(name=row[1], native_id=row[2])]
            result = delete_receipt(targets, [row], self.device, inventory=inventory)
            result["registered_incoming_edges"][0]["target"] = "Data.A.B"
            if row[1] == "A.B":
                validate_delete(result, targets, [row], self.device, inventory=inventory)
            else:
                with self.assertRaisesRegex(ValueError, "未授权"):
                    validate_delete(result, targets, [row], self.device, inventory=inventory)

    def test_only_original_selected_channels_can_be_removed(self):
        for table, field, bad in (
            ("removed_variables", "name", "旧温"),
            ("removed_variables", "native_id", 1897),
            ("removed_variables", "native_id", "17"),
            ("removed_variables", "native_type", 3),
            ("removed_variables", "native_type", True),
            ("removed_channels", "device", "设备1"),
            ("removed_channels", "tag_name", "PLC.Blocks.Mode"),
            ("removed_channels", "var_name", "模式"),
            ("removed_channels", "ch_index", -2),
            ("removed_channels", "ch_index", 0),
            ("removed_channels", "vector_index", True),
            ("removed_channels", "vector_index", 0),
        ):
            with self.subTest(field=field, bad=bad):
                row = deepcopy(self.receipt)
                row[table][0][field] = bad
                with self.assertRaisesRegex(ValueError, "禁止重放"):
                    self.check(row)
        for table in ("removed_variables", "removed_channels"):
            rows = self.receipt[table]
            for replacement in (rows[:2], rows + rows, [rows[1], *rows[1:]], None):
                with self.assertRaisesRegex(ValueError, "禁止重放"):
                    self.check(dict(self.receipt, **{table: replacement}))

    def test_all_receipt_guards_are_mandatory(self):
        flags = ("ok", "write_attempted", "native_action_executed", "survivor_ids_verified",
                 "survivor_channel_identity_verified", "read_only", "automatic_retry",
                 "native_result_may_be_partial", "saved", "project_closed", "project_reopened")
        for field in flags:
            for replacement in (None, not self.receipt[field], int(self.receipt[field])):
                with self.subTest(field=field, value=replacement), self.assertRaisesRegex(ValueError, "禁止重放"):
                    self.check(dict(self.receipt, **{field: replacement}))
        foreign = [{"source": "MCGS.用户窗口.温区1测量", "target": "MCGS.数据对象.旧温度"}]
        for key, bad in dict(
            request_id="", queue_request_sha256="x"*64, op="device-channel-delete", native_outcome_unknown=True,
            operation_phase="delete_device_channels", status="preflight_refused", project_saved=True,
            data_vector_count_before=5, data_view_vector_count_before=2, total_data_count_after=True,
            dangling_bindings=["模式"], external_references=foreign, remaining_device_edges=False,
            registered_incoming_edges=foreign, remaining_edges_detail=foreign,
        ).items():
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "禁止重放"):
                self.check(dict(self.receipt, **{key: bad}))

    def test_preflight_protects_system_status_hidden_and_peer_bindings(self):
        for name in ("inputstime", "INPUTETIME", "InputUser1", "InputUser2", "设备0_通讯状态", "设备1_通信状态"):
            with self.subTest(name=name):
                self.assertIsNone(validate_targets([dict(name=name, native_id=2)], [], self.device))
        for name in ("$Input", "$时钟"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_targets([dict(name=name, native_id=2)], [], self.device)
        for ident in (True, "5", 0xffffffff, -1):
            with self.assertRaises(ValueError):
                validate_targets([dict(name="旧温度", native_id=ident)], [], self.device)
        for extra in (dict(name="旧温度", native_id=1), dict(name="other", native_id=9)):
            with self.assertRaises(ValueError):
                validate_targets(self.variables + [extra], self.channels, self.device)
        with self.assertRaises(ValueError):
            validate_targets(self.variables, self.channels[:-1], self.device, **self.proof)
        indices = dict(self.indices)
        indices[self.channels[0][0]] = -2
        with self.assertRaisesRegex(ValueError, "通讯状态"):
            validate_targets(self.variables, self.channels, self.device, channel_indices=indices)
        self.inventory[2].append(("设备B", "Unknown.ui", [dict(var_name="旧温度", tag_name="X")]))
        with self.assertRaisesRegex(ValueError, "设备B"):
            validate_targets(self.variables, self.channels, self.device, **self.proof)

    def test_installed_client_pure_schema_round_trip(self):
        # Parse exactly what the shipped business client accepts, with no
        # Connection.read(), bind(), CLI main() or editor process.
        from engine.adapters.hmi.mcgs_stu import StuBridge
        scripts = StuBridge.SCRIPT.parent / "scripts"
        if not (scripts / "stu_native_client.py").is_file():
            return
        program = """
import json, sys
sys.path.insert(0, sys.argv[1])
import stu_native_client as cli
payload, receipt = json.load(sys.stdin)
op = 'data-delete-batch'
assert cli.validate_delete_spec(op, json.dumps(payload)) == payload
assert cli.delete_receipt_matches(receipt, op)
for key in ('save', 'force_referenced'):
    try: cli.validate_delete_spec(op, json.dumps(dict(payload, **{key: True})))
    except cli.DeleteSpecError: pass
    else: raise AssertionError(key)
assert cli.validate_delete_spec('device-channel-delete', json.dumps({
    'device':'设备0', 'channels':['PLC.Tags.状态.允许'], 'save':False}))['save'] is False
"""
        spec = dict(variables=self.variables, delete_bound_channels=True, force_referenced=False, save=False)
        run = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", program, str(scripts)],
                             input=json.dumps([spec, self.receipt]), capture_output=True, timeout=10,
                             encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(run.returncode, 0, run.stderr)


class FreeTagVectorTests(unittest.TestCase):
    def setUp(self):
        self.status = dict(tag_name="通讯状态", var_name="设备0_通讯状态", var_type=1, vector_index=0,
                           ch_index=-2, data_type=-1, rw_dir=0)
        self.old = dict(tag_name="Application.GVL.Old", var_name="旧温度", var_type=2, vector_index=1,
                        ch_index=17, data_type=3, rw_dir=2)
        self.new = dict(tag_name="Application.GVL.New", var_name="新温度", var_type=2, vector_index=2,
                        ch_index=22, data_type=3, rw_dir=2)

    def snapshot(self, rows, *, xml=None, retiring=()):
        dev = dict(name="设备0", ui_path=DRIVER + ".ui", is_tag_device=True, channels=rows,
                   channel_count=len(rows), bound_channel_count=sum(bool(r["var_name"]) for r in rows))
        device = dict(devices=[dev], device_count=1, total_device_count=1, read_only=True)
        records = [dict(name=r["var_name"], native_id=10+i, index=i, native_type=r["var_type"])
                   for i, r in enumerate(rows) if r["var_name"]]
        if xml is None:
            xml = {c["tag_name"]: dict(kind=2, tcode=3, type_name="INT") for c in [self.old, self.new]}
        session = SimpleNamespace(binding=BindingConfig(hmi_device=dev["name"]),
                                  device=dev["name"], xml=xml, _call=lambda *a, **kw: device,
                                  _verify_ui=lambda *a, **kw: None, data_catalog=lambda: dict(records=records))
        result = _FreeTagSession.snapshot(session, retiring_channels=retiring)
        self.assertEqual(session.native_channel_count, len(rows))
        return result

    def test_status_excluded_from_xml_but_counted_and_preserved_for_native_import(self):
        before = self.snapshot([self.status, self.old])
        self.assertEqual([c.hmi_var_name for c in before[0]], ["旧温度"])
        self.assertIn("设备0_通讯状态", before[1])
        specs = [{"name": "新温度"}]
        _FreeTagSession.verify(before, self.snapshot([self.status, self.old, self.new]), specs)
        for status, old in ((dict(self.status, rw_dir=2), self.old), (self.status, dict(self.old, ch_index=3))):
            with self.assertRaises(ValueError):
                _FreeTagSession.verify(before, self.snapshot([status, old, self.new]), specs)

    def test_missing_from_xml_keeps_original_identity_and_requires_matching_approval(self):
        from engine.adapters.hmi.mcgs_stu_bridge import _approved_edges
        rows = [self.status, self.old]
        channels, *_ = self.snapshot(rows, xml={})
        edge = self.old["tag_name"], "旧温度", 11, 2, 2
        self.assertEqual(_approved_edges(channels, [edge]), {edge})
        self.assertFalse(_approved_edges(channels, [(self.old["tag_name"], "旧温度", 12, 2, 2)]))
        self.assertEqual(self.snapshot(rows, xml={}, retiring=[edge])[0], channels)

    def test_status_name_independent_from_device_and_optional_binding(self):
        for alias in ("非系统", ""):
            status = dict(self.status, tag_name="另一个槽名", var_name=alias, var_type=2)
            channels, variables, protected = self.snapshot([status, self.old])
            self.assertEqual([ch.hmi_var_id for ch in channels], [11])
            self.assertEqual(alias in variables, bool(alias))
            self.assertEqual(protected[-2], status)

    def test_reject_invalid_status_duplicate_or_unproven_channel_indices(self):
        for rows in ([self.status, self.old, dict(self.new, ch_index=17)],
                     [self.status, dict(self.old, vector_index=0)],
                     [self.status, dict(self.old, ch_index=-1)],
                     [self.status, dict(self.old, ch_index=True)],
                     [dict(self.status, var_type=3), self.old],
                     [dict(self.status, ch_index=-3), self.old],
                     [self.status, dict(self.old, ch_index=-2)]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.snapshot(rows)
