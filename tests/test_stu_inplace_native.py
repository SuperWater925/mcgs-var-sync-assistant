"""Stu v2 queue proofs. No editor connection or native command execution."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock
from uuid import uuid4

from engine.adapters.hmi.stu_inplace import rename_one, valid_name, validate_detach


def _envelope(op):
    return dict(ok=True, op=op, request_id="test-" + uuid4().hex, queue_request_sha256="a" * 64,
                native_result_may_be_partial=False, automatic_retry=False)


def detach_receipt(device, channels, indices, before):
    positions = {ch[0]: pos for pos, ch in enumerate(before[0])}
    return dict(
        _envelope("device-channel-delete"), status="deleted_unsaved", operation_phase="complete",
        project_closed=False, project_reopened=False, read_only=False, native_action_executed=True,
        saved=False, write_attempted=True, survivor_channel_identity_verified=True, survivor_ids_verified=True,
        device_module_dirty=True, data_module_dirty=False, root_module_dirty=True,
        remaining_device_edges=0, registered_incoming_edges=[], dangling_bindings=[], external_references=[],
        removed_variables=[],
        removed_channels=[dict(device=device, tag_name=path, var_name=name, vector_index=positions[path],
                               ch_index=indices[path]) for path, name, *_ in channels])


def _variable(record):
    return dict({"unit": "", "initial_text": "", "comment": ""}, **record)


def _reference(name):
    return dict(target_linker="MCGS.数据对象." + name, first_reference_linker="", status=0)


def reference_receipt(record):
    return dict(_envelope("data-reference-inspect"), read_only=True, record=_variable(record),
                before_reference=_reference(record["name"]), registered_incoming_edges=[])


def rename_receipt(record, new_name):
    old = record["name"]
    return dict(
        _envelope("data-rename-referenced"), record=dict(_variable(record), name=new_name),
        read_only=False, operation_phase="complete", status="applied_and_saved",
        before_reference=_reference(old), old_reference_after=_reference(old),
        after_reference=_reference(new_name), registered_incoming_edges=[],
        old_name=old, new_name=new_name, completed_count=1, write_attempted=True,
        complete_registered_graph_preserved=True, data_module_saved=True, project_saved=True,
        native_root_save_return=1, native_data_module_save_return=True, root_save_verified=True,
        unselected_native_records_verified=True, original_active_view_preserved=True)


class NativeInplace(unittest.TestCase):
    def setUp(self):
        self.device = "设备0"
        self.channels = [("PLC.Blocks.一.aaaa", "aaaa", 7, 2, 2), ("PLC.Blocks.一.bbbb", "bbbb", 9, 1, 0)]
        self.before = ([("通讯状态", "设备0_通讯状态", 4, 2, 2)] + self.channels,
                       {4: ("设备0_通讯状态", 2, ""), 7: ("aaaa", 2, "测温"), 9: ("bbbb", 1, "")}, [])
        self.indices = {"通讯状态": -2, self.channels[0][0]: 12, self.channels[1][0]: 18}
        self.detach = detach_receipt(self.device, self.channels, self.indices, self.before)
        self.row = dict(name="aaaa", index=1, native_id=7, native_type=2, comment="测温",
                        initial_text="0", unit="℃")
        self.inspect = reference_receipt(self.row)
        self.renamed = rename_receipt(self.row, "dddd")
        self.args = dict(old_name="aaaa", new_name="dddd", native_id=7, index=1, kind=2)

    def bridge(self):
        b = Mock(expected="c" * 64)
        b.references.return_value = deepcopy(self.inspect)
        b._call.return_value = deepcopy(self.renamed)
        return b

    def validate(self, receipt):
        validate_detach(receipt, self.device, self.channels, self.indices, self.before)

    def test_detach_checks_exact_native_and_vector_indices_without_scalar_counts(self):
        self.detach["removed_channels"].reverse()
        self.validate(self.detach)
        for key, value in dict(tag_name=self.channels[0][0], device="设备1", var_name="aaaa",
                               vector_index=1, ch_index=12).items():
            r = deepcopy(self.detach)
            r["removed_channels"][0][key] = value
            with self.subTest(field=key), self.assertRaises(ValueError):
                self.validate(r)
        for key, value in dict(removed_variables=[self.row], remaining_device_edges=False,
                               survivor_ids_verified=False, survivor_channel_identity_verified=False,
                               data_module_dirty=True, automatic_retry=True, project_closed=True,
                               project_reopened=True, saved=True, op="data-delete-batch",
                               registered_incoming_edges=[{}], dangling_bindings=[{}],
                               queue_request_sha256="", request_id="", operation_phase="partial").items():
            with self.subTest(field=key), self.assertRaises(ValueError):
                self.validate(dict(self.detach, **{key: value}))

    def test_protected_and_peer_bindings_are_not_detachable(self):
        status = self.before[0][:1]
        with self.assertRaises(ValueError):
            validate_detach(detach_receipt(self.device, status, self.indices, self.before),
                            self.device, status, self.indices, self.before)
        self.before[2].append(("其他设备", "unknown", [dict(var_name="AAAA")]))
        with self.assertRaisesRegex(ValueError, "其他设备"):
            self.validate(self.detach)

    def test_detach_retained_alias_proves_only_selected_physical_rows(self):
        path, name, ident, kind, rw = self.channels[0]
        peer = (path + ".Peer", name, ident, kind, rw)
        self.before[0].append(peer)
        self.before[2].append(("Peer", "custom", [dict(var_name=name)]))
        self.indices[peer[0]] = 30
        vectors = {path: 31, peer[0]: 78}
        for chosen in ([self.channels[0]], [self.channels[0], peer]):
            receipt = detach_receipt(self.device, chosen, self.indices, self.before)
            for row in receipt["removed_channels"]:
                row["vector_index"] = vectors[row["tag_name"]]
            validate_detach(receipt, self.device, chosen, self.indices, self.before,
                            retained={ident}, vectors=vectors)
            receipt["removed_channels"][0]["vector_index"] += 1
            with self.assertRaises(ValueError):
                validate_detach(receipt, self.device, chosen, self.indices, self.before,
                                retained={ident}, vectors=vectors)

    def test_dotnet_identifier_categories_and_utf16(self):
        for name in ["A", "_", "中文_123", "e\u0301", "_\u0661", "字" * 256,
                     "𠀀" * 128, "𐐀", "Ⅷ", "a²", "a" * 65, "设备0_通讯状态"]:
            self.assertTrue(valid_name(name), name)
        for name in [None, "", "a" * 257, "1x", "a\n", "a.b", "\u0301a", "𠀀" * 128 + "a",
                     "a\ud800", "a\u200d", "a b"]:
            self.assertFalse(valid_name(name), repr(name))

    def test_exact_zero_consumer_rename_does_not_pin_old_sha_after_saving(self):
        b = self.bridge()
        self.assertEqual(rename_one(b, **self.args), self.renamed)
        b.references.assert_called_once_with(var_id=7, name="aaaa", native_type=2)
        b._call.assert_called_once_with("data-rename-referenced", spec=dict(
            name="aaaa", native_id=7, native_type=2, after="dddd", expected_reference=_reference("aaaa")))
        self.assertEqual([call[0] for call in b.mock_calls], ["pin", "references", "pin", "_call"])

    def test_before_failures_never_reach_write(self):
        for arg in [dict(old_name="$InputUser1"), dict(new_name="$通讯状态"), dict(new_name="AAAA"),
                    dict(new_name="a b"), dict(new_name="X" * 257), dict(index=True), dict(native_id=-1),
                    dict(kind=True), dict(index=2), dict(native_id=8)]:
            b = self.bridge()
            with self.subTest(arg=arg), self.assertRaises(ValueError):
                rename_one(b, **dict(self.args, **arg))
            b._call.assert_not_called()
        b = self.bridge()
        b.references.return_value["registered_incoming_edges"] = [dict(source="画面1", target="aaaa")]
        with self.assertRaisesRegex(ValueError, "画面1"):
            rename_one(b, **self.args)
        b._call.assert_not_called()

    def test_missing_or_wrong_rename_proof_halts_before_next_native_step(self):
        for key, value in dict(status="partial", completed_count=True, old_name="bbbb", new_name="eeee",
                               project_saved=False, native_root_save_return=True, data_module_saved=False,
                               root_save_verified=False, original_active_view_preserved=False,
                               project_reopened=True, native_result_may_be_partial=True, strategy_consumer={},
                               after_reference=_reference("aaaa"), registered_incoming_edges=[{}],
                               request_id=self.inspect["request_id"], old_reference_after={},
                               complete_registered_graph_preserved=False,
                               unselected_native_records_verified=False).items():
            b = self.bridge()
            b._call.return_value[key] = value
            with self.subTest(field=key), self.assertRaises(ValueError):
                rename_one(b, **self.args)
            self.assertIs(b._uncertain, True)
            b._call.assert_called_once()
        for key, value in dict(index=2, native_id=5, native_type=1, name="aaaa", unit="", comment="",
                               initial_text="1").items():
            b = self.bridge()
            b._call.return_value["record"][key] = value
            with self.subTest(field=key), self.assertRaises(ValueError):
                rename_one(b, **self.args)

    def test_installed_cli_schema_without_connection(self):
        from engine.adapters.hmi.mcgs_stu import StuBridge
        scripts = StuBridge.SCRIPT.parent / "scripts"
        if not (scripts / "stu_native_client.py").is_file():
            return
        b = self.bridge()
        rename_one(b, **self.args)
        detach = dict(device=self.device, channels=[row[0] for row in self.channels], save=False)
        spec = b._call.call_args.kwargs["spec"]
        inspect = {k: spec[k] for k in ("name", "native_id", "native_type")}
        payload = [(detach, self.detach), (inspect, self.inspect), (spec, self.renamed)]
        program = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import stu_native_client as cli
for spec, result in json.load(sys.stdin):
    op = result["op"]
    if op == "device-channel-delete":
        assert cli.validate_delete_spec(op, json.dumps(spec)) == spec
        assert cli.delete_receipt_matches(result, op)
    else:
        p = Path("spec.json")
        p.write_text(json.dumps(spec), encoding="utf-8")
        assert cli.reference_specification(p, op) == spec
        assert cli.reference_receipt_matches(result, op, spec)
"""
        with tempfile.TemporaryDirectory() as temp:
            proc = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", program, str(scripts)],
                                  cwd=temp, input=json.dumps(payload), capture_output=True, timeout=10,
                                  encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(proc.returncode, 0, proc.stderr)
