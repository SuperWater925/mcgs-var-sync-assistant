"""Final audit G/H/O. Detached TIA permissions with synthetic Stu and Pro archives."""
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.test_pro_s7_compat import ALIAS, CPU, SCRIPTS, folder_inventory, grouped, payload, wire


def setUpModule():
    unittest.addModuleCleanup(sys.path.__setitem__, slice(None), sys.path[:])
    sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "native")]
    global tia, offline, online, tool, stu
    import plc_export_tia_tags as tia
    import sync_plc_to_hmi_offline as offline
    import sync_plc_to_hmi_online as online
    import native_tool as tool
    import test_offline_s7plus_sync as stu


class ManifestAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cache = self.root / "input.aglink"
        self.cache.write_bytes(wire.CACHE)
        self.file = self.root / "symbols.json"
        self.paths = self.root / "paths.json"
        self.raw = folder_inventory()
        self.raw.pop("manifest_sha256")
        sample = wire.selection()
        rows = tuple(replace(ch, path=ch.path.replace(".Blocks.DB.", ".Blocks.Folder.DB."))
                     for ch in sample.channels)
        self.sample = replace(sample, tree=grouped(), channels=rows)
        self.tags = [row.path for row in rows[3:5]]
        self.paths.write_text(json.dumps(self.tags), encoding="utf8")
        self.wd = wire.wnd(private=payload(indices=(), declared=CPU))
        self.export = self.baseline(self.wd, wire.database(), pro=True)

    @staticmethod
    def baseline(wd, od, *, pro=False):
        blobs = {("WndDevice", "1"): wd, ("System", "ObjData"): od}
        index = {"sha256": "a" * 64}
        if pro:
            index.update(project_family="Pro", project_version="McgsPro 3.5.2.12210")
            blobs["System", "MCGSVER"] = (index["project_version"] + "\0").encode("utf-16le")
        proof = {table: {key: {field: f"binary:{len(data)}:{sha256(data).hexdigest()}"}}
                 for table, key, field, data in (("WndDevice", "1", "lbObjects", wd),
                                                 ("System", "ObjData", "lbContext", od))}
        return SimpleNamespace(index=index, fp={"fingerprints": proof}, rows=blobs,
                               blob=lambda table, key, field: blobs[table, key])

    def stage(self, selection):
        args = SimpleNamespace(tia_tags_manifest=self.file, tia_plc=CPU, tia_project=None, tags_file=selection,
                               cache_receipt=None, aglink_cache=self.cache, s7plus_driver_dir=None,
                               native_timeout=None, include_udts=False, import_all=False, s7plus_direction_policy="tia")
        work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.root)))
        _, source = offline.siemens_source(args, work)
        offline.verify_staged_tia_manifest(source)
        return source

    def dispatch(self, output, selection, *, policy="tia", staged=None):
        sample = replace(self.sample, cache=self.cache.read_bytes())
        with patch("s7plus_native_source.prepare_selection", return_value=sample):
            return tool.sync_s7plus_offline(self.export, output, aglink_cache=self.cache, tia_plc=CPU,
                                            tags_manifest=staged, tags_file=selection, direction_policy=policy)

    def online_options(self, flag, family):
        args = online.build_parser().parse_args([
            "sync", "--family", family, "--driver", online.S7PLUS_DRIVER, "--project", str(self.root / "fixture.MCP"),
            "--out-dir", str(self.root), "--aglink-cache", str(self.cache), "--tia-plc", CPU, flag, str(self.file)])
        return args, *online.s7plus_options(args, self.root)

    def test_empty_pro_same_shape_other_cache_cannot_grant_write_even_without_db_lift(self):
        self.cache.write_bytes(wire.CACHE + b"-different-version")
        detached = tia.normalize_manifest(dict(self.raw, provenance={}))
        self.file.write_text(json.dumps(detached), encoding="utf8")
        for selection in (self.file, self.paths):
            source = self.stage(selection)
            for policy in ("tia", "native"):
                with self.subTest(selection=selection, policy=policy):
                    out = self.root / "rejected"
                    with self.assertRaisesRegex(ValueError, "方向"):
                        self.dispatch(out, selection, policy=policy, staged=source["manifest_path"])
                    self.assertFalse(out.exists())
        # The independent symbolic file also cannot grant permissions by itself.
        with self.assertRaisesRegex(ValueError, "方向"):
            self.dispatch(self.root / "explicit", self.file)
        self.assertFalse((self.root / "explicit").exists())
        forged = dict(cache_sha256=tool.sha(self.cache.read_bytes()), cache_snapshot_matched=True,
                      manifest_source_attestation="manifest_cache_hash")
        sample = replace(self.sample, cache=self.cache.read_bytes(), provenance=forged)
        plan = wire.plan(self.wd, native=sample, manifest=detached, explicit_tags=self.tags)
        self.assertEqual([(r["native_access"], r["planned_access"]) for r in plan["allocated_objects"]],
                         [(2, 0), (2, 0)])
        with self.assertRaisesRegex(RuntimeError, "方向"):
            offline.verify_pro_plan(plan)

    def test_empty_pro_cache_pin_preserves_both_writes_and_rejects_drift(self):
        self.file.write_text(json.dumps(tia.normalize_manifest(self.raw)), encoding="utf8")
        for selection in (self.file, self.paths):
            source = self.stage(selection)
            out = self.root / selection.stem
            plan = self.dispatch(out, selection, staged=source["manifest_path"])
            offline.verify_pro_plan(plan)
            delta = offline.siemens_expected_delta(Path(plan["manifest"]), "1", self.export.index["sha256"])
            self.assertEqual(set(delta), {("WndDevice", "1", "lbObjects"), ("System", "ObjData", "lbContext")})
            self.assertEqual([(r["path"], r["native_access"], r["planned_access"]) for r in plan["allocated_objects"]],
                             [(ALIAS + f".Blocks.Folder.DB.温度[{i}]", 2, 2) for i in (-1, 0)])
            wd = (out / "WndDevice_1_lbObjects.bin").read_bytes()
            self.assertEqual(wire.decode(wd).require_selection_source().indices, (3, 4))
            self.assertEqual(wire.audit(wd, (out / "System_ObjData_lbContext.bin").read_bytes())["bound_objects_checked"], 2)
        self.cache.write_bytes(wire.CACHE + b"-other")
        with self.assertRaisesRegex(ValueError, "cache"):
            self.stage(self.file)
        with self.assertRaisesRegex(ValueError, "cache"):
            self.dispatch(self.root / "wrong", self.paths, staged=self.file)
        self.assertFalse((self.root / "wrong").exists())

    def test_empty_pro_matching_snapshot_is_sufficient_but_boolean_or_partial_is_not(self):
        from s7plus_aglink import expected_staging
        snapshot = {"Demo.ap21": "a" * 64, "System/PEData.plf": "b" * 64}
        doc = tia.normalize_manifest(dict(self.raw, provenance=dict(snapshot_files_sha256=snapshot)))
        proof = dict(cache_sha256=tool.sha(self.sample.cache), cache_receipt_sha256="f" * 64,
                     cache_source_sha256="a" * 64, staged_project_pre_post_sha256=expected_staging(snapshot, False))

        def plan(**changes):
            return wire.plan(self.wd, native=replace(self.sample, provenance=dict(proof, **changes)),
                             manifest=doc, explicit_tags=self.tags)

        offline.verify_pro_plan(plan())
        for bad in (dict(cache_sha256="0" * 64), dict(cache_receipt_sha256=None),
                    dict(cache_snapshot_matched=True, staged_project_pre_post_sha256={"demo.ap21": "a" * 64})):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "cache|snapshot"):
                plan(**bad)

    def test_engine_cache_pin_and_checked_snapshot_receipt_preserve_rw(self):
        from engine.adapters.hmi import s7_cache
        from s7plus_aglink import expected_staging
        from s7plus_native_source import _read_receipt

        project = self.root / "Demo.ap21"
        project.write_bytes(b"synthetic marker")
        (self.root / "System").mkdir()
        for name in ("PEData.plf", "PEData.idx"):
            (self.root / "System" / name).write_bytes(name.encode())
        hashes = s7_cache._fingerprints(project)
        self.raw["project"]["path"] = str(project)
        detached = tia.normalize_manifest(dict(self.raw, provenance={}))
        pinned = s7_cache._attest(detached, hashes, self.cache, "direct_ap21", components={"AGLink40.dll": "d" * 64})
        snapshot = tia.normalize_manifest(dict(self.raw, provenance=dict(snapshot_files_sha256=hashes)))
        receipt = self.root / "receipt.json"
        size = len(wire.CACHE)
        receipt.write_text(json.dumps(dict(
            source=str(project), source_sha256=hashes[project.name], success=True,
            direct_ap21=dict(returncode=0, stdout=stu.PROBE_OK.replace("output_bytes=12", f"output_bytes={size}"),
                             stderr="", output_exists=True),
            project_files_sha256=hashes, staged_project_pre_post_sha256=expected_staging(hashes, False),
            cache=dict(file=self.cache.name, mode="direct_ap21", exists=True,
                       sha256=tool.sha(wire.CACHE), bytes=size))), encoding="utf8")
        _, evidence = _read_receipt(receipt, None, None)
        for doc, ticket, cache, expected, proof in (
                (pinned, None, self.cache, "manifest_cache_hash", dict(cache_sha256=tool.sha(wire.CACHE))),
                (snapshot, receipt, None, "manifest_snapshot_and_receipt", evidence)):
            with self.subTest(expected=expected):
                self.assertEqual(tool.check_s7plus_manifest_source(doc, ticket, None, cache), expected)
                sample = replace(self.sample, provenance=proof)
                plan = wire.plan(self.wd, native=sample, manifest=doc, explicit_tags=self.tags)
                offline.verify_pro_plan(plan)
                self.assertEqual([r["planned_access"] for r in plan["allocated_objects"]], [2, 2])
        self.cache.write_bytes(wire.CACHE + b"drift")
        for doc, ticket, cache in ((pinned, None, self.cache), (snapshot, receipt, None)):
            with self.assertRaisesRegex(ValueError, "cache"):
                tool.check_s7plus_manifest_source(doc, ticket, None, cache)

    def assert_preview_only(self, raw):
        canonical = tia.normalize_manifest(raw, tia_plc=CPU)
        self.assertIs(canonical["capture"]["preview_only"], True)
        self.assertEqual(tia.normalize_manifest(canonical), canonical)
        self.assertEqual(len(canonical["tags"]), 2)
        self.file.write_text(json.dumps(raw), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "预览"):
            self.stage(self.paths)
        with self.assertRaisesRegex(ValueError, "预览"):
            self.stage(self.file)
        with self.assertRaisesRegex(ValueError, "预览"):
            wire.plan(self.wd, native=self.sample, manifest=raw, explicit_tags=self.tags)
        with patch("s7plus_native_source.prepare_selection") as probe:
            for selection, manifest in ((self.paths, self.file), (self.file, None)):
                with self.assertRaisesRegex(ValueError, "预览"):
                    tool.sync_s7plus_offline(self.export, self.root / "blocked", aglink_cache=self.cache,
                                             tags_manifest=manifest, tags_file=selection, tia_plc=CPU)
            probe.assert_not_called()
        self.assertFalse((self.root / "blocked").exists())
        for family in ("stu", "pro"):
            for option in ("--tags-manifest", "--tags-file"):
                with self.subTest(family=family, option=option), self.assertRaisesRegex(ValueError, "预览"):
                    self.online_options(option, family)

    def test_nested_plc_and_single_tag_preview_block_plain_paths_and_symbolic_files(self):
        for level in ("plc", "tag"):
            for negative in (dict(preview_only=True), dict(complete=False)):
                with self.subTest(level=level, negative=negative):
                    raw = json.loads(json.dumps(self.raw))
                    subject = raw["plc"] if level == "plc" else raw["tags"][0]
                    subject["capture"] = negative
                    self.assert_preview_only(raw)

    def test_selected_plc_nested_preview_survives_multi_cpu_normalization(self):
        raw = dict(self.raw)
        rows = raw.pop("tags")
        plc = raw.pop("plc")
        raw["plcs"] = [dict(plc, tags=rows, capture=dict(preview_only=True)), dict(name="Peer", tags=rows)]
        self.assertIs(tia.normalize_manifest(raw, tia_plc=CPU)["capture"]["preview_only"], True)
        tia.require_writable_manifest(tia.normalize_manifest(raw, tia_plc="Peer"))

    def test_headless_missing_both_save_fields_stays_preview_even_with_cache_pin(self):
        for mode in ("headless", "attach"):
            for location in ("capture", "root"):
                with self.subTest(mode=mode, location=location):
                    raw = json.loads(json.dumps(self.raw))
                    raw["capture"].pop("access_mode")
                    (raw["capture"] if location == "capture" else raw)["access_mode"] = mode
                    good = tia.normalize_manifest(raw)
                    tia.require_writable_manifest(good)
                    self.assertEqual(tia.normalize_manifest(good), good)
                    del raw["project"]["is_modified"], raw["capture"]["save_state_known"]
                    self.assertTrue(tia.collector_preview(dict(raw, access_mode=mode)))
                    self.assert_preview_only(raw)

    def test_binding_cannot_bypass_explicit_headless_save_state_checks(self):
        project, capture = self.raw["project"], self.raw["capture"]
        path = project["path"]
        project["saved_last_modified_utc"] = "2026-01-01T00:00:00Z"
        before = dict(Path=path, LastModified=project["saved_last_modified_utc"], IsModified=False)
        capture.update(binding=dict(projectPath=path, processId=7, processStartUtc="2025-12-31T23:00:00Z",
                                    tiaMajorVersion=21), project_before=before, project_after=dict(before))
        del capture["access_mode"], capture["save_state_known"], project["is_modified"]
        legacy = tia.normalize_manifest(self.raw)
        tia.require_writable_manifest(legacy)
        self.assertEqual(tia.normalize_manifest(legacy), legacy)
        self.assertEqual(legacy["provenance"]["tia_openness"]["project_path"], path)
        for location in ("capture", "root"):
            with self.subTest(location=location):
                raw = json.loads(json.dumps(self.raw))
                (raw["capture"] if location == "capture" else raw)["access_mode"] = "headless"
                self.assert_preview_only(raw)
                raw["project"]["is_modified"] = False
                self.assert_preview_only(raw)
                raw["capture"]["save_state_known"] = True
                tia.require_writable_manifest(tia.normalize_manifest(raw))
                del raw["project"]["is_modified"]
                self.assert_preview_only(raw)

    def test_online_detached_grant_is_narrowed_and_matching_cache_keeps_native_direction(self):
        for pinned in (True, False):
            manifest = self.raw if pinned else dict(self.raw, provenance={})
            self.file.write_text(json.dumps(manifest), encoding="utf8")
            for family in ("stu", "pro"):
                for flag in ("--tags-file", "--tags-manifest"):
                    with self.subTest(pinned=pinned, family=family, flag=flag):
                        args, options, importing, source = self.online_options(flag, family)
                        plan = dict(cache_sha256=tool.sha(wire.CACHE), root_aliases={CPU: "PLC"}, channels=[
                            dict(tag=path, native_type=2, var_name="T" + str(i), existing_channel=False, rw_dir=2)
                            for i, path in enumerate(self.tags)])
                        if pinned:
                            with self.assertRaisesRegex(ValueError, "cache"):
                                online.narrow_plan(dict(plan, cache_sha256="0" * 64), args, source,
                                                   options, importing, {}, pro=family == "pro")
                        self.assertTrue(online.narrow_plan(plan, args, source, options, importing, {}, pro=family == "pro"))
                        self.assertEqual(options["tags"], importing["tags"])
                        self.assertEqual({r["tag"]: r["rw_dir"] for r in options["tags"]},
                                         dict.fromkeys(self.tags, 2 if pinned else 0))

    def test_stu_plain_paths_and_explicit_file_decode_bound_and_unbound_directions(self):
        sample = stu.selection()
        self.cache.write_bytes(sample.cache)
        export = self.baseline(*stu.fixture())
        self.paths.write_text(json.dumps([stu.INPUT]), encoding="utf8")
        row = dict(stu.tag("plc_tag_table", ["急停"], table="表一"), source="table.xml", plc_tag="急停",
                   iec_type="BOOL")
        data = dict(schema=tia.SCHEMA, driver_family=tia.DRIVER, source="synthetic", plc=dict(name=stu.DEVICE),
                    project=dict(path="demo.ap21", is_modified=False), tags=[row],
                    capture=dict(access_mode="headless", saved_revision_stable=True,
                                 save_state_known=True, complete=True, preview_only=False))
        for pinned in (True, False):
            proof = {"aglink_cache_sha256": tool.sha(sample.cache)} if pinned else {}
            self.file.write_text(json.dumps(dict(data, provenance=proof)), encoding="utf8")
            for selection in (self.file, self.paths):
                with self.subTest(pinned=pinned, selection=selection), \
                        patch("s7plus_native_source.prepare_selection", return_value=sample):
                    out = self.root / f"{selection.stem}-{pinned}"
                    plan = tool.sync_s7plus_offline(export, out, aglink_cache=self.cache, tags_file=selection,
                                                    tags_manifest=self.file, direction_policy="native")
                    offline.verify_stu_plan(plan)
                    archive = stu.codec.checked_archive((out / "WndDevice_1_lbObjects.bin").read_bytes()).select()
                    channel, = archive.device.channels
                    self.assertEqual((channel.plc_tag.value, channel.rw_dir), (stu.INPUT, 2 if pinned else 0))
        row["capture"] = dict(preview_only=True)
        self.file.write_text(json.dumps(dict(data, provenance={"aglink_cache_sha256": tool.sha(sample.cache)})),
                             encoding="utf8")
        with patch("s7plus_native_source.prepare_selection") as probe, self.assertRaisesRegex(ValueError, "预览"):
            tool.sync_s7plus_offline(export, self.root / "rejected", aglink_cache=self.cache, tags_file=self.paths,
                                     tags_manifest=self.file)
        probe.assert_not_called()
        self.assertFalse((self.root / "rejected").exists())
