"""Opt-in, isolated ACE roundtrip of a test-only extension of the four-point device.

There is no Static_5 or Static_6 in the saved PLC. Extend the *selection tree*
of a disposable HMI copy only. No AGLink image or PLC receipt is generated,
modified or supplied. The production writer must prove equivalent leaf types
from existing channels and validate the actual archive for every operation.
"""
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest


def _build_tree_patch(scripts, export_dir):
    """Executed with -I -B, in the test's temporary directory."""
    sys.path.insert(0, scripts)
    import native_tool as native
    import mcs_device_s7plus as s7
    from sync_plc_to_hmi_offline import siemens_expected_delta

    export = native.Export(Path(export_dir))
    wd = export.blob("WndDevice", "1", "lbObjects")
    od = export.blob("System", "ObjData", "lbContext")
    archive = s7.checked_archive(wd)
    device = archive.device
    assert (device.status.obj_id, device.status.bound_flag) == (0xffffffff, -1)
    assert device.status.hmi_name.value == "设备0_通讯状态"
    assert [(ch.obj_id, ch.bound_flag) for ch in device.channels] == [(0, 0)] * 4
    block = "G2_PLC_1.Blocks.数据块_1"
    db = device.driver.tree.by_name()[block]
    assert [m.name for m in db.members] == [f"Static_{i}" for i in range(1, 5)]
    assert db.members[2].type_name.upper() == "INT"
    db.members += tuple(replace(db.members[2], name=f"Static_{i}") for i in (5, 6))
    new_wd = archive.encode()
    check = s7.checked_archive(new_wd)
    assert check.device.driver.cache == device.driver.cache
    inverse = check.device.driver.tree.by_name()[block]
    assert inverse.members == db.members
    inverse.members = inverse.members[:-2]
    assert check.encode_plain() == archive.original_plain
    patch = native.write_device_patch(
        export, "1", Path.cwd() / "patch", wd, od, dict(new_wd_raw=new_wd, new_od_raw=od),
        driver_family="siemens-s7plus", synthetic_test_only=True)
    expected = siemens_expected_delta(Path(patch["manifest"]), "1", export.index["sha256"])
    assert set(expected) == {("WndDevice", "1", "lbObjects")}
    print(json.dumps(dict(delta=expected[("WndDevice", "1", "lbObjects")])))


def _read_scalar(scripts, project, name):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0, str(Path(scripts) / "native"))
    from engine.core.hmi_reference_scanner import _Jet
    from mcs_device_s7plus import checked_objdata
    from mcgs_native_zip import unpack_if_wrapped

    jet = _Jet(Path(project).read_bytes())
    system, = (r["Id"] for r in jet.records(2) if r["Name"] == "System")
    od, = (r["lbContext"] for r in jet.records(system) if r["strName"] == "ObjData")
    _, objects = checked_objdata(unpack_if_wrapped(od))
    obj, = (v for v in objects if v.name.value == name)
    print(json.dumps(dict(id=obj.id, kind=obj.kind, tail=obj.tail)))


if __name__ == "__main__" and sys.argv[1:2] in (["--fixture"], ["--read"]):
    (_build_tree_patch if sys.argv[1] == "--fixture" else _read_scalar)(*sys.argv[2:])
    raise SystemExit

from engine.adapters.hmi import mcgs_stu_bridge as stu
from engine.adapters.hmi.mcgs_stu_cleanup import McgsStuCleanupBridge, PROOFS, _verify_delta
from engine.core.naming import native_name
from engine.core.rollback import create_backup
from engine.ir.models import BindingConfig, CanonicalTagIR, DiffItem
from tests.external_samples import native_enabled
from tests.stu_samples import four_point_sample


def _test_tag(index):
    symbol = f"数据块_1.Static_{index}"
    path = "PLC.Blocks." + symbol
    name = native_name("mcgs_stu", "siemens_s7plus", "设备0", path)
    return CanonicalTagIR(canonical_key="tia::" + symbol, symbolic_path=symbol,
                          symbol_parts=symbol.split("."), container_name="数据块_1", container_kind="global_db",
                          hmi_channel_path=path, hmi_var_name=name, mcgs_kind=2, iec_type="INT",
                          canonical_type="Int16", access="RW", external_visible=True,
                          external_accessible=True, external_writable=True)


@unittest.skipUnless(native_enabled() and four_point_sample().is_file(), "显式启用隔离 Stu 原厂副本验收")
class Static5Tests(unittest.TestCase):
    def setUp(self):
        source = four_point_sample()
        digest = stu._sha(source)
        self.addCleanup(lambda: self.assertEqual(stu._sha(source), digest))
        tmp = tempfile.TemporaryDirectory(prefix="Z2-static5-")
        self.addCleanup(tmp.cleanup)
        self.work = work = Path(tmp.name)
        self.project = project = work / source.name
        shutil.copyfile(source, project)
        self.assertFalse(source.samefile(project))
        self.assertEqual(stu._sha(project), digest)
        self.binding = BindingConfig(hmi_project_path=str(project), hmi_device="设备0", plc_cpu="G2_PLC_1",
                                     hmi_mode="offline_mcs", hmi_driver="siemens_s7plus")
        self.bridge = McgsStuCleanupBridge(work_root=work)
        self.snapshots = []
        self.addCleanup(self.restore_all)
        initial = self.backup()
        before = stu._baseline(project, work, "before", digest)
        patch = stu._run([sys.executable, "-I", "-B", "-X", "utf8", Path(__file__).resolve(),
                          "--fixture", stu._skill_root() / "scripts", before["export_directory"]], cwd=work)
        candidate = work / "candidate.MCS"
        applied = stu._ps(work, "apply", "-Project", before["snapshot"], "-Manifest", work / "patch/manifest.json",
                          "-Out", candidate, "-Commit", "-ExportAfter", work / "committed")
        after_sha = stu._sha(candidate)
        independent = stu._baseline(candidate, work, "independent", after_sha)
        comparison = stu._ps(work, "compare", "-Left", before["fingerprints"],
                             "-Right", independent["fingerprints"])
        _verify_delta(applied, comparison, {("WndDevice", "1", "lbObjects"): tuple(patch["delta"])},
                      digest, after_sha)
        stu._publish(project, candidate, digest, after_sha, initial)

    def backup(self):
        backup = create_backup(self.project, self.work / "backups")
        self.snapshots.append(backup)
        return backup

    def restore_all(self):
        while self.snapshots:
            backup = self.snapshots.pop()
            before = stu._sha(self.project)
            if before != backup["source_sha256"]:
                self.bridge.rollback(self.binding, backup, expected_sha256=before)
            self.assertEqual(stu._sha(self.project), backup["source_sha256"])

    def commit(self, before, method, *args, **kwargs):
        result = method(self.binding, *args, **kwargs, reference_map=before.reference_map,
                        expected_sha256=before.receipt["project_sha256"], dry_run=False, backup=self.backup())
        receipt = getattr(result, "receipt", result)
        self.assertEqual(receipt["table_count"], 12)
        self.assertTrue(all(receipt["proofs"][key] for key in PROOFS))
        self.assertTrue(all(receipt[key] is True for key in (
            "independent_readback", "committed", "published", "references_rechecked",
            "all_unlisted_fields_unchanged", "all_written_values_reread_equal",
            "all_original_rows_preserved", "zero_dangling_channels")))
        self.assertEqual(receipt["dangling_channel_count"], 0)
        self.assertFalse(receipt["native_compile_verified"])
        self.assertEqual(receipt["project_sha256"], stu._sha(self.project))
        print("Static fixture", method.__name__, receipt["channel_count"], receipt["variable_count"],
              receipt["project_sha256"], flush=True)

    def read_tag(self, tag):
        inv = self.bridge.read_offline(self.binding, reference_names=[tag.hmi_var_name])
        channel, = [ch for ch in inv.channels if ch.hmi_channel_path == tag.hmi_channel_path]
        variable, = [v for v in inv.variables if v.var_name == tag.hmi_var_name]
        self.assertEqual((channel.hmi_var_id, channel.hmi_var_name, channel.mcgs_kind),
                         (variable.var_id, variable.var_name, 2))
        self.assertEqual(variable.mcgs_kind, 2)
        raw = stu._run([sys.executable, "-I", "-B", "-X", "utf8", Path(__file__).resolve(),
                        "--read", stu._skill_root() / "scripts", self.project, variable.var_name], cwd=self.work)
        self.assertEqual(raw, dict(id=variable.var_id, kind=2, tail=[0, 2, 0]))
        return inv, channel, variable

    def test_add_rename_delete_and_restore_original(self):
        old = self.bridge.read_offline(self.binding)
        self.assertEqual([ch.hmi_var_id for ch in old.channels], [9, 10, 11, 12])
        self.assertIn(("设备0_通讯状态", 8), [(v.var_name, v.var_id) for v in old.variables])
        five, six = _test_tag(5), _test_tag(6)
        self.assertEqual(five.hmi_var_name, "设备0_PLC_Blocks_数据块_1_Static_5")
        self.assertEqual(six.hmi_var_name, "设备0_PLC_Blocks_数据块_1_Static_6")
        add = DiffItem(execution_tier="auto_apply", new_tag=five, hmi_var_name=five.hmi_var_name,
                       canonical_key=five.canonical_key, symbolic_path=five.symbolic_path,
                       native_channel_path=five.hmi_channel_path)
        self.commit(old, self.bridge.execute_mixed, [add], inventory=old)
        added, ch, var = self.read_tag(five)
        self.assertEqual(var.var_id, 13)
        self.commit(added, self.bridge.rebind_channel_path, ch, var, six)
        renamed, ch6, var6 = self.read_tag(six)
        self.assertEqual(var.var_id, var6.var_id)
        self.commit(renamed, self.bridge.delete_channel_and_variable, ch6, var6)
        final = self.bridge.read_offline(self.binding)
        self.assertEqual(old.channels, final.channels)
        self.assertEqual(old.variables, final.variables)
        self.restore_all()
        print("Static fixture rollback", stu._sha(self.project), flush=True)
