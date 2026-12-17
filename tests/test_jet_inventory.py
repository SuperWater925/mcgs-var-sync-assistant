"""Jet 4 reads must be independent of PowerShell, ACE and any editor."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Row
import unittest
from unittest.mock import patch

from tests.external_samples import native_enabled, sample
from tests.stu_samples import four_point_sample
from engine.adapters.hmi import mcgs_pro_bridge, mcgs_stu_bridge
from engine.adapters.hmi.jet_inventory import JetInventory, _tables
from engine.adapters.hmi.mcgs_pro import ProBindingConfig
from engine.adapters.hmi.mcgs_stu_cleanup import (
    McgsStuCleanupBridge, _Archive, _binding_matches,
)
from engine.adapters.hmi.mcgs_stu_freetag import McgsStuFreeTagBridge
from engine.adapters.hmi.stu_inventory import snapshot_full
from engine.core.hmi_reference_scanner import _Index, _bind
from engine.ir.models import BindingConfig, CanonicalTagIR


TABLES = {"System", "WndDevice", "SecurityGroup", "SecurityUser", "Extra", "Stgy"}


class JetReadTests(unittest.TestCase):
    def test_freetag_validation_view_resolves_only_the_status_sentinel(self):
        from dataclasses import dataclass
        from engine.adapters.hmi.stu_bindings import _validation_view

        @dataclass
        class Channel:
            hmi_name: Row
            obj_kind: int = 1
            obj_id: int = 0xffffffff
            bound_flag: int = -1

        @dataclass
        class Device:
            system_channel: Channel
            channels: tuple

        status = Channel(Row(value="设备0_通讯状态"))
        user = Channel(Row(value="设备0_Application_GVL_A"))
        source = Device(status, (user,))
        obj = Row(id=34, kind=1, name=Row(value=status.hmi_name.value))
        validated = _validation_view(source, [obj])
        self.assertEqual(validated.system_channel.obj_id, 34)
        self.assertIs(validated.channels[0], user)
        self.assertEqual((status.obj_id, user.obj_id), (0xffffffff, 0xffffffff))
        for wrong in ([], [Row(id=34, name=obj.name, kind=2)]):
            with self.assertRaisesRegex(ValueError, "通讯状态"):
                _validation_view(source, wrong)

    def test_matching_requires_casefolded_name_and_kind_even_for_temporary_ids(self):
        obj = Row(id=8, kind=1, name=Row(value="设备0_通讯状态"))
        ch = Row(hmi_name=Row(value=obj.name.value), obj_kind=1, obj_id=0xffffffff, bound_flag=-1)
        self.assertTrue(_binding_matches(ch, obj, status=True))
        self.assertFalse(_binding_matches(ch, obj))
        self.assertFalse(_binding_matches(ch, None, status=True))
        ch.bound_flag = 0
        self.assertFalse(_binding_matches(ch, obj, status=True))
        ch.obj_id = 0
        self.assertTrue(_binding_matches(ch, obj))
        self.assertFalse(_binding_matches(ch, Row(id=0, kind=1, name=Row(value="InputSTime"))))
        ch.obj_kind = 2
        self.assertFalse(_binding_matches(ch, obj))
        ch.obj_kind, ch.obj_id, ch.bound_flag = 1, 9, -1
        self.assertFalse(_binding_matches(ch, obj))
        ch.obj_id = 8
        self.assertTrue(_binding_matches(ch, obj))
        for ch.bound_flag in (0, 123):
            self.assertFalse(_binding_matches(ch, obj))
        ch.bound_flag = -1
        obj.name.value = "本地a"
        ch.hmi_name.value = "本地A"
        self.assertTrue(_binding_matches(ch, obj))

    def test_postcommit_verifies_the_status_and_every_pending_binding_again(self):
        archive = _Archive.__new__(_Archive)
        archive.name, archive.other_windows = "设备0", {}
        archive.window = Row(leaves=[])
        archive.ids = {i: Row(id=i, name=Row(value=name), kind=kind)
                       for i, name, kind in ((8, "设备0_通讯状态", 1), (9, "设备0_PLC_A", 2))}
        archive.names = {obj.name.value.casefold(): obj for obj in archive.ids.values()}
        archive.status = Row(hmi_name=Row(value="设备0_通讯状态"), plc_tag=Row(value="通讯状态"),
                             obj_kind=1, obj_id=0xffffffff, bound_flag=-1)
        archive.channels = [Row(hmi_name=Row(value="设备0_PLC_A"), plc_tag=Row(value="PLC.A"),
                                obj_kind=2, obj_id=0, bound_flag=0)]
        index = _Index()
        index.register("InputSTime", 0)
        for obj in archive.ids.values():
            index.register(obj.name.value, obj.id)
        _bind(index, archive.name, [archive.status, *archive.channels])
        self.assertFalse(index.gaps)
        self.assertEqual(index.names["设备0_通讯状态"], ("设备0_通讯状态", 8, True))
        self.assertEqual(index.channels["设备0_plc_a"], {"设备0:PLC.A"})
        self.assertNotIn("inputstime", index.channels)
        proof = dict(removed_var_ids=[], removed_var_names=[], renamed_variables=[])
        result = archive.verify_links(proof)
        self.assertEqual(result["checked_channel_bindings"], 2)
        self.assertTrue(result["zero_dangling_channels"])
        for ch in (archive.status, *archive.channels):
            with self.subTest(tag=ch.plc_tag.value), patch.object(ch.hmi_name, "value", "未绑定"):
                with self.assertRaisesRegex(ValueError, "悬空通道"):
                    archive.verify_links(proof)

    def test_catalogue_rejects_missing_linked_or_duplicate_tables(self):
        rows = [dict(Name=name, Type=1, Id=i) for i, name in enumerate(sorted(TABLES), 3)]
        self.assertEqual(set(_tables(Row(records=lambda _: rows))), TABLES)
        linked = rows + [dict(Name="external", Type=6)]
        self.assertEqual(set(_tables(Row(records=lambda _: linked))), TABLES)
        for bad in ([r for r in rows if r["Name"] != "WndDevice"],
                    rows + rows[:1], rows[:-1] + [dict(rows[-1], Id=3)]):
            with self.assertRaises(ValueError):
                _tables(Row(records=lambda _: bad))

    def test_only_required_archives_or_targeted_references_never_accounts(self):
        rows = [dict(Name=name, Type=1, Id=i) for i, name in enumerate(sorted(TABLES), 3)]
        tables = {r["Id"]: r["Name"] for r in rows}
        seen = []

        def records(number):
            if number == 2:
                return rows
            table = tables[number]
            seen.append(table)
            if table == "System":
                return [dict(strName=name, lbContext=data) for name, data in
                        (("MCGSVER", "Stu".encode("utf-16le")), ("ObjData", b"od"),
                         ("StgyAndTrigger", b"st"), ("Private", b"private"))]
            if table == "WndDevice":
                return [dict(iWndDevID=1, lbObjects=b"wd")]
            return []

        jet = Row(records=records, columns=lambda _: ["lbContext", "lbObjects"])
        modules = dict(mcgs_family=Row(identify_family=lambda version: version),
                       mcgs_native_zip=Row(unpack_if_wrapped=lambda raw: raw))
        with TemporaryDirectory() as work, patch.dict(sys.modules, modules), \
                patch("engine.adapters.hmi.jet_inventory._Jet", return_value=jet):
            path = Path(work) / "copy.MCS"
            path.write_bytes(b"native")
            digest = hashlib.sha256(b"native").hexdigest()
            with self.assertRaisesRegex(ValueError, "前像"):
                JetInventory(path, "0" * 64, "Stu")
            self.assertFalse(seen)
            fast = JetInventory(path, digest, "Stu")
            self.assertEqual(seen, ["System", "WndDevice"])
            self.assertEqual(fast.blob("WndDevice", 1, "lbObjects"), b"wd")
            self.assertEqual(fast.blob("System", "ObjData", "lbContext"), b"od")
            with self.assertRaises(ValueError):
                fast.blob("System", "StgyAndTrigger", "lbContext")
            seen.clear()
            targeted = JetInventory(path, digest, "Stu", references=True)
            self.assertEqual(set(seen), TABLES - {"SecurityGroup", "SecurityUser"})
            self.assertEqual(targeted.blob("System", "StgyAndTrigger", "lbContext"), b"st")
            self.assertNotIn(("System", "Private"), targeted.rows)
            with self.assertRaisesRegex(ValueError, "家族"):
                JetInventory(path, digest, "Pro")


STU = four_point_sample()
FT = sample("FREETAG_PROJECT")
PRO = sample("PRO_BLANK_PROJECT")


def _sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


@unittest.skipUnless(native_enabled(), "需要显式启用原厂副本测试")
class NativeJetReadTests(unittest.TestCase):
    @contextmanager
    def isolated(self, source):
        before = _sha(source)
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"MCGS_PWSH": str(Path(temp) / "no-ps")}):
            copy = Path(temp) / ("只读" + source.suffix)
            shutil.copyfile(source, copy)
            self.assertEqual(_sha(copy), before)
            try:
                yield copy, before
            finally:
                self.assertEqual(_sha(copy), before)
                self.assertEqual(_sha(source), before)

    @unittest.skipUnless(STU.is_file(), "native S7Plus sample required")
    def test_stu_native_status_and_pending_channels_join_by_name(self):
        with self.isolated(STU) as (path, digest):
            binding = BindingConfig(hmi_mode="offline_mcs", plc_cpu="G2_PLC_1", hmi_project_path=str(path))
            tags = [CanonicalTagIR(canonical_key=f"tia::数据块_1.Static_{n}", symbolic_path=f"数据块_1.Static_{n}",
                                   symbol_parts=["数据块_1", f"Static_{n}"], container_name="数据块_1",
                                   container_kind="global_db", access="RW", mcgs_kind=2,
                                   canonical_type="Int16" if n < 4 else "Float32") for n in range(1, 5)]
            channels, variables, refs = snapshot_full(binding, None, tags, digest, path.parent)
            self.assertEqual([c.canonical_key for c in channels], [t.canonical_key for t in tags])
            self.assertEqual([c.canonical_type for c in channels], [t.canonical_type for t in tags])
            self.assertEqual([c.hmi_var_id for c in channels], [9, 10, 11, 12])
            self.assertEqual([c.hmi_var_name for c in channels],
                             [f"设备0_PLC_Blocks_数据块_1_Static_{n}" for n in range(1, 5)])
            self.assertFalse(refs)
            self.assertEqual(len(variables), 9)
            status = next(v for v in variables if v.var_id == 8)
            self.assertEqual(status.var_name, "设备0_通讯状态")
            self.assertTrue(status.is_system)
            self.assertEqual(status.bound_channels, ("通讯状态",))
            from engine.core.unified import plan_inventory
            plan, adopted = plan_inventory(binding, "native-adopt", [], tags, channels, variables, refs)
            self.assertEqual((plan.items, len(adopted)), ([], 4))
            rescan, pending = plan_inventory(binding, "native-rescan", adopted, tags, channels, variables, refs)
            self.assertEqual((rescan.items, pending), ([], []))
            full = McgsStuCleanupBridge(work_root=path.parent).read_offline(
                binding, reference_names=[status.var_name, channels[0].hmi_var_name])
            self.assertEqual(full.receipt["reader"], "jet4")
            self.assertEqual(full.receipt["status_variable_id"], 8)
            self.assertTrue(full.reference_map[status.var_name.casefold()]["is_system"])
            self.assertEqual(full.reference_map[channels[0].hmi_var_name.casefold()]["var_id"], 9)
            direct, receipt = mcgs_stu_bridge.read_offline(binding)
            self.assertEqual(receipt["reader"], "jet4")
            self.assertEqual(receipt["status_variable_id"], 8)
            self.assertEqual([c.hmi_var_id for c in direct], [9, 10, 11, 12])

    @unittest.skipUnless(FT.is_file(), "native FreeTag sample required")
    def test_freetag_read_without_powershell(self):
        with self.isolated(FT) as (path, digest):
            binding = BindingConfig(hmi_mode="offline_mcs", plc_platform="inovance_ifa", hmi_project_path=str(path))
            bridge = McgsStuFreeTagBridge(work_root=path.parent)
            rows = bridge.read_offline(binding)
            self.assertEqual(bridge.last_receipt["reader"], "jet4")
            self.assertEqual(bridge.last_receipt["project_sha256"], digest)
            self.assertEqual((len(rows), bridge.last_receipt["variable_count"]), (1264, 1813))

    @unittest.skipUnless(PRO.is_file(), "native Pro sample required")
    def test_pro_read_without_powershell(self):
        with self.isolated(PRO) as (path, digest):
            binding = ProBindingConfig(hmi_mode="offline_mcp", hmi_project_path=str(path), plc_cpu="G2_PLC_1")
            rows, info = mcgs_pro_bridge.read_offline(binding)
            self.assertEqual(info["reader"], "jet4")
            self.assertEqual(info["project_sha256"], digest)
            self.assertEqual((len(rows), info["variable_count"]), (0, 29))


if __name__ == "__main__":
    unittest.main()
