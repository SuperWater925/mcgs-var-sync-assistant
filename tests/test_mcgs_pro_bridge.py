"""Pro tests. Only the offline fixture opens private copies. Online traffic is always mocked."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from engine.adapters.hmi import mcgs_pro_bridge as pro
from engine.adapters.hmi.mcgs_pro import McgsProAdapter, ProBindingConfig
from engine.adapters.plc.simaticml import SimaticML
from engine.core.diff_engine import build_plan
from engine.core.naming import native_name
from engine.core.rollback import create_backup
from engine.ir.models import CanonicalTagIR, DiffAction, DiffItem, HmiChannelSnapshot
from tests.external_samples import bridge_root, fake_pro_delivery, native_enabled, sample
from tests.fake_hmi import FakeProAdapter


_RAW = sample("TIA_RAW")
_SOURCES = {"source_zero_ch.MCP": sample("PRO_BLANK_PROJECT"), "offline_verified.MCP": sample("PRO_PROJECT")}
_MANIFEST = sample("TIA_MANIFEST")
_CACHE_RECEIPT = sample("TIA_CACHE_RECEIPT")
_CLI = bridge_root() / "scripts"
_HAS_CLI = (_CLI / "sync_plc_to_hmi_online.py").is_file()
requires_codecs = unittest.skipUnless(
    all((_CLI / name).is_file() for name in ("tia_manifest_model.py", "plc_export_tia_tags.py",
                                               "native/mcs_device_s7plus.py")),
    "需要自研 S7Plus 编解码源码")


def _json(path):
    return json.loads(path.read_bytes())


@unittest.skipUnless(native_enabled() and os.name == "nt" and all(p.is_file() and not p.is_symlink() for p in (
    _MANIFEST, _CACHE_RECEIPT, _RAW / "collector_receipt.json", *_SOURCES.values())),
    "Requires the local V21 and Pro acceptance fixtures")
class OfflineMcpAcceptance(unittest.TestCase):
    def test_real_isolated_diff_add_readback_and_rollback(self):
        before = {name: pro._sha(source) for name, source in _SOURCES.items()}
        self.assertNotEqual(*before.values())
        evidence = dict(source_sha256_before=before, native_compile_verified=False, online="mock_only",
                        manifest_sha256=pro._sha(_MANIFEST), cache_receipt_sha256=pro._sha(_CACHE_RECEIPT))
        try:
            with tempfile.TemporaryDirectory(prefix="pro-offline-") as folder, patch.object(tempfile, "tempdir", folder):
                work = Path(folder)
                for name, digest in before.items():
                    shutil.copyfile(_SOURCES[name], work / name)
                    self.assertEqual(pro._sha(work / name), digest)
                self._run_fixture(work, evidence)
        finally:
            self.assertEqual({name: pro._sha(source) for name, source in _SOURCES.items()}, before)

    def _run_fixture(self, work, evidence):
        project = work / "source_zero_ch.MCP"
        sidecar = project.with_name(project.name + ".bak")
        shutil.copyfile(project, sidecar)
        binding = ProBindingConfig(hmi_device="设备0", hmi_project_path=str(project), hmi_mode="offline_mcp",
                                   plc_project_path=_json(_MANIFEST)["project"]["path"], plc_cpu="G2_PLC_1",
                                   s7plus_direction_policy="tia",
                                   hmi_options=dict(tia_tags_manifest=str(_MANIFEST), cache_receipt=str(_CACHE_RECEIPT)))
        adapter = McgsProAdapter(work)
        populated = replace(binding, hmi_project_path=str(work / "offline_verified.MCP"))
        full, info = pro.read_offline(populated, raw_root=_RAW)
        evidence["verified_sample"] = info
        self.assertEqual((len(full), info["bound_count"], info["variable_count"]), (7329, 7329, 7358))
        self.assertTrue(all(c.rw_dir is None and c.references is None and c.hmi_var_id is not None for c in full))
        empty, initial = pro.read_offline(binding, raw_root=_RAW)
        evidence["zero_sample"] = initial
        self.assertEqual((empty, initial["variable_count"], initial["table_count"]), ([], 29, 12))
        capture = _json(_RAW / "collector_receipt.json")
        tags, blocks, *_ = SimaticML().read(_RAW, capture, {})
        plan = build_plan([], tags, empty, binding=binding, binding_id=binding.binding_id, policy=binding.sync_policy,
                          s7plus_direction_policy=binding.s7plus_direction_policy)
        evidence["diff"] = dict(cpu=capture["cpu_name"], raw=str(_RAW), baseline_count=0, plc_count=len(tags),
                                xml_count=len(blocks), eligibility=dict(Counter(t.eligibility for t in tags)),
                                **plan.summary)
        self.assertEqual(plan.summary["by_action"], {"ADD": 2021})
        symbols = {"Clock_Byte", "I8_7", "Q13_7", "DiagStatusUpdate"}
        selected = [item for item in plan.items if item.symbolic_path in symbols]
        self.assertEqual({item.symbolic_path for item in selected}, symbols)
        self.assertEqual(len(selected), 4)
        for item in selected:
            self.assertEqual(item.hmi_var_name, f"设备0_PLC_Tags_默认变量表_{item.symbolic_path}")
        long_name = "设备0_PLC_Tags_默认变量表_DiagStatusUpdate"
        self.assertGreater(len(long_name.encode("utf-16-le")), 62)
        preimage = adapter.fingerprint(binding)
        args = dict(raw_root=_RAW, expected_sha256=preimage, run_id=plan.run_id)
        dry = adapter.execute(binding, selected, dry_run=True, **args)
        self.assertEqual(dry.accepted_ids, {i.item_id for i in selected})
        self.assertFalse(dry.upserts or dry.receipt["committed"])
        self.assertEqual(preimage, adapter.fingerprint(binding))
        evidence["dry_run_sha256"] = preimage

        backup = create_backup(project, work / "snapshots")
        output = adapter.execute(binding, selected, dry_run=False, backup=backup, **args)
        self.assertEqual(output.accepted_ids, dry.accepted_ids)
        evidence["commit"] = output.receipt
        self.assertFalse(output.receipt["simulated"] or output.receipt["native_compile_verified"])
        self.assertEqual(output.receipt["execution_mode"], "offline_mcp")
        self.assertTrue(output.receipt["independent_readback"])
        self.assertEqual(output.receipt["non_target_changed_bytes"], 0)
        self.assertTrue(all(output.receipt["proofs"][key] is True for key in pro.PROOFS))
        reread, persisted = pro.read_offline(binding, raw_root=_RAW)
        self.assertEqual(reread, output.channels)
        self.assertEqual((persisted["table_count"], persisted["bound_count"], persisted["variable_count"]), (12, 4, 33))
        self.assertEqual({c.hmi_var_id for c in reread}, {29, 30, 31, 32})
        self.assertEqual({c.hmi_var_name for c in reread}, {i.hmi_var_name for i in selected})
        for channel in reread:
            self.assertEqual(channel.hmi_var_name,
                             native_name(binding.hmi_platform, "siemens_s7plus", binding.hmi_device,
                                         channel.hmi_channel_path))
            self.assertIsNone(channel.rw_dir)
        self.assertEqual(next(c for c in reread if c.hmi_var_name == long_name).symbolic_path, "DiagStatusUpdate")
        self.assertEqual(persisted["project_sha256"], adapter.fingerprint(binding))
        self.assertNotEqual(preimage, adapter.fingerprint(binding))
        evidence["published_readback"] = dict(persisted, channels=[vars(c) for c in reread])
        repeat = build_plan(output.upserts, [i.new_tag for i in selected], reread,
                            binding=binding, s7plus_direction_policy="tia")
        self.assertEqual(repeat.items, [])
        evidence["selected_rescan"] = repeat.summary
        sidecar.write_bytes(b"changed in isolated test")
        restored = pro.rollback_offline(binding, backup, expected_sha256=persisted["project_sha256"],
                                        expected_bak_sha256=pro._sha(sidecar))
        self.assertEqual(adapter.fingerprint(binding), restored["sha256"])
        self.assertEqual(restored["sha256"], preimage)
        self.assertEqual(pro._sha(sidecar), backup["bak_sha256"])
        self.assertEqual(adapter.snapshot(binding, raw_root=_RAW), [])
        evidence["rollback"] = dict(before_sha256=preimage, after_sha256=restored["sha256"],
                                    bak_before_sha256=backup["bak_sha256"], bak_after_sha256=pro._sha(sidecar),
                                    restored_channel_count=0)


class ProCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="pro-case-")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.enterContext(patch.object(tempfile, "tempdir", temp.name))
        self.target = self.work / "copy.MCP"
        self.target.write_bytes(b"isolated MCP preimage")
        self.sha = pro._sha(self.target)
        self.binding = ProBindingConfig(hmi_device="设备0", hmi_project_path=str(self.target), plc_cpu="G2_PLC_1",
                                        hmi_options={"root_aliases": {"G2_PLC_1": "PLC"}})
        self.adapter = McgsProAdapter(self.work)
        self.tag = CanonicalTagIR(canonical_key="tia::Q13_7", symbolic_path="Q13_7", mcgs_kind=1,
                                  container_kind="plc_tag_table", container_name="默认变量表",
                                  external_visible=True, external_accessible=True, external_writable=True, access="RW")
        self.native = "PLC.Tags.默认变量表.Q13_7"
        self.alias = native_name(self.binding.hmi_platform, "siemens_s7plus", self.binding.hmi_device, self.native)
        self.item, = build_plan([], [self.tag], [], binding=self.binding).items
        self.assertEqual(self.alias, "设备0_PLC_Tags_默认变量表_Q13_7")
        self.assertEqual(self.item.hmi_var_name, self.alias)
        self.offline = replace(self.binding, hmi_mode="offline_mcp")
        self.args = dict(raw_root=self.work, expected_sha256=self.sha)

    def backup(self):
        return create_backup(self.target, self.work / "snapshots")


class ProAdapterTests(ProCase):
    def test_auto_default_and_explicit_test_double_isolation(self):
        self.assertEqual(self.binding.hmi_mode, "auto")
        self.assertEqual(self.adapter.path(self.binding), self.target)
        self.assertEqual(self.adapter.fingerprint(self.binding), self.sha)
        self.assertTrue(self.adapter.capabilities_for(self.binding).offline_transaction)
        adapter = FakeProAdapter(self.work / "test-hmi")
        adapter.execute(self.binding, [self.item])
        self.assertEqual(adapter.snapshot(self.binding), [])
        result = adapter.execute(self.binding, [self.item], dry_run=False)
        self.assertEqual(result.channels, adapter.snapshot(self.binding))
        self.assertIsNone(result.channels[0].rw_dir)
        self.assertIsNone(result.upserts[0].rw_dir)
        self.assertEqual(self.adapter.read_references(result.channels[0]), [])
        self.assertTrue(result.details[0]["test_double"])
        self.assertNotEqual(adapter.path(self.binding), self.target)
        self.assertEqual(pro._sha(self.target), self.sha)

    def test_modes_are_explicit_and_roundtrip(self):
        self.assertEqual(ProBindingConfig.from_json(self.offline.to_json()), self.offline)
        for invalid in [dict(hmi_platform="mcgs_stu"),
                        dict(hmi_mode="online_pro", plc_platform="inovance"), dict(sync_policy="invalid"),
                        dict(hmi_options=[])]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                ProBindingConfig(**invalid)
        self.assertTrue(self.adapter.capabilities_for(self.offline).offline_transaction)
        self.assertFalse(self.adapter.capabilities_for(self.offline).online_f4)
        self.assertTrue(self.adapter.capabilities_for(replace(self.binding, hmi_mode="online_pro")).online_f4)

    def test_mcp_only_and_no_real_store_or_unverified_references(self):
        self.assertFalse(hasattr(self.adapter, "store") or hasattr(self.adapter, "persist"))
        with self.assertRaises(ValueError):
            self.adapter.read_references(HmiChannelSnapshot(references=None))
        wrong = self.work / "wrong.MCS"
        wrong.write_bytes(b"wrong")
        with self.assertRaises(ValueError):
            pro._path(wrong)
        with self.assertRaises(ValueError):
            pro.read_offline(self.binding)

    def test_automatic_dispatch_and_ldb_block_offline_before_worker(self):
        with patch("engine.adapters.hmi.auto_route.resolve_route", return_value=self.offline) as route, \
                patch.object(pro, "read_offline", return_value=([], {})) as read:
            self.assertEqual(self.adapter.snapshot(self.binding), [])
            route.assert_called_once_with(self.binding, self.work)
            read.assert_called_once_with(self.offline, raw_root=None)
        lock = self.target.with_suffix(".ldb")
        lock.write_bytes(b"Jet lock")
        with patch.object(pro, "_offline") as worker, self.assertRaisesRegex(ValueError, "占用"):
            pro.execute_real(self.offline, [self.item], dry_run=True, **self.args)
        worker.assert_not_called()
        self.assertEqual(lock.read_bytes(), b"Jet lock")
        self.assertEqual(pro._sha(self.target), self.sha)

    def test_real_add_only_and_no_implicit_fallback(self):
        bad = [DiffItem(action=action) for action in DiffAction if action != DiffAction.ADD]
        bad.append(DiffItem(new_tag=replace(self.tag, external_visible=False)))
        result = self.adapter.execute(self.offline, bad, **self.args)
        self.assertEqual(len(result.details), len(bad))
        self.assertFalse(result.accepted_ids)
        self.assertFalse(result.receipt["committed"])
        with self.assertRaises(ValueError):
            self.adapter.execute(self.offline, [self.item, self.item], **self.args)
        with self.assertRaises(ValueError):
            self.adapter.execute(self.offline, [self.item], dry_run=False, **self.args)
        with self.assertRaises(ValueError):
            self.adapter.execute(self.offline, [self.item], raw_root=self.work, expected_sha256="a" * 64)

    def test_pro_invalid_add_alias_blocked_before_dispatch(self):
        with patch.object(pro, "_execute_offline") as offline, patch.object(pro, "_execute_online") as online:
            for mode in ("offline_mcp", "online_pro"):
                binding = replace(self.offline, hmi_mode=mode)
                for name in ("Q13_7", "设备1_PLC_Tags_默认变量表_Q13_7", self.alias + "_1234567890"):
                    with self.subTest(mode=mode, name=name), self.assertRaisesRegex(ValueError, "Q13_7"):
                        pro.execute_real(binding, [replace(self.item, hmi_var_name=name)], dry_run=True,
                                         **self.args)
            offline.assert_not_called()
            online.assert_not_called()

    def test_backup_manifest_payload_and_sidecar_must_match(self):
        sidecar = self.target.with_name("copy.MCP.bak")
        no_bak = self.backup()
        pro._check_backup(self.target, self.sha, no_bak)
        sidecar.write_bytes(b"original sidecar")
        with self.assertRaises(ValueError):
            pro._check_backup(self.target, self.sha, no_bak)
        backup = self.backup()
        pro._check_backup(self.target, self.sha, backup)
        with self.assertRaises(ValueError):
            pro._check_backup(self.target, self.sha, dict(backup, backup_id="unrelated"))
        Path(backup["bak_path"]).write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            pro._check_backup(self.target, self.sha, backup)
        backup = self.backup()
        Path(backup["backup_path"]).write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            pro._check_backup(self.target, self.sha, backup)

    def test_preimage_race_and_database_lock_prevent_publication(self):
        candidate = self.work / "candidate.MCP"
        candidate.write_bytes(b"candidate")
        args = self.target, candidate, self.sha, pro._sha(candidate), self.backup()
        self.target.with_suffix(".ldb").touch()
        with self.assertRaises(ValueError):
            pro._publish(*args)
        self.assertEqual(pro._sha(self.target), self.sha)
        self.target.with_suffix(".ldb").unlink()
        self.target.write_bytes(b"another edit")
        with self.assertRaises(ValueError):
            pro._publish(*args)
        self.assertEqual(self.target.read_bytes(), b"another edit")

    def test_rollback_is_bound_to_published_sha_and_checked_sidecar(self):
        sidecar = self.target.with_name(self.target.name + ".bak")
        sidecar.write_bytes(b"original")
        backup = self.backup()
        self.target.write_bytes(b"published")
        published = pro._sha(self.target)
        with self.assertRaises(ValueError):
            pro.rollback_offline(self.offline, backup, expected_sha256=self.sha)
        sidecar.write_bytes(b"unrelated")
        with self.assertRaises(ValueError):
            pro.rollback_offline(self.offline, backup, expected_sha256=published)
        self.assertEqual(pro._sha(self.target), published)
        self.assertEqual(sidecar.read_bytes(), b"unrelated")
        with self.assertRaises(ValueError):
            pro.rollback_offline(replace(self.binding, hmi_mode="online_pro"), backup, expected_sha256=published)

    @requires_codecs
    def test_incomplete_or_out_of_scope_candidate_never_published(self):
        info = dict(table_count=12, project_family="Pro", source_sha256=self.sha,
                    source_attestation="manifest_cache_hash", direction_policy="native",
                    preflight_passed=True, committed=True, proofs=dict.fromkeys(pro.PROOFS, True),
                    independent_readback=True, supported_archives_roundtrip=True, non_target_changed_bytes=0,
                    changes=[dict(action="field_changed", table="WndDevice", key="1", field="lbObjects"),
                             dict(action="field_changed", table="System", key="ObjData", field="lbContext")],
                    device_row="1", device_name="设备0", native_class="CDevDll", roundtrip_equal=True,
                    channel_count=1, scalar_indices_checked=1, project_sha256="f" * 64,
                    allocations=[dict(path=self.native, hmi_name=self.alias, objdata_id=29, kind=1)])
        channel = dict(symbolic_path="Q13_7", hmi_channel_path=self.native,
                       hmi_var_name=self.alias, hmi_var_id=29, mcgs_kind=1, references=None)
        backup = self.backup()
        for broken in [dict(proofs={}), dict(non_target_changed_bytes=1), dict(changes=[]), dict(table_count=1),
                       dict(independent_readback=False), dict(project_family="Stu"), dict(allocations=[]),
                       dict(supported_archives_roundtrip=False), dict(source_sha256="other")]:
            receipt = dict(info, **broken)
            with (self.subTest(broken=broken), patch.object(pro, "_manifest", return_value={}),
                  patch.object(pro, "_worker", return_value=dict(channels=[channel], receipt=receipt)),
                  patch.object(pro, "_publish") as publication, self.assertRaises(ValueError)):
                try:
                    self.adapter.execute(self.offline, [self.item], dry_run=False, backup=backup, **self.args)
                finally:
                    publication.assert_not_called()

    def test_shared_alias_matches_distinct_symbols_without_guessing_path(self):
        items, channels, allocations = [], [], []
        for symbol in ("Flow", "Speed"):
            key, path = "tia::" + symbol, "Cell.Tags.Table." + symbol
            tag = replace(self.tag, canonical_key=key, symbolic_path=symbol)
            items.append(replace(self.item, new_tag=tag, canonical_key=key, symbolic_path=symbol,
                                 alias_locked=True, native_channel_path="", hmi_var_name="Shared"))
            channels.append(HmiChannelSnapshot(canonical_key=key, hmi_channel_path=path, hmi_var_name="Shared",
                                               hmi_var_id=2, mcgs_kind=1, comment="keep"))
            allocations.append(dict(path=path, symbol=symbol, hmi_name="Shared", kind=1, objdata_id=2,
                                    preserved_comment="keep"))
        allocations.reverse()
        self.assertEqual(pro._upserts(items, [], allocations, True), [])
        result = pro._upserts(items, channels, allocations, False)
        self.assertEqual([r.hmi_channel_path for r in result], [ch.hmi_channel_path for ch in channels])
        self.assertEqual([r.comment for r in result], ["keep", "keep"])
        with self.assertRaises(ValueError):
            pro._upserts(items, [], [allocations[0], dict(allocations[1], symbol="Speed")], True)

    def test_only_the_selected_plc_gets_canonical_symbols(self):
        paths = ["Cell.Tags.T.Speed", "Cell.2.Tags.T.Speed"]
        rows = [dict(hmi_channel_path=path, symbolic_path=path, hmi_var_name="Shared",
                     hmi_var_id=2, mcgs_kind=1) for path in paths]
        bridge = SimpleNamespace(cpu="Line/CPU-02", root_aliases={"CPU-02": "Cell.2", "CPU-03": "Cell"},
                                 _empty_root_aliases=None, catalog=lambda: (rows, {}, dict.fromkeys(paths)))
        with patch.object(pro, "_worker_map", return_value={paths[1]: "Speed"}) as mapping:
            result, _, _ = pro._catalog(bridge, {"tags": []})
        self.assertEqual(mapping.call_args.args[0], [paths[1]])
        self.assertEqual([r.symbolic_path for r in result], [paths[0], "Speed"])

    def test_device_match_by_path_and_versioned_ui(self):
        target = {"path": ["Bus", "-Cell"], "uid": "S7Plus.V2.ui"}
        self.assertTrue(pro._target_ok(target, ""))
        self.assertTrue(pro._target_ok(target, "bus/-cell"))
        self.assertFalse(pro._target_ok(target, "other/-cell"))

    def test_id_and_binding_readback_gate(self):
        ch = HmiChannelSnapshot(canonical_key="tia::Q13_7", hmi_channel_path=self.native, hmi_var_name=self.alias,
                                hmi_var_id=29, mcgs_kind=1)
        allocation = dict(path=self.native, hmi_name=self.alias, kind=1, objdata_id=29)
        for changed in (dict(hmi_var_id=30), dict(mcgs_kind=2), dict(canonical_key="tia::wrong"),
                        dict(hmi_channel_path="wrong"), dict(hmi_var_name="X")):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                pro._upserts([self.item], [replace(ch, **changed)], [allocation], False)


class ProOnlineTests(ProCase):
    """A recorded-shape runner. Never connects, activates, opens an editor or submits native requests."""

    def setUp(self):
        super().setUp()
        self.scope = self.work / "scope.json"
        self.scope.write_bytes(b"{}")
        self.cache = self.work / "p.aglink"
        self.cache.write_bytes(b"AGLINK\0\0mock")
        self.pin = pro._sha(self.scope)
        self.identity = dict(path=["设备0"], uid=str(self.work / "Siemens_S7plus_1200_1500_Tag.ui"))
        self.online = replace(self.binding, hmi_mode="online_pro",
                              hmi_options=dict(root_aliases={"G2_PLC_1": "PLC"}, scope_config=str(self.scope), scope_sha256=self.pin,
                                               aglink_cache=str(self.cache), evidence_dir=str(self.work),
                                               device_identity=self.identity))
        self.editor = dict(process_id=123, creation_filetime=456, native_thread_id=78,
                           engine_sha256="a" * 64, bridge_bootstrap_scope_sha256="b" * 64,
                           editor_image_sha256="c" * 64)
        self.manifest = dict(schema="mcgs-plc-tags/v1", driver_family="siemens-s7plus",
                             provenance=dict(aglink_cache_sha256=pro._sha(self.cache)),
                             tags=[dict(plc_tag="Q13_7", symbol_parts=["Q13_7"],
                                        container_kind="plc_tag_table", gvl="默认变量表")])
        self.calls = []
        self.adapter = McgsProAdapter(self.work, runner=self.run_mock)
        self.saved = False
        self.unavailable = False

    def base(self):
        return dict(ok=True, scope_sha256=self.pin, project=str(self.target), editor=self.editor,
                    project_sha256_before=pro._sha(self.target), project_sha256_after=pro._sha(self.target))

    def run_mock(self, command, *, tags=None, dry_run=True):
        self.calls.append((command, dry_run))
        result = self.base()
        result.update(target=self.identity)
        if command == pro.ProBridge.CATALOG:
            channels, variables = {}, {}
            if self.saved:
                channels[self.native] = dict(var_name=self.alias, var_id=29, var_type=1, vector_index=0,
                                             ch_index=0, scalar_index=10494, data_type=1, rw_dir=2)
                variables[self.alias.casefold()] = dict(name=self.alias, native_id=29, native_type=1)
            return dict(result, channels=channels, variables=variables, cpu="G2_PLC_1", root_alias=self.native.partition(".")[0])
        self.assertEqual(command, pro.ProBridge.SYNC)
        self.assertEqual(tags, [dict(tag=self.native, var_name=self.alias)])
        plan = dict(cache_sha256=pro._sha(self.cache), changed=True, selected_count=1,
                    planned_channels_added=1, planned_variables_created=1, planned_rebindings=0,
                    root_aliases={"G2_PLC_1": "PLC"}, live_project_key="G2_PLC_1",
                    apply_available=not (self.unavailable and dry_run))
        if self.unavailable and dry_run:
            plan["requires_empty_g2_preparation"] = True
        stages = dict(baseline=dict(target=self.identity, channel_count=0, variable_count=0), plan=plan)
        row = dict(tags[0], native_type=1, data_type=1, existing_channel=False, create_variable=True, rw_dir=2)
        result.update(family="pro", device="设备0", driver="siemens-s7plus", dry_run=dry_run, automatic_retry=False,
                      stages=stages, status="planned" if dry_run else "verified", planned_channels=[row])
        if not dry_run:
            self.target.write_bytes(b"mock save")
            self.saved = True
            sha = pro._sha(self.target)
            if self.unavailable:
                stages["prepare_empty_g2"] = dict(verified=True, save_attempted=True, isolated_copy=str(self.target))
            stages["import"] = dict(channels_added=1, variables_created=1, verified_scalar_indices=1)
            stages["save"] = dict(root_save_verified=True, project_sha256=sha)
            stages["memory"] = stages["saved"] = dict(readback_ok=True, channel_count=1, variable_count=1)
            stages["root85"] = dict(project_sha256=sha, project_sha256_before_worker=sha,
                                    native_check_passed=True, error_count=0, warning_count=1,
                                    warnings=[dict(severity="warning", native_cells=["mock warning"])])
            result.update(project_sha256_after=sha, original_root85=dict(
                kind="project-check-original-root85", original_full_project_worker_called=True,
                original_worker_call_entered=True, original_worker_returned=True, original_worker_return_int32=0,
                native_check_passed=True, error_warning_counts_known=True, all_error_warning_records_covered=True,
                error_count=0, warning_count=1, state_after=dict(root_compile_valid_raw=1),
                project_sha256_before_worker=sha, project_sha256_after_worker=sha))
        return result

    @unittest.skipUnless(_HAS_CLI, "需要桥接命令行解析源码")
    def test_installed_pro_s7plus_cli_parser(self):
        # Parse and validate s7plus_options only. Never call main, sync, submit, or configure.
        code = """
import sys, json
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import sync_plc_to_hmi_online as cli
p=cli.build_parser()
for argv in json.load(sys.stdin):
    args=p.parse_args(argv)
    opt, importing, source=cli.s7plus_options(args, Path(args.out_dir))
    assert args.subcommand=='sync' and args.family=='pro' and args.driver=='siemens-s7plus'
    assert args.scope_sha256==cli.sha256_file(Path(args.scope_config))
    assert args.resume_report is None and args.activate_candidate is False and not args.connection
    assert args.device_path_file and args.batch_size==2000 and importing['save'] is False
    assert opt['auto_create_variables'] and opt['bind_variables'] and opt['skip_existing_channels']
    assert not opt['import_all'] and not opt['include_udts'] and opt['tags'][0]['var_name']=='设备0_PLC_Tags_默认变量表_Q13_7'
    assert not args.dry_run or args.prepare_empty_g2 is None
"""
        (self.work / "tags.json").write_text(json.dumps([dict(tag=self.native, var_name=self.alias)]), encoding="utf-8")
        (self.work / "identity.json").write_text(json.dumps(self.identity), encoding="utf-8")
        cases = []
        for prepare in (None, str(self.target)):
            self.online.hmi_options["prepare_empty_g2"] = prepare
            for policy in ("native", "tia"):
                client = pro.ProBridge(replace(self.online, s7plus_direction_policy=policy), runner=self.run_mock)
                for dry in (True, False):
                    argv = client.build_command(self.work, dry_run=dry)
                    self.assertEqual("--dry-run" in argv, dry)
                    self.assertEqual("--prepare-empty-g2" in argv, bool(prepare) and not dry)
                    self.assertEqual("--s7plus-direction-policy" in argv, policy == "native")
                    self.assertEqual(argv[argv.index("--project") + 1], str(self.target))
                    cases.append(argv[argv.index("sync-plc-online") + 1:])
        proc = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code,
                               str(_CLI)], input=json.dumps(cases), capture_output=True,
                              cwd=self.work, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.calls)

    @requires_codecs
    def test_public_online_preview_and_commit(self):
        with patch.object(pro, "_manifest", return_value=self.manifest):
            self.assertEqual(self.adapter.snapshot(self.online), [])
            dry = self.adapter.execute(self.online, [self.item], **self.args)
            self.assertFalse(dry.receipt["native_compile_verified"] or dry.receipt["committed"])
            self.assertEqual(pro._sha(self.target), self.sha)
            output = self.adapter.execute(self.online, [self.item], dry_run=False, backup=self.backup(), **self.args)
        self.assertEqual([c[1] for c in self.calls if c[0] == pro.ProBridge.SYNC], [True, True, False])
        self.assertEqual((output.upserts[0].hmi_var_id, output.upserts[0].rw_dir), (29, None))
        self.assertEqual(output.receipt["allocations"][0]["driver_rw_dir"], 2)
        self.assertTrue(output.receipt["independent_readback"] and output.receipt["native_compile_verified"])
        self.assertEqual(output.receipt["warning_count"], 1)
        self.assertFalse(list(self.work.glob("pro-pending-*")))

    def test_mismatched_scope_project_editor_and_device(self):
        for change in (dict(scope_sha256="a" * 64), dict(prepare_empty_g2=True),
                       dict(prepare_empty_g2=str(self.work / "another.MCP")), dict(resume_report="bad"),
                       dict(batch_size=True), dict(activate_candidate=True), dict(batch_size=1 << 31)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                pro.ProBridge(replace(self.online, hmi_options={**self.online.hmi_options, **change}))
        for change in (dict(scope_sha256="b" * 64), dict(project="another.MCP"),
                       dict(editor={}), dict(target=dict(path=["设备1"], uid="other")),
                       dict(native_outcome_unknown=True), dict(native_result_may_be_partial=True)):
            def runner(command):
                return dict(self.run_mock(command), **change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                pro.read_online(self.online, runner=runner)

    def test_catalog_rejects_orphan_and_duplicate_scalar(self):
        self.saved = True
        for key, value in (("var_id", 1), ("var_type", 2), ("vector_index", 9), ("rw_dir", True)):
            def runner(command):
                result = self.run_mock(command)
                result["channels"][self.native][key] = value
                return result
            with self.subTest(key=key), self.assertRaises(ValueError):
                pro.read_online(self.online, runner=runner)
        def duplicate(command):
            r = self.run_mock(command)
            r["channels"]["PLC.Tags.默认变量表.other"] = dict(
                r["channels"][self.native], vector_index=1, ch_index=1, var_id=0xffffffff, var_name="")
            return r
        with self.assertRaises(ValueError):
            pro.read_online(self.online, runner=duplicate)

    def test_changed_disk_between_catalog_and_preview_aborts_before_submission(self):
        bridge = pro.ProBridge(self.online, runner=self.run_mock)
        bridge.catalog()
        self.target.write_bytes(b"external edit")
        with self.assertRaises(ValueError):
            bridge.sync([dict(tag=self.native, var_name=self.alias)], dry_run=True, before_counts=(0, 0))
        self.assertEqual(self.calls, [(bridge.CATALOG, True)])

    def test_f4_zero_must_be_known_and_exact_integer(self):
        report = self.run_mock(pro.ProBridge.SYNC, tags=[dict(tag=self.native, var_name=self.alias)], dry_run=False)
        self.assertEqual(pro._check_root85(report)["error_count"], 0)
        for change in (dict(original_worker_return_int32=False), dict(original_worker_return_int32=1),
                       dict(error_count=1), dict(error_count=False), dict(error_warning_counts_known=False),
                       dict(original_worker_returned=False), dict(native_check_passed=False),
                       dict(state_after=dict(root_compile_valid_raw=True)), dict(state_after=dict(root_compile_valid_raw=0)),
                       dict(warning_count=0), dict(kind="compile"), dict(all_error_warning_records_covered=False)):
            broken = dict(report, original_root85={**report["original_root85"], **change})
            with self.subTest(change=change), self.assertRaises(ValueError):
                pro._check_root85(broken)
        report["stages"]["save"]["root_save_verified"] = False
        with self.assertRaises(ValueError):
            pro._check_root85(report)

    @requires_codecs
    def test_preview_unavailable_needs_explicit_preparation(self):
        self.unavailable = True
        with patch.object(pro, "_manifest", return_value=self.manifest):
            backup = self.backup()
            with self.assertRaisesRegex(ValueError, "prepare_empty_g2"):
                self.adapter.execute(self.online, [self.item], dry_run=False, backup=backup, **self.args)
            self.assertFalse(self.saved)
            self.online.hmi_options["prepare_empty_g2"] = str(self.target)
            result = self.adapter.execute(self.online, [self.item], dry_run=False, backup=backup, **self.args)
            self.assertTrue(result.receipt["committed"])

    def test_tia_policy_only_sets_explicit_requested_direction(self):
        ro = replace(self.item, new_tag=replace(self.tag, access="RO"))
        self.assertEqual(pro._select_online(self.online, [ro])[0]["rw_dir"], 0)
        tia = replace(self.online, s7plus_direction_policy="tia")
        self.assertEqual(pro._select_online(tia, [ro])[0]["rw_dir"], 0)
        self.assertEqual(pro._select_online(tia, [self.item])[0]["rw_dir"], 2)
        for allowed, expected in ((False, 0), (None, 0), (True, 2)):
            item = replace(self.item, new_tag=replace(self.tag, external_writable=allowed))
            self.assertEqual(pro._select_online(tia, [item])[0]["rw_dir"], expected)
            selected, = pro._select_online(self.online, [item])
            if allowed is True:
                self.assertNotIn("rw_dir", selected)
            else:
                self.assertEqual(selected["rw_dir"], 0)

    @requires_codecs
    def test_timeout_blocks_replay_even_from_fresh_adapter(self):
        writes = []
        def timeout(command, **kwargs):
            if command == pro.ProBridge.SYNC and not kwargs["dry_run"]:
                writes.append(command)
                raise subprocess.TimeoutExpired("mock", 180)
            return self.run_mock(command, **kwargs)
        backup = self.backup()
        with patch.object(pro, "_manifest", return_value=self.manifest):
            for reason in (RuntimeError, FileExistsError):
                with self.assertRaises(reason):
                    pro.execute_online(self.online, [self.item], dry_run=False, backup=backup, runner=timeout,
                                       **self.args)
        self.assertEqual(writes, [pro.ProBridge.SYNC])
        self.assertEqual(pro._sha(self.target), self.sha)
        self.assertEqual(len(list(self.work.glob("pro-pending-*"))), 1)

    def test_client_rejects_unknown_outcome_without_replay(self):
        def lost(command):
            self.calls.append(command)
            raise TimeoutError()
        bridge = pro.ProBridge.from_binding(self.online, runner=lost)
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "禁止重放"):
                bridge.catalog()
        self.assertEqual(self.calls, [bridge.CATALOG])

    @requires_codecs
    def test_rebinding_and_wrong_cache_halt_before_import(self):
        def runner(command, **kwargs):
            report = self.run_mock(command, **kwargs)
            if command == pro.ProBridge.SYNC:
                report["stages"]["plan"]["planned_rebindings"] = 1
            return report
        with patch.object(pro, "_manifest", return_value=self.manifest):
            with self.assertRaises(ValueError):
                pro.execute_online(self.online, [self.item], dry_run=False, backup=self.backup(),
                                   runner=runner, **self.args)
            self.cache.write_bytes(b"other cache")
            with self.assertRaises(RuntimeError):
                pro.execute_online(self.online, [self.item], runner=runner, **self.args)
        self.assertFalse(self.saved)

    @requires_codecs
    def test_catalog_uses_native_folder_for_existing_plc_symbol(self):
        self.manifest["tags"][0]["folder_path"] = ["产线.1"]
        folder_path = 'PLC.Tags."产线.1".默认变量表.Q13_7'

        def runner(command, **kwargs):
            return dict(self.run_mock(command, **kwargs), available_paths=[folder_path])

        bridge = pro.ProBridge(self.online, runner=runner)
        selected = pro._select_online(self.online, [self.item])
        pro._catalog(bridge, self.manifest, selected)
        self.assertEqual(selected[0]["tag"], folder_path)

    @requires_codecs
    def test_empty_g2_cpu_prefix_normalized_before_exact_manifest_match(self):
        self.manifest["tags"][0]["folder_path"] = ["G2_PLC_1.产线"]
        folder = 'G2_PLC_1.Tags."G2_PLC_1.产线".默认变量表.Q13_7'
        self.native = 'PLC.Tags."G2_PLC_1.产线".默认变量表.Q13_7'
        self.alias = native_name("mcgs_pro", "siemens_s7plus", self.online.hmi_device, self.native)
        self.item, = build_plan([], [replace(self.tag, hmi_channel_path=self.native)], [], binding=self.online).items
        self.assertEqual((self.item.native_channel_path, self.item.hmi_var_name), (self.native, self.alias))

        def runner(command, **kwargs):
            report = self.run_mock(command, **kwargs)
            if command == pro.ProBridge.CATALOG:
                report["available_paths"] = [folder]
            return report

        # Preserve the CPU spelling inside a quoted folder. Only the first
        # path component is a root. This long name must not reach the writer.
        bridge = pro.ProBridge(self.online, runner=runner)
        selected = pro._select_online(self.online, [self.item])
        pro._catalog(bridge, self.manifest, selected)
        self.assertEqual((selected[0]["tag"], selected[0]["var_name"]), (self.native, self.alias))
        self.assertEqual(bridge._empty_root_aliases, {"G2_PLC_1": "PLC"})
        self.assertEqual(self.calls, [(pro.ProBridge.CATALOG, True)])
        self.assertEqual(pro._sha(self.target), self.sha)

    @requires_codecs
    def test_online_pro_exact_62_bytes_reaches_native_preview_after_root_normalization(self):
        self.manifest["tags"][0]["folder_path"] = ["产线第01组"]
        folder = "G2_PLC_1.Tags.产线第01组.默认变量表.Q13_7"
        self.native = "PLC.Tags.产线第01组.默认变量表.Q13_7"
        self.alias = native_name("mcgs_pro", "siemens_s7plus", self.online.hmi_device, self.native)
        self.assertEqual(len(self.alias.encode("utf-16-le")), 62)
        item, = build_plan([], [replace(self.tag, hmi_channel_path=self.native)], [], binding=self.online).items
        self.assertEqual((item.native_channel_path, item.hmi_var_name), (self.native, self.alias))

        def runner(command, **kwargs):
            report = self.run_mock(command, **kwargs)
            if command == pro.ProBridge.CATALOG:
                report["available_paths"] = [folder]
            return report

        with patch.object(pro, "_manifest", return_value=self.manifest):
            result = pro.execute_online(self.online, [item], runner=runner, **self.args)
        self.assertEqual(result.receipt["plan"]["root_aliases"], {"G2_PLC_1": "PLC"})
        self.assertEqual(self.calls, [(pro.ProBridge.CATALOG, True), (pro.ProBridge.SYNC, True)])
        self.assertEqual(pro._sha(self.target), self.sha)

    def test_pro_long_names_negotiate_capabilities_before_import(self):
        item = self.long_item(64)
        with patch.object(pro, "_manifest", return_value=self.manifest), patch.object(pro, "_execute_offline") as offline:
            for dry in (True, False):
                with self.assertRaisesRegex(ValueError, "62 字节.*offline_mcp"):
                    pro.execute_online(self.online, [item], runner=self.run_mock, dry_run=dry,
                                       backup=None if dry else self.backup(), **self.args)
            offline.assert_not_called()
        self.assertEqual(self.calls, [(pro.ProBridge.CATALOG, True)] * 2)
        self.assertFalse(self.saved)
        self.assertEqual(pro._sha(self.target), self.sha)

    def long_item(self, size):
        suffix = ".默认变量表.Q13_7"
        folder = "组" * (size // 2 - len("设备0_PLC.Tags." + suffix))
        self.manifest["tags"][0]["folder_path"] = [folder]
        self.native = "PLC.Tags." + folder + suffix
        self.alias = native_name("mcgs_pro", "siemens_s7plus", self.online.hmi_device, self.native)
        self.assertEqual(len(self.alias.encode("utf-16-le")), size)
        path = self.native.replace("PLC.", "G2_PLC_1.", 1)
        item, = build_plan([], [replace(self.tag, hmi_channel_path=self.native)], [], binding=self.online).items
        self.assertEqual((item.native_channel_path, item.hmi_var_name), (self.native, self.alias))
        return item

    def long_runner(self, command, **kwargs):
        report = self.run_mock(command, **kwargs)
        if command == pro.ProBridge.CATALOG:
            report["stages"] = {"capabilities": {"features": ["pro-s7plus-name-512/v1"]}}
            report["available_paths"] = [self.native.replace("PLC.", "G2_PLC_1.", 1)]
        return report

    def stage_long_bridge(self):
        pointer = fake_pro_delivery(self, set_root=False)
        # The pointer verifier sees the fixture while the worker still imports
        # the real Python codecs. No installed DLL or pointer is needed.
        self.enterContext(patch("engine.adapters.hmi.mcgs_stu_bridge._skill_root",
                                return_value=Path(pointer["bundle_root"]).parent))
        self.engine_digest = pointer["packaged_engine_sha256"]
        return Path(pointer["bundle_root"]) / "engine/business/McgsEngineering.Portable.dll"

    @requires_codecs
    def test_long_pro_preview_commit_and_readback_never_shorten_name(self):
        self.stage_long_bridge()
        self.editor["engine_sha256"] = self.engine_digest
        with patch.object(pro, "_manifest", return_value=self.manifest):
            for size in (64, 136, 270, 512):
                with self.subTest(size=size):
                    item = self.long_item(size)
                    preview = pro.execute_online(self.online, [item], runner=self.long_runner, **self.args)
                    self.assertFalse(preview.receipt["committed"])
                    self.assertEqual(self.calls[-1], (pro.ProBridge.SYNC, True))
            result = pro.execute_online(self.online, [item], runner=self.long_runner,
                                        dry_run=False, backup=self.backup(), **self.args)
        self.assertEqual(result.upserts[0].hmi_var_name, self.alias)
        self.assertEqual(result.upserts[0].hmi_var_id, 29)
        self.assertTrue(result.receipt["independent_readback"])
        self.assertFalse(list(self.work.glob("pro-pending-*")))

    @requires_codecs
    def test_new_pointer_never_overrides_old_live_editor(self):
        self.stage_long_bridge()
        item = self.long_item(64)
        self.editor["engine_sha256"] = "0" * 64
        with patch.object(pro, "_manifest", return_value=self.manifest):
            for dry in (True, False):
                with self.assertRaisesRegex(ValueError, "旧版 Pro.*62 字节.*offline_mcp"):
                    pro.execute_online(self.online, [item], runner=self.run_mock, dry_run=dry,
                                       backup=None if dry else self.backup(), **self.args)
        self.assertEqual(self.calls, [(pro.ProBridge.CATALOG, True)] * 2)
        self.assertFalse(self.saved)
        self.assertFalse(list(self.work.glob("pro-pending-*")))
        self.assertEqual(pro._sha(self.target), self.sha)

    def test_pro_514_bytes_refused_before_any_catalog(self):
        item = self.long_item(514)
        with self.assertRaisesRegex(ValueError, "512.*offline_mcp"):
            pro.execute_online(self.online, [item], runner=self.long_runner, **self.args)
        self.assertFalse(self.calls)

    def test_verified_scope_connection_and_active_engine_must_all_match(self):
        dll = self.stage_long_bridge()
        self.editor["engine_sha256"] = self.engine_digest
        self.long_item(64)
        self.scope.write_text(json.dumps(dict(runtime_root=str(self.work))), encoding="utf-8")
        self.pin = pro._sha(self.scope)
        active = dict(assembly=str(dll), sha256=self.engine_digest, engine_scope_sha256=self.pin,
                      bootstrap_scope_sha256=self.editor["bridge_bootstrap_scope_sha256"])
        runtime = self.work / "active-engine.json"
        connection = self.work / "connection.json"
        self.online.hmi_options.update(connection=str(connection), scope_sha256=self.pin)
        receipt = dict(family="pro", status="connected", scope_config=str(self.scope), scope_sha256=self.pin,
                       target=dict(pid=123, creation_filetime=456, ui_thread=78), active_engine=active)
        connection.write_text(json.dumps(receipt), encoding="utf-8")
        runtime.write_text(json.dumps(active), encoding="utf-8")
        client = pro.ProBridge(self.online, runner=self.long_runner)
        client.catalog()
        tags = [dict(tag=self.native, var_name=self.alias)]
        client.sync(tags, dry_run=True, before_counts=(0, 0))
        bad = dict(active, sha256="0" * 64)
        fake_dll = self.work / "substitute.dll"
        fake_dll.write_bytes(b"different")
        for changed, disk in ((dict(receipt, active_engine=bad), active),
                              (dict(receipt, engine_sha256="0" * 64), active),
                              (dict(receipt, queue_liveness={"verified": False}), active),
                              (receipt, bad), (receipt, dict(active, assembly=str(fake_dll))),
                              (receipt, dict(active, engine_scope_sha256="f" * 64)), (receipt, {})):
            connection.write_text(json.dumps(changed), encoding="utf-8")
            runtime.write_text(json.dumps(disk), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "62 字节.*offline_mcp"):
                client.sync(tags, dry_run=False, before_counts=(0, 0))
        self.assertEqual(self.calls, [(pro.ProBridge.CATALOG, True), (pro.ProBridge.SYNC, True)])
        self.assertFalse(self.saved)

    @unittest.skipUnless(_HAS_CLI, "需要桥接命令行解析源码")
    def test_cli_connection_pin_is_consumed_by_installed_pro_scope_parser(self):
        self.stage_long_bridge()
        self.editor["engine_sha256"] = self.engine_digest
        self.long_item(512)
        bridge = pro.ProBridge(self.online, runner=self.long_runner)
        bridge.catalog()
        pin = bridge._pin_editor(self.work)
        (self.work / "tags.json").write_text(json.dumps([dict(tag=self.native, var_name=self.alias)]))
        (self.work / "identity.json").write_text(json.dumps(self.identity))
        argv = bridge.build_command(self.work, dry_run=False, editor_pin=pin)
        self.assertNotIn("--scope-config", argv)
        # Only parse arguments and read the detached pin. Never configure a queue.
        code = """
import sys,json
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import sync_plc_to_hmi_online as cli
from pro_s7plus_bridge import scope_for
args=cli.build_parser().parse_args(json.load(sys.stdin))
opt,_,_=cli.s7plus_options(args,Path(args.out_dir))
assert len(opt['tags'][0]['var_name'].encode('utf-16-le'))==512
path,pin,expected=scope_for(args)
print(json.dumps([str(path),pin,expected]))
"""
        result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code,
                                 str(_CLI)], cwd=self.work,
                                input=json.dumps(argv[argv.index("sync-plc-online") + 1:]),
                                text=True, encoding="utf-8", timeout=30, capture_output=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(result.returncode, 0, result.stderr)
        scope, digest, expected = json.loads(result.stdout)
        self.assertEqual((Path(scope), digest), (self.scope, self.pin))
        self.assertEqual(expected, {k: v for k, v in self.editor.items() if k != "editor_image_sha256"})

    @requires_codecs
    def test_changed_native_folder_refuses_stale_name_before_sync(self):
        self.manifest["tags"][0]["folder_path"] = ["新组"]
        def runner(command, **kwargs):
            report = self.run_mock(command, **kwargs)
            if command == pro.ProBridge.CATALOG:
                report["available_paths"] = ["G2_PLC_1.Tags.新组.默认变量表.Q13_7"]
            return report

        with patch.object(pro, "_manifest", return_value=self.manifest), self.assertRaisesRegex(ValueError, "重新扫描"):
            pro.execute_online(self.online, [self.item], runner=runner, **self.args)
        self.assertEqual(self.calls, [(pro.ProBridge.CATALOG, True)])
        self.assertEqual(pro._sha(self.target), self.sha)

    @requires_codecs
    def test_empty_g2_explicit_path_still_needs_exact_root_and_manifest_symbol(self):
        for path, error in (("G2_PLC_1.Tags.默认变量表.Q13_7", None),
                            ("G2_PLC_10.Tags.默认变量表.Q13_7", "选点根"),
                            ("G2_PLC_1.Tags.默认变量表.Wrong", "采集 PLC 符号")):
            overrides = {"Q13_7": path}
            binding = replace(self.online, hmi_options=dict(self.online.hmi_options, native_paths=overrides))
            selected = pro._select_online(binding, [self.item])
            bridge = pro.ProBridge(binding, runner=self.run_mock)
            with self.subTest(path=path):
                if error:
                    with self.assertRaisesRegex(ValueError, error):
                        pro._catalog(bridge, self.manifest, selected, overrides)
                else:
                    pro._catalog(bridge, self.manifest, selected, overrides)
                    self.assertEqual(selected[0]["tag"], self.native)

    @requires_codecs
    def test_existing_channels_keep_original_cpu_root(self):
        self.saved = True
        self.native = "G2_PLC_1.Tags.默认变量表.Q13_7"
        self.alias = native_name("mcgs_pro", "siemens_s7plus", self.online.hmi_device, self.native)
        selected = pro._select_online(self.online, [self.item])
        rows, _, _ = pro._catalog(pro.ProBridge(self.online, runner=self.run_mock), self.manifest, selected)
        self.assertEqual(selected[0]["tag"], self.native)
        self.assertEqual(rows[0].hmi_channel_path, self.native)
        self.assertEqual(rows[0].hmi_var_name, self.alias)
        self.assertEqual(rows[0].symbolic_path, "Q13_7")

    @requires_codecs
    def test_existing_root_wins_over_detached_cpu_mapping(self):
        self.saved = True
        self.native = "Line2.Tags.默认变量表.Q13_7"
        self.alias = native_name("mcgs_pro", "siemens_s7plus", self.online.hmi_device, self.native)
        paths = {"Q13_7": "G2_PLC_1.Tags.默认变量表.Q13_7"}
        binding = replace(self.online, hmi_options=dict(self.online.hmi_options, native_paths=paths))
        selected = pro._select_online(binding, [self.item])
        pro._catalog(pro.ProBridge(binding, runner=self.run_mock), self.manifest, selected, paths)
        self.assertEqual(selected[0]["tag"], self.native)

    @requires_codecs
    def test_empty_g2_refuses_inconsistent_root_evidence_before_import(self):
        for change in (dict(root_aliases=None), dict(root_aliases={"Other": "PLC"}),
                       dict(root_aliases={"G2_PLC_1": "PLC", "Other": "PLC"}),
                       dict(root_aliases={"G2_PLC_1": "Other"}), dict(live_project_key="Other")):
            def runner(command, **kwargs):
                report = self.run_mock(command, **kwargs)
                if command == pro.ProBridge.SYNC:
                    report["stages"]["plan"].update(change)
                return report
            with self.subTest(change=change), patch.object(pro, "_manifest", return_value=self.manifest):
                with self.assertRaisesRegex(ValueError, "根别名"):
                    pro.execute_online(self.online, [self.item], dry_run=False,
                                       backup=self.backup(), runner=runner, **self.args)
            self.assertFalse(self.saved)
            self.assertNotIn((pro.ProBridge.SYNC, False), self.calls)

    @requires_codecs
    def test_ambiguous_native_folder_rejected_before_plan(self):
        def runner(command, **kwargs):
            return dict(self.run_mock(command, **kwargs),
                        available_paths=["PLC.Tags.A.默认变量表.Q13_7", "PLC.Tags.B.默认变量表.Q13_7"])

        bridge = pro.ProBridge(self.online, runner=runner)
        with self.assertRaisesRegex(ValueError, "不唯一"):
            pro._catalog(bridge, self.manifest, pro._select_online(self.online, [self.item]))

    @unittest.skipUnless(_HAS_CLI, "需要 Pro 回执解析源码")
    def test_receipt_files_allow_root85_compaction_and_detect_corruption(self):
        # Replay local response data only. The isolated worker never creates a native queue here.
        out = self.work / "receipts"
        out.mkdir()
        r = self.run_mock(pro.ProBridge.SYNC, tags=[dict(tag=self.native, var_name=self.alias)], dry_run=False)
        raw = r.pop("original_root85")
        planned = r.pop("planned_channels")
        aliases = r["stages"]["plan"].pop("root_aliases")
        key = r["stages"]["plan"].pop("live_project_key")
        r["stages"]["save"]["project_sha256"] = self.sha
        f4 = r["stages"]["root85"]
        f4.update(project_sha256_before_worker=self.sha, byte_length=self.target.stat().st_size)
        doc = dict(root="0x10001000", root_modified=0, actual_project=str(self.target))
        raw.update(ok=True, project_sha256_before_worker=self.sha, bridge_flush_or_root_save_called=False,
                   state_before=dict(doc, project_sha256=self.sha),
                   state_after=dict(doc, project_sha256=pro._sha(self.target), root_compile_valid_raw=1,
                                    error_warning_counts_known=True, error_count=0, warning_count=1),
                   original_diagnostic_report=dict(same_check_operation_verified=True, error_count=0,
                       source="original-Root85-ObjectErrorDlg-completed-report", warning_count=1,
                       all_native_rows=f4["warnings"]))
        fields = dict(ok=True, error_count=0, warning_count=1, error_warning_counts_known=True,
                      native_configuration_check_completed=True, native_configuration_check_passed=True,
                      native_configuration_check_verified=True, native_configuration_check_return_int32=0,
                      root_save_requested=False)
        result = dict(fields, explicit_child_flushes_requested=False, all_error_warning_records_covered=True,
                      actions=[dict(unit=raw["kind"], apply=raw)])
        direct = dict(action_id="root85", direct_summary=dict(root=doc["root"], root_modified=0,
                      project_path=str(self.target), disk_sha256=self.sha), result=result)
        r["requests"] = []
        for phase in ("capabilities", "plan", "import", "memory", "save", "root85", "saved"):
            file = out / (phase + ".receipt.json")
            rec = dict(phase=phase, request_id="req_" + phase, queue_request_sha256="a" * 64, receipt=str(file))
            op = "engineering-edit-batch" if phase in ("save", "root85", "import") else "engineering-edit-inspect"
            response = dict(ok=True, op=op, actual_project=str(self.target), request_id=rec["request_id"],
                            engineering_delivery_scope_sha256=self.pin, queue_request_sha256="a" * 64)
            if phase == "plan":
                response.update(write_attempted=False, action_preimages=[
                    dict(kind="device-s7plus-plan", before=dict(channels=planned, root_aliases=aliases,
                                                              live_project_key=key))])
            elif phase == "import":
                response.update(root_save_requested=False, direct_action_results=[dict(
                    action_id="device-s7plus-import", result=dict(explicit_child_flushes_requested=False))])
            elif phase == "root85":
                response.update(fields, execution_mode="direct", requested_action_count=1, completed_action_count=1,
                                native_result_may_be_partial=False, direct_action_results=[direct])
            file.write_text(json.dumps(response), encoding="utf-8")
            r["requests"].append(dict(rec, op=op, receipt_sha256=pro._sha(file)))
        report = pro._read_receipts(r, out, False)
        self.assertEqual(report["stages"]["plan"]["root_aliases"], {"G2_PLC_1": "PLC"})
        self.assertEqual(report["stages"]["plan"]["live_project_key"], "G2_PLC_1")
        self.assertEqual(pro._check_root85(report)["project_sha256"], pro._sha(self.target))
        self.assertNotEqual(f4["project_sha256_before_worker"], f4["project_sha256"])
        (out / "root85.receipt.json").write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "root85"):
            pro._read_receipts(r, out, False)
