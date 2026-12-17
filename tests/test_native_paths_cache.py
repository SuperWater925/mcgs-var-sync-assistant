"""Detached S7Plus cache identity, source freshness and corruption tests."""
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from engine.adapters.hmi import s7_cache as cache
from engine.adapters.plc.tia_portal import SCHEMA
from engine.ir.models import BindingConfig


class NativePathTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.image = self.work / "symbols.aglink"
        self.image.write_bytes(cache._AGLINK + b"fixture")
        self.manifest = dict(manifest_sha256="a" * 64, provenance=dict(aglink_cache_sha256=cache._sha(self.image)),
                             tags=[dict(plc_tag="温区.X"), dict(plc_tag="温区.Y")])
        self.paths = {"温区.X": "CPU.Blocks.温区.X", "温区.Y": "CPU.Blocks.温区.Y"}
        self.probe = self.enterContext(patch.object(cache, "_online_paths", return_value=self.paths))

    def read(self, platform="mcgs_stu", **options):
        return cache._cached_paths(platform, self.manifest, self.image, **options)

    def test_disk_hit_and_three_part_key(self):
        with self.assertRaisesRegex(ValueError, "缺失"):
            self.read(reuse_only=True)
        self.probe.assert_not_called()
        paths, first = self.read()
        self.assertEqual(first.name, "native_paths.json")
        self.assertEqual(paths, self.paths)
        paths.clear()
        self.assertEqual(self.read(reuse_only=True), (self.paths, first))
        self.probe.assert_called_once()
        _, pro = self.read("mcgs_pro")
        self.manifest["manifest_sha256"] = "b" * 64
        _, second = self.read()
        self.image.write_bytes(cache._AGLINK + b"changed")
        with self.assertRaisesRegex(ValueError, "指纹"):
            self.read()
        self.manifest["provenance"]["aglink_cache_sha256"] = cache._sha(self.image)
        _, third = self.read()
        self.assertEqual(len({first, pro, second, third}), 4)
        self.assertEqual(self.probe.call_count, 4)

    def test_tamper_missing_and_valid_but_foreign_mapping_are_rejected(self):
        _, stu = self.read()
        _, pro = self.read("mcgs_pro")
        unsigned = json.loads(stu.read_bytes())
        unsigned["paths"]["温区.X"] = "CPU.Blocks.温区.Forged"
        for damaged in (json.dumps(unsigned).encode(), pro.read_bytes(), b"truncated", b"[]", None):
            if damaged is None:
                stu.unlink()
            else:
                stu.write_bytes(damaged)
            with self.assertRaisesRegex(ValueError, "缓存"):
                self.read(reuse_only=True)
        self.assertEqual(self.probe.call_count, 2)

    def test_bad_probe_or_concurrent_change_cannot_publish_a_receipt(self):
        for bad in ({}, {"其他": "CPU.Tags.其他"}, {"温区.X": "X", "温区.Y": "X"}, {"温区.X": None}):
            self.probe.return_value = bad
            with self.assertRaisesRegex(ValueError, "原生路径"):
                self.read()
        self.probe.side_effect = lambda *args: self.image.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "指纹"):
            self.read()
        self.assertEqual(list(self.work.rglob("native_paths.json")), [])


class ScanCacheTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = self.work / "PLC/工程.ap21"
        (self.project.parent / "System").mkdir(parents=True)
        for filename in (self.project.name, *cache._COMPONENTS):
            (self.project.parent / filename).write_bytes(b"before")
        self.raw = self.work / "raw"
        fixtures = Path(__file__).parent / "fixtures"
        for name in cache._skill()[0].COLLECTIONS:
            shutil.copytree(fixtures / name, self.raw / name)
        for extra in fixtures.glob("*.json"):
            shutil.copyfile(extra, self.raw / extra.name)
        self.xml = self.raw / "db/DB_工艺.xml"
        self.index = dict(name="DB_工艺", sha256=cache._sha(self.xml))
        self.capture = dict(ok=True, schema=SCHEMA, command="export", cpu_name="CPU", raw_root=str(self.raw),
                            project=dict(path=str(self.project), tia_major_version=21,
                                         saved_last_modified_utc="2026-12-12T01:02:03Z", is_modified=False),
                            access_mode="attach", capture=dict(saved_revision_stable=True, complete=True,
                                save_state_known=True, preview_only=False), cache_index={"db/DB_工艺.xml": self.index})

    def test_project_stamp_and_revision_reuse_only_when_unchanged(self):
        with patch.object(cache, "_fingerprints", wraps=cache._fingerprints) as calculate:
            before = cache._scan_fingerprints(self.project, "revision")
            self.assertEqual(cache._scan_fingerprints(self.project, "revision"), before)
            calculate.assert_called_once()
            plf = self.project.parent / cache._COMPONENTS[0]
            stamp = plf.stat()
            time.sleep(0.02)
            plf.write_bytes(b"after!")
            os.utime(plf, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            after = cache._scan_fingerprints(self.project, "revision")
            self.assertNotEqual(before, after)
            self.assertEqual(after[cache._COMPONENTS[0]], cache._sha(plf))
            self.assertEqual(cache._scan_fingerprints(self.project, "new"), after)
            self.assertEqual(calculate.call_count, 3)
            self.project.unlink()
            with self.assertRaises(FileNotFoundError):
                cache._scan_fingerprints(self.project, "new")

    def test_unchanged_scan_skips_xml_parse_but_never_bypasses_saved_revision(self):
        model, rules = cache._skill()
        with patch.object(cache, "_skill", return_value=(model, rules)), \
                patch.object(model, "build_manifest", wraps=model.build_manifest) as build:
            saved = cache.scan_manifest(self.raw, self.capture)
            saved["tags"].clear()
            self.capture.update(elapsed_ms=137, reused_count=1)
            self.assertTrue(cache.scan_manifest(self.raw, self.capture)["tags"])
            build.assert_called_once()
            self.capture["project"]["is_modified"] = True
            with self.assertRaisesRegex(ValueError, "未保存"):
                cache.scan_manifest(self.raw, self.capture)
            self.capture["project"]["is_modified"] = False
            self.xml.write_bytes(self.xml.read_bytes() + b"\n")
            with self.assertRaisesRegex(ValueError, "XML"):
                cache.scan_manifest(self.raw, self.capture)
            self.index["sha256"] = cache._sha(self.xml)
            cache.scan_manifest(self.raw, self.capture)
            for sidecar in ("tag_attributes.json", "technology/typed_inventory.json"):
                path = self.raw / sidecar
                path.write_bytes(path.read_bytes() + b"\n" if path.exists() else b"{}")
                cache.scan_manifest(self.raw, self.capture)
            self.assertEqual(build.call_count, 4)

    def test_offline_and_online_share_one_map_apply_still_rehashes_all_files(self):
        for path in self.raw.rglob("*.xml"):
            self.capture["cache_index"].setdefault(path.relative_to(self.raw).as_posix(),
                                                   dict(name=path.stem, sha256=cache._sha(path)))
        (self.raw / "collector_receipt.json").write_bytes(cache._encoded(self.capture))
        binding = BindingConfig(plc_project_path=str(self.project), hmi_mode="offline_mcs", plc_cpu="CPU")

        def generate(project, fingerprints, platform, output, **kwargs):
            output.write_bytes(cache._AGLINK + b"fixture")
            return "test"

        def decode(platform, manifest, image):
            symbol = manifest["tags"][0]["plc_tag"]
            return {symbol: "CPU.Blocks." + symbol}

        state = self.work / "private"
        for component in ("S7Plus.ui", "AGLink40.dll"):
            (self.work / component).write_bytes(component.encode())
        self.enterContext(patch.object(cache, "_vendor", return_value=self.work))
        with patch.object(cache, "_generate", side_effect=generate) as generate_mock, \
                patch.object(cache, "_online_paths", side_effect=decode) as probe:
            offline = cache.prepare_s7(binding, self.raw, state)
            online = cache.prepare_s7(replace(binding, hmi_mode="online_stu"), self.raw, state)
            self.assertEqual(offline.hmi_options, online.hmi_options)
            self.assertTrue(Path(offline.hmi_options["native_paths_file"]).is_file())
            with patch.object(cache, "_fingerprints", wraps=cache._fingerprints) as rehash:
                self.assertEqual(cache.prepare_s7(binding, self.raw, state, reuse_only=True), offline)
                rehash.assert_called_once_with(self.project)
            self.project.write_bytes(b"newest")
            with self.assertRaisesRegex(ValueError, "重新扫描"):
                cache.prepare_s7(binding, self.raw, state, reuse_only=True)
            probe.assert_called_once()
            generate_mock.assert_called_once()
