"""Check the offline batch against synthetic, encoded FreeTag archives."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from engine.adapters.hmi import mcgs_stu_batch as batch, mcgs_stu_cleanup as cleanup
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, DiffItem
from tests import test_mcgs_stu_cleanup as fixtures


class XmlBatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scripts = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering/scripts"
        cls.enterClassContext(patch.object(sys, "path", [str(scripts), str(scripts / "native"), *sys.path]))
        import mcs_device_freetag
        import mcs_device_s7plus
        import native_tool
        import test_offline_freetag_sync

        cls.ft, cls.s7, cls.native = mcs_device_freetag, mcs_device_s7plus, native_tool
        cls.enterClassContext(patch.object(fixtures, "ft", cls.ft, create=True))
        cls.wd, cls.od = test_offline_freetag_sync._build_synthetic_wnd_and_obj()
        cls.name = cls.ft.WndDeviceArchive.parse(cls.wd).dev_name.value

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.xml = self.work / "symbols.xml"
        self.xml.write_text("""<Symbolconfiguration><TypeList>
          <TypeSimple name="T_Switch" iecname="BOOL" size="1"/>
          </TypeList><NodeList><Node name="Machine.Line">
            <Node name="A" type="T_Switch" rw_dir="0"/>
            <Node name="B" type="T_Switch" rw_dir="0"/>
            <Node name="C" type="T_Switch" rw_dir="2"/>
          </Node></NodeList></Symbolconfiguration>""", encoding="utf-8")

    def point(self, key, name, access):
        path = "Machine.Line." + key
        tag = CanonicalTagIR(platform="inovance_ifa", canonical_key="ifa::" + path, symbolic_path=path,
                             iec_type="BOOL", canonical_type="Bool", mcgs_kind=1, access=access,
                             external_writable=access == "RW", comment="共用注释", alias_locked=True,
                             hmi_var_name=name)
        return DiffItem(item_id=key, action=DiffAction.ADD, canonical_key=tag.canonical_key, symbolic_path=path,
                        hmi_var_name=name, alias_locked=True, new_tag=tag)

    def read(self, wd, od, path):
        return cleanup._Archive(wd, od, dict(driver=cleanup.FT, device=self.name, full_path=path),
                                self.native, self.s7, self.ft)

    def test_single_leaf_uses_xml_access(self):
        before = self.read(self.wd, self.od, None)
        items = [self.point("A", "只读", "RO"), self.point("C", "可写", "RW")]
        device, wanted, _ = batch._freetag(before, items, self.xml)
        self.assertEqual(list(wanted), ["Machine.Line.A", "Machine.Line.C"])
        self.assertEqual([(c.hmi_name.value, c.rw_dir) for c in device.channels[-2:]], [("只读", 0), ("可写", 2)])
        self.assertEqual(before.encode(), self.wd)
        with self.assertRaisesRegex(ValueError, "类型或权限"):
            batch._freetag(before, [self.point("A", "错误", "RW")], self.xml)

    def test_detached_s7_shared_variable_roundtrip_in_isolated_worker(self):
        program = """
import sys
from pathlib import Path
from dataclasses import replace
root = Path(sys.argv[1])
scripts = root / 'bridges/mcgs-engineering/scripts'
sys.path[:0] = [str(root), str(scripts), str(scripts / 'native')]
from engine.adapters.hmi.mcgs_stu_bridge import _shared_s7_plan, PROOFS
import test_offline_s7plus_sync as sample
codec = sample.codec
wd, od = sample.fixture()
source = sample.selection()
tags = [sample.INPUT, sample.SPECIAL]
selection = replace(source, channels=tuple(replace(c, hmi_name='SharedAlias') if c.path in tags else c
                                           for c in source.channels))
plan = _shared_s7_plan(codec, wd_raw=wd, od_raw=od, selection=selection, explicit_tags=tags)
assert all(plan['proofs'][key] is True for key in PROOFS)
archive = codec.checked_archive(plan['new_wd_raw'])
_, objects = codec.checked_objdata(plan['new_od_raw'])
obj, = objects
assert obj.name.value == 'SharedAlias'
assert {row['id'] for row in plan['allocated_objects']} == {obj.id}
assert {c.plc_tag.value for c in archive.device.channels} == set(tags)
assert all(c.hmi_name.value == obj.name.value for c in archive.device.channels)
assert codec._audit_bindings(archive.device, objects) == 2
"""
        process = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", program,
                                  str(Path(__file__).resolve().parents[1])], capture_output=True,
                                 cwd=self.work, encoding="utf-8")
        self.assertEqual(process.returncode, 0, process.stderr)

    def test_duplicate_leaf_in_distinct_parents_preserves_peer_and_links_two_read_only_paths(self):
        child = fixtures.plain_child(self.wd)
        raw = fixtures.compressed(fixtures.document(fixtures.serial("Serial-A", child),
                                                      fixtures.serial("Serial-B", child)))
        path = ["Serial-B", self.name]
        before = self.read(raw, self.od, path)
        with self.assertRaises(ValueError):
            self.read(raw, self.od, None)
        binding = BindingConfig(hmi_device=self.name, hmi_mode="offline_mcs", plc_platform="inovance_ifa",
                                hmi_driver="inovance_freetag", hmi_options={"device_row": 0, "full_path": path})
        items = [self.point(key, "运行状态", "RO") for key in ("A", "B")]
        inventory = cleanup.CleanupInventory(
            [before.channel(c) for c in before.channels], [before.variable(v) for v in before.objects], {},
            dict(project_sha256="sha", source_sha256="sha", device_name=self.name, table_count=3,
                 channel_count=len(before.channels), variable_count=len(before.objects), device_row="0",
                 driver=cleanup.FT, simulated=False, roundtrip_equal=True))
        _, mixed = batch.prepare(binding, items, inventory, "sha", None, self.xml)
        request = dict(driver=cleanup.FT, device=self.name, full_path=path, mixed=mixed)
        proof = {}
        wd, od = batch.append(before, request, self.work, raw, self.od, proof)
        after = self.read(wd, od, path)
        self.assertEqual(after.peer, before.peer)
        self.assertTrue(wd.startswith(self.ft.native_zip.MARKER))
        self.assertEqual([v.encode() for v in after.objects[:-1]], [v.encode() for v in before.objects])
        self.assertEqual(after.objects[-1].comment.value, "共用注释")
        self.assertEqual((proof["direction_policy"], proof["allocated_object_count"], proof["added_channel_count"]),
                         ("from-xml", 1, 2))
        rows = [after.channel(ch) for ch in after.channels[-2:]]
        self.assertEqual({r.hmi_var_id for r in rows}, {after.objects[-1].id})
        self.assertEqual([r.rw_dir for r in rows], [0, 0])
        self.assertEqual({r.hmi_channel_path for r in rows}, {i.symbolic_path for i in items})
        self.assertEqual({r.hmi_var_name for r in rows}, {"运行状态"})
