"""Per-field guards and opt-in real Stu transactions on disposable copies."""
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET


def stale_integer(scripts, export):
    """Make only the isolated HMI preimage stale. Keep the actual G2 cache and raw XML intact."""
    sys.path.insert(0, scripts)
    import native_tool as native
    import mcs_device_s7plus as s7
    import mcs_device_freetag as ft
    from sync_plc_to_hmi_offline import siemens_expected_delta

    source = native.Export(Path(export))
    wd = source.blob("WndDevice", "1", "lbObjects")
    od = source.blob("System", "ObjData", "lbContext")
    archive = s7.checked_archive(wd)
    device = archive.device
    channel, = device.channels
    assert channel.obj_kind == 1 and channel.plc_tag.value.endswith(".Q13_7")
    types = device.driver.tree.by_name()
    node = types[device.driver.tree.root]
    for part in channel.plc_tag.value.split("."):
        member, = [m for m in node.members if m.name == part]
        node = types[member.type_name]
    member.type_name = "Int"
    channel.obj_kind = 2
    version, objects = ft.parse_objdata_blob(od)
    var, = [o for o in objects if o.name.value == channel.hmi_name.value]
    var.prefix[0] = 2
    candidate = dict(new_wd_raw=archive.encode(), new_od_raw=ft.serialize_objdata_blob(od, version, objects))
    patch = native.write_device_patch(source, "1", Path.cwd() / "stale_patch", wd, od, candidate,
                                     driver_family="siemens-s7plus", synthetic_test_only=True)
    delta = siemens_expected_delta(Path(patch["manifest"]), "1", source.index["sha256"])
    assert set(delta) == {("WndDevice", "1", "lbObjects"), ("System", "ObjData", "lbContext")}
    print(json.dumps(dict(manifest=patch["manifest"], delta=list(delta.items()))))


if __name__ == "__main__" and sys.argv[1:2] == ["--fixture"]:
    stale_integer(*sys.argv[2:])
    raise SystemExit

from engine.adapters.hmi.mcgs_stu_batch import prepare
from engine.adapters.hmi.mcgs_stu_bridge import _sha
from engine.adapters.hmi.mcgs_stu_cleanup import CleanupInventory, McgsStuCleanupBridge, PROOFS
from engine.core.reconciler import HmiVariableRecord
from engine.core.rollback import create_backup
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffAction as Action, DiffItem, HmiChannelSnapshot
from tests.external_samples import native_enabled, sample
from tests.stu_samples import four_point_sample
from tests.test_static5_fixture import _test_tag
from tests.test_s7_cache import _AVAILABLE, isolated_sample


def item(action, old, new=None):
    return DiffItem(action=action, execution_tier="auto_apply", old_tag=old, new_tag=new,
                    canonical_key=old.canonical_key, symbolic_path=old.symbolic_path,
                    requires_reference_check=action == Action.DELETE, hmi_var_name=old.hmi_var_name)


class UpdateGuards(unittest.TestCase):
    def setUp(self):
        self.tag = tag = replace(_test_tag(1), hmi_var_id=9, rw_dir=2)
        ch = HmiChannelSnapshot(**{k: getattr(tag, k) for k in HmiChannelSnapshot.__dataclass_fields__
                                  if hasattr(tag, k)})
        var = HmiVariableRecord(tag.hmi_var_name, 9, 2, bound_channels=(tag.hmi_channel_path,))
        self.inventory = CleanupInventory([ch], [var], {}, dict(
            project_sha256="abc", source_sha256="abc", device_name="设备0", table_count=14,
            device_row="1", driver="siemens-s7plus", simulated=False, roundtrip_equal=True,
            channel_count=1, variable_count=1))

    def plan(self, diff, **kw):
        return prepare(BindingConfig(), [diff], self.inventory, "abc", None, None, **kw)

    def test_single_metadata_auto_does_not_remove_or_allocate(self):
        change = item(Action.UPDATE_METADATA, self.tag, replace(self.tag, comment="说明"))
        cleanup, mixed = self.plan(change)
        self.assertEqual((cleanup, mixed["adds"], mixed["manual_updates"]), ([], [], []))
        self.assertEqual(mixed["updates"], [change.to_dict()])

    def test_inplace_access_preserves_identity_with_business_reference(self):
        diff = item(Action.UPDATE_ACCESS, self.tag, replace(self.tag, access="RO", external_writable=False))
        diff.hmi_references = ["画面"]
        cleanup, safe = self.plan(diff)
        self.assertEqual((cleanup, safe["updates"]), ([], [diff.to_dict()]))
        _, mixed = self.plan(diff, manual_item_ids={diff.item_id})
        self.assertEqual(mixed["manual_updates"], [diff.item_id])
        for change in (dict(hmi_var_name="InputUser1"), dict(hmi_var_id=0), dict(hmi_channel_path="other"),
                       dict(mcgs_kind=1), dict(canonical_type="Bool")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.plan(replace(diff, new_tag=replace(diff.new_tag, **change)), manual_item_ids={diff.item_id})
        self.inventory.variables[0] = replace(self.inventory.variables[0], is_system=True)
        with self.assertRaises(ValueError):
            self.plan(diff, manual_item_ids={diff.item_id})


class RealUpdates(unittest.TestCase):
    def isolate(self, source, **kw):
        digest = _sha(source)
        self.addCleanup(lambda: self.assertEqual(_sha(source), digest))
        folder = tempfile.TemporaryDirectory(prefix="StuUpdate-")
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name)
        self.target = self.work / "隔离更新.MCS"
        shutil.copyfile(source, self.target)
        self.assertFalse(source.samefile(self.target))
        self.assertEqual(_sha(self.target), digest)
        self.binding = BindingConfig(hmi_mode="offline_mcs", hmi_project_path=str(self.target), **kw)
        self.bridge = McgsStuCleanupBridge(work_root=self.work)

    def verify(self, changes, **kw):
        inventory = self.bridge.read_offline(self.binding, reference_names=[i.hmi_var_name for i in changes])
        backup = create_backup(self.target, self.work / "backups")
        digest = inventory.receipt["project_sha256"]
        result = self.bridge.execute_mixed(self.binding, changes, inventory=inventory, dry_run=False,
                                           expected_sha256=digest, reference_map=inventory.reference_map,
                                           backup=backup, **kw)
        rec = result.receipt
        self.assertEqual(rec["table_count"], inventory.receipt["table_count"])
        self.assertTrue(all(rec["proofs"][k] for k in PROOFS))
        self.assertTrue(all(rec[k] for k in ("independent_readback", "references_rechecked", "published",
                                              "zero_dangling_channels", "all_unlisted_fields_unchanged")))
        self.assertFalse(rec["native_compile_verified"])
        self.assertEqual(len(rec["updated_variables"]), len(result.upserts))
        self.assertEqual(_sha(self.target), rec["project_sha256"])
        after = self.bridge.read_offline(self.binding)
        actual = {c.hmi_var_id: c for c in after.channels}
        for change in changes:
            old, new = change.old_tag, change.new_tag
            if change.action == Action.DELETE:
                self.assertNotIn(old.hmi_var_id, actual)
                self.assertNotIn(old.hmi_var_id, [v.var_id for v in after.variables])
                continue
            ch = actual[old.hmi_var_id]
            self.assertEqual((ch.hmi_var_name, ch.hmi_channel_path), (old.hmi_var_name, old.hmi_channel_path))
            self.assertEqual((ch.access, ch.comment, ch.canonical_type, ch.mcgs_kind),
                             (new.access, new.comment, new.canonical_type, new.mcgs_kind))
        self.bridge.rollback(self.binding, backup, expected_sha256=_sha(self.target))
        self.assertEqual(_sha(self.target), digest)

    @unittest.skipUnless(native_enabled() and four_point_sample().is_file(), "启用 Stu 实物副本测试")
    def test_s7_metadata_access_and_delete_single_commit(self):
        self.isolate(four_point_sample(), plc_cpu="G2_PLC_1")
        a, b, c = [replace(_test_tag(i), hmi_var_id=i + 8, rw_dir=2) for i in (1, 2, 3)]
        self.verify([item(Action.UPDATE_METADATA, a, replace(a, comment="设定温度")),
                     item(Action.UPDATE_ACCESS, b, replace(b, access="RO", external_writable=False)),
                     item(Action.DELETE, c)])

    @unittest.skipUnless(_AVAILABLE, "启用 G2 实物副本测试")
    def test_s7_retype_and_add_with_actual_manifest_and_aglink(self):
        from engine.adapters.hmi import mcgs_stu_bridge as stu, s7_cache
        from engine.adapters.hmi.mcgs_stu_cleanup import _verify_delta
        from engine.adapters.plc.simaticml import SimaticML
        from engine.core.diff_engine import build_plan
        with tempfile.TemporaryDirectory(prefix="G2Update-") as tmp:
            work = Path(tmp)
            config, raw = isolated_sample(work)
            b = s7_cache.prepare_s7(config, raw, work / "cache")
            target = Path(b.hmi_project_path)
            tags, *_ = SimaticML().read(raw, json.loads((raw / "collector_receipt.json").read_bytes()), {})
            selected = [t for t in tags if t.symbolic_path in ("Q13_7", "Clock_Byte")]
            first, = [i for i in build_plan([], selected, [], binding=b).items if i.symbolic_path == "Q13_7"]
            initial = create_backup(target, work / "backups")
            added = stu.execute_real(b, [first], dry_run=False, backup=initial, raw_root=raw,
                                     expected_sha256=initial["source_sha256"], run_id="init")
            before = stu._baseline(target, work, "before", _sha(target))
            patch = stu._run([sys.executable, "-I", "-B", "-X", "utf8", Path(__file__).resolve(),
                              "--fixture", stu._skill_root() / "scripts", before["export_directory"]], cwd=work)
            candidate = work / "stale.MCS"
            applied = stu._ps(work, "apply", "-Project", before["snapshot"], "-Manifest", patch["manifest"],
                              "-Out", candidate, "-Commit", "-ExportAfter", work / "stale_commit")
            independent = stu._baseline(candidate, work, "independent", _sha(candidate))
            compared = stu._ps(work, "compare", "-Left", before["fingerprints"],
                               "-Right", independent["fingerprints"])
            _verify_delta(applied, compared, {tuple(k): tuple(v) for k, v in patch["delta"]},
                          _sha(target), _sha(candidate))
            # Use the generated fixture directly; do not replace the original copy.
            b = replace(b, hmi_project_path=str(candidate))
            bridge = McgsStuCleanupBridge(work_root=work)
            old, = added.upserts
            old = replace(old, mcgs_kind=2, canonical_type="Int16", content_hash="")
            inv = bridge.read_offline(b, plc_tags=selected, reference_names=[old.hmi_var_name])
            plan = build_plan([old], selected, inv.channels, binding=b, s7plus_direction_policy="tia")
            self.assertCountEqual([i.action for i in plan.items], [Action.UPDATE_TYPE, Action.ADD])
            backup = create_backup(candidate, work / "backups")
            result = bridge.execute_mixed(b, plan.items, inventory=inv, dry_run=False,
                                           expected_sha256=_sha(candidate), reference_map=inv.reference_map,
                                           backup=backup, raw_root=raw)
            self.assertTrue(result.receipt["update_symbol_tree_verified"])
            self.assertTrue(result.receipt["independent_readback"])
            self.assertTrue(result.receipt["zero_dangling_channels"])
            self.assertEqual(result.receipt["table_count"], inv.receipt["table_count"])
            actual = bridge.read_offline(b, plc_tags=selected)
            updated, = [c for c in actual.channels if c.hmi_var_id == old.hmi_var_id]
            self.assertEqual((updated.hmi_var_name, updated.mcgs_kind, updated.canonical_type),
                             (old.hmi_var_name, 1, "Bool"))
            self.assertFalse(build_plan(result.upserts, selected, actual.channels, binding=b,
                                        s7plus_direction_policy="tia").items)
            bridge.rollback(b, backup, expected_sha256=_sha(candidate))
            self.assertEqual(_sha(candidate), backup["source_sha256"])

    @unittest.skipUnless(native_enabled() and sample("FREETAG_PROJECT").is_file(), "启用 FreeTag 实物副本测试")
    def test_freetag_in_place_retype_scalar(self):
        self.isolate(sample("FREETAG_PROJECT"),
                     plc_platform="inovance_ifa")
        path = "Application.系统.扫描周期时间"
        ch, = [c for c in self.bridge.read_offline(self.binding).channels if c.hmi_channel_path == path]
        old = CanonicalTagIR(platform="inovance_ifa", symbolic_path=path, canonical_key="ifa::" + path,
                             canonical_type=ch.canonical_type, mcgs_kind=ch.mcgs_kind, access=ch.access,
                             hmi_var_id=ch.hmi_var_id, hmi_var_name=ch.hmi_var_name, hmi_channel_path=path)
        new = replace(old, canonical_type="Bool", mcgs_kind=1, access="RO", external_writable=False,
                      comment="开关量")
        tree = ET.parse(Path(__file__).parent / "fixtures/ifa/raw/plc_symbols.xml")
        group = ET.SubElement(tree.find("NodeList/Node"), "Node", name="系统")
        ET.SubElement(group, "Node", name="扫描周期时间", type="T_BOOL", access="readonly", offset="0")
        xml = self.work / "symbols.xml"
        tree.write(xml, encoding="utf-8", xml_declaration=True)
        self.verify([item(Action.UPDATE_TYPE, old, new)], xml_path=xml)
