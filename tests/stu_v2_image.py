"""Build the post-save image for a detached replay. No editor or AGLink calls.

This fixture simulates the *effect* of v2's data save and conditional F4 on
the two compiled blobs. It is not a claim that native F4 ran in the test.
ACE writes a new file. Its independent delta must match exactly, and the
production Jet reader must prove all the bindings again.
"""
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory, gettempdir


def _project(scripts, export_dir, deletion):
    sys.path.insert(0, scripts)
    import native_tool as native
    import mcs_device_freetag as ft
    import mcs_device_s7plus as s7
    from sync_plc_to_hmi_offline import siemens_expected_delta

    source = native.Export(Path(export_dir))
    wd = source.blob("WndDevice", "1", "lbObjects")
    od = source.blob("System", "ObjData", "lbContext")
    archive = s7.checked_archive(wd)
    device = archive.device
    version, objects = s7.checked_objdata(od)
    dropped = set(json.loads(deletion))
    ids = {v.name.value: v.id for v in objects}
    used = [ids[ch.hmi_name.value] for ch in device.channels]
    # This utility is only for the simple, ungrouped factory test device.
    if (device.name.value != "设备0" or any(v.members for v in objects)
            or not dropped.issubset(used) or min(dropped, default=5) < 5
            or len(used) != len(set(used)) or len(ids) != len(objects)):
        raise ValueError("需要原生 G2 隔离测试样本及已绑定的用户变量 ID")
    keep = [v for v in objects if v.id not in dropped]
    new_ids = {v.name.value: index for index, v in enumerate(keep)}
    for v in keep:
        v.suffix[3] = new_ids[v.name.value]
    od_after = ft.serialize_objdata_blob(od, version, keep)
    kept = [c for c in device.channels if c.hmi_name.value in new_ids]
    device.channels = tuple(replace(c, ch_index=i, obj_id=new_ids[c.hmi_name.value], bound_flag=-1)
                            for i, c in enumerate(kept))
    if device.status.hmi_name.value:
        device.status = replace(device.status, obj_id=new_ids[device.status.hmi_name.value], bound_flag=-1)
    wd_after = archive.encode()
    s7.audit_s7plus_archive(wd_after, od_after)
    patch = native.write_device_patch(
        source, "1", Path.cwd() / "patch", wd, od, dict(new_wd_raw=wd_after, new_od_raw=od_after),
        driver_family="siemens-s7plus", synthetic_test_only=True)
    expected = siemens_expected_delta(Path(patch["manifest"]), "1", source.index["sha256"])
    allowed = {("WndDevice", "1", "lbObjects")}
    if od_after != od:
        allowed.add(("System", "ObjData", "lbContext"))
    if set(expected) != allowed:
        raise ValueError("样本补丁范围不符")
    print(json.dumps(dict(delta=list(expected.items()), names=new_ids)))


if __name__ == "__main__":
    if not sys.flags.isolated or sys.argv[1:2] != ["--fixture"]:
        raise SystemExit(2)
    _project(*sys.argv[2:])
    raise SystemExit


def make_reindexed_copy(src: Path, dest: Path, delete_ids: set[int]):
    from engine.adapters.hmi import mcgs_stu_bridge as stu
    from engine.adapters.hmi.mcgs_stu_cleanup import McgsStuCleanupBridge, _verify_delta
    from engine.ir.models import BindingConfig

    if (dest.suffix.casefold() != ".mcs" or dest.exists() or dest.is_symlink() or src.is_symlink()
            or not dest.parent.resolve(strict=True).is_relative_to(Path(gettempdir()).resolve())
            or any(type(i) is not int or i < 5 for i in delete_ids)):
        raise ValueError("只允许生成尚不存在的临时隔离样本")
    digest = stu._sha(src)
    with TemporaryDirectory(prefix="stu-v2-save-") as temp:
        work = Path(temp).resolve()
        project = Path(shutil.copyfile(src, work / "source.MCS"))
        before = stu._baseline(project, work, "before", digest)
        patch = stu._run([sys.executable, "-I", "-B", "-X", "utf8", Path(__file__).resolve(),
                          "--fixture", stu._skill_root() / "scripts", before["export_directory"],
                          json.dumps(sorted(delete_ids))], cwd=work)
        candidate = work / "candidate.MCS"
        applied = stu._ps(work, "apply", "-Project", before["snapshot"], "-Manifest", work / "patch/manifest.json",
                          "-Out", candidate, "-Commit", "-ExportAfter", work / "committed")
        result_sha = stu._sha(candidate)
        after = stu._baseline(candidate, work, "after", result_sha)
        comparison = stu._ps(work, "compare", "-Left", before["fingerprints"], "-Right", after["fingerprints"])
        expected = {tuple(key): tuple(delta) for key, delta in patch["delta"]}
        _verify_delta(applied, comparison, expected, digest, result_sha)
        if stu._sha(src) != digest:
            raise ValueError("隔离样本生成期间输入已变化")
        with candidate.open("rb") as reader, dest.open("xb") as out:
            shutil.copyfileobj(reader, out)
        bridge = McgsStuCleanupBridge(work_root=work)
        binding = BindingConfig(hmi_mode="offline_mcs", hmi_project_path=str(dest), plc_cpu="G2_PLC_1")
        result = bridge.read_offline(binding, require_compiled_ids=True)
        if (result.receipt["project_sha256"] != result_sha
                or {v.var_name: v.var_id for v in result.variables} != patch["names"]):
            raise ValueError("独立 Jet 回读未复现样本 ID")
        return result
