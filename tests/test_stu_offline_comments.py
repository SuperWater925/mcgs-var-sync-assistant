"""Real ObjData comments in disposable Stu copies. Never attach to an editor."""
from dataclasses import replace
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
import xml.etree.ElementTree as ET

from engine.adapters.hmi.mcgs_stu_bridge import _sha
from engine.adapters.hmi.mcgs_stu_cleanup import McgsStuCleanupBridge, PROOFS
from engine.adapters.hmi.mcgs_stu_freetag import _selected
from engine.core.comments import checked_comment
from engine.core.diff_engine import build_plan
from engine.core.rollback import create_backup
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction, DiffItem
from tests.test_static5_fixture import _test_tag
from tests.external_samples import native_enabled, sample
from tests.stu_samples import four_point_sample


def _ifa(name):
    path = "Application.系统." + name
    return CanonicalTagIR(platform="inovance_ifa", canonical_key="ifa::" + path,
                          symbolic_path=path, symbol_parts=path.split("."), container_name="系统",
                          access="RW", mcgs_kind=1, canonical_type="Bool", iec_type="BOOL",
                          external_visible=True, external_accessible=True, external_writable=True)


class FreeTagCommentSelection(unittest.TestCase):
    def test_clear_and_multiline(self):
        tag = _ifa("FirstScan")
        old = replace(tag, hmi_var_id=451, hmi_var_name="首扫", hmi_channel_path=tag.symbolic_path,
                      rw_dir=2, comment="现有\r\n注释")
        leaf = dict(path=tag.symbolic_path, kind=1, type_name="BOOL", rw_dir=2)

        def change(text):
            item = DiffItem(action=DiffAction.UPDATE_METADATA, old_tag=old, new_tag=replace(tag, comment=text),
                            symbolic_path=tag.symbolic_path, canonical_key=tag.canonical_key, hmi_var_name="首扫")
            return _selected([item], [leaf])[0]

        self.assertEqual(change("")["comment"], "")
        self.assertEqual(change("  温度\r\n上下限  ")["comment"], "温度\n上下限")
        self.assertEqual(change("")["old_comment"], "现有\n注释")
        self.assertEqual(change("不合法\0注释")["comment"], "不合法注释")
        self.assertEqual(change("长" * 32769)["comment"], "长" * 32768)
        with self.assertRaises(ValueError):
            change("现有\n注释")


class IsolatedStuComments(unittest.TestCase):
    def isolate(self, source, plc):
        original = _sha(source)
        self.addCleanup(lambda: self.assertEqual(_sha(source), original))
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="Stu-comments-")))
        self.project = self.root / "隔离工程.MCS"
        shutil.copyfile(source, self.project)
        self.assertFalse(source.samefile(self.project))
        self.assertEqual(_sha(self.project), original)
        self.bridge = McgsStuCleanupBridge(work_root=self.root)
        self.binding = BindingConfig(hmi_mode="offline_mcs", hmi_project_path=str(self.project),
                                     plc_platform=plc, plc_cpu="G2_PLC_1" if plc == "tia_portal" else "PLC_1")
        self.xml = None
        self.addCleanup(lambda: self.assertEqual(_sha(self.project), original))

    def scan(self, tags):
        return self.bridge.read_offline(self.binding, plc_tags=tags,
                                        reference_names=[t.hmi_var_name for t in tags if t.hmi_var_name])

    def rollback(self, record):
        self.bridge.rollback(self.binding, record, expected_sha256=_sha(self.project))
        self.assertEqual(_sha(self.project), record["source_sha256"])

    def commit(self, previous, target):
        inventory = self.scan(previous)
        plan = build_plan(previous, target, inventory.channels, binding=self.binding)
        backup = create_backup(self.project, self.root / "backups")
        result = self.bridge.execute_mixed(self.binding, plan.items, inventory=inventory,
                                           reference_map=inventory.reference_map, xml_path=self.xml,
                                           expected_sha256=backup["source_sha256"], dry_run=False, backup=backup)
        self.addCleanup(self.rollback, backup)
        proof = result.receipt
        self.assertTrue(all(proof["proofs"][k] for k in PROOFS))
        self.assertEqual(proof["table_count"], inventory.receipt["table_count"])
        self.assertEqual(proof["dangling_channel_count"], 0)
        self.assertTrue(all(proof[k] for k in ("independent_readback", "all_written_values_reread_equal",
                                               "published", "zero_dangling_channels", "all_unlisted_fields_unchanged")))
        self.assertFalse(proof["native_compile_verified"])
        self.assertEqual(_sha(self.project), proof["project_sha256"])
        return plan.items, result.upserts

    def round_trip(self, inputs, *, remove_last):
        # The S7Plus fixture has no unbound symbol. Temporarily remove its
        # third binding in the isolated copy, leaving the native tree intact.
        channels = {c.canonical_key: c for c in self.bridge.read_offline(self.binding, plc_tags=inputs).channels}
        previous = []
        for tag in inputs if remove_last else inputs[:2]:
            ch = channels[tag.canonical_key]
            previous.append(replace(tag, hmi_var_id=ch.hmi_var_id, hmi_var_name=ch.hmi_var_name,
                                    hmi_channel_path=ch.hmi_channel_path, rw_dir=ch.rw_dir, comment=ch.comment))
        seed = [replace(tag, comment="预设注释 " + str(i), comment_available=True,
                        content_hash="") for i, tag in enumerate(inputs[:2])]
        _, baseline = self.commit(previous, seed)
        prefix = '新建测试，单位 MPa / "kg"\\\n\U0001f321'
        long_note = prefix + "长" * (32768 - len(prefix.encode("utf-16-le")) // 2)
        notes = ('温度 "设定"/上限，范围\n第一段', '', long_note)
        desired = [replace(tag, comment=text, comment_available=True, content_hash="")
                   for tag, text in zip(inputs, notes, strict=True)]
        selected, upserts = self.commit(baseline, desired)
        self.assertCountEqual([d.action for d in selected],
                              [DiffAction.ADD, DiffAction.UPDATE_METADATA, DiffAction.UPDATE_METADATA])
        observed = self.scan(upserts)
        rows = {v.var_id: v for v in observed.variables}
        existing = {t.canonical_key: t.hmi_var_id for t in baseline}
        self.assertEqual(len(upserts), 3)
        for tag in upserts:
            want = next(t for t in desired if t.canonical_key == tag.canonical_key)
            row = rows[tag.hmi_var_id]
            self.assertEqual((row.var_name, row.comment), (tag.hmi_var_name, checked_comment(want.comment)))
            if tag.canonical_key in existing:
                self.assertEqual(tag.hmi_var_id, existing[tag.canonical_key])
        self.assertFalse(build_plan(upserts, desired, observed.channels, binding=self.binding).items)

    @unittest.skipUnless(native_enabled() and four_point_sample().is_file(), "需要隔离 Stu 工程实物")
    def test_s7plus_mixed_add_change_clear_comments(self):
        # Static_1..3 and their compiled bindings belong to this verified
        # four-point fixture. The operator's working copy can change at any time.
        self.isolate(four_point_sample(), "tia_portal")
        self.round_trip([_test_tag(i) for i in (1, 2, 3)], remove_last=True)

    @unittest.skipUnless(native_enabled() and sample("FREETAG_PROJECT").is_file(), "需要隔离 FreeTag 工程实物")
    def test_freetag_mixed_add_change_clear_comments(self):
        self.isolate(sample("FREETAG_PROJECT"),
                     "inovance_ifa")
        tags = [_ifa(key) for key in ("FirstScan", "Clock_10Hz", "新增注释校验")]
        tree = ET.parse(Path(__file__).parent / "fixtures/ifa/raw/plc_symbols.xml")
        group = ET.SubElement(tree.find("NodeList/Node"), "Node", name="系统")
        for t in tags:
            ET.SubElement(group, "Node", name=t.symbol_parts[-1], type="T_BOOL", access="readwrite", offset="0")
        self.xml = self.root / "symbols.xml"
        tree.write(self.xml, encoding="utf-8", xml_declaration=True)
        self.round_trip(tags, remove_last=False)
