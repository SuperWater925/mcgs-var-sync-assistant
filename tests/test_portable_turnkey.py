"""Portable CLI dispatch only. No editor discovery, vendor setup or network calls."""
import contextlib
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import warnings
import zipfile
from types import SimpleNamespace
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering/scripts"


def load(name):
    spec = importlib.util.spec_from_file_location("test_" + name, SCRIPTS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PortableTurnkey(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.skill = self.tmp / "解压 目录/bridges/mcgs-engineering"
        self.root = self.skill / "bundle"
        self.cli = load("turnkey")
        self.helper = load("turnkey_bundle")
        self.cli.SKILL = self.skill
        self.cli._bundle_helper = self.helper
        self.enterContext(patch.dict(os.environ, HOME=str(self.tmp), USERPROFILE=str(self.tmp),
                                     LOCALAPPDATA=str(self.tmp / "local"), MCGS_PWSH=str(self.tmp / "powershell.exe")))
        os.environ.pop("MCGS_BUNDLE_ROOT", None)
        self.enterContext(patch.object(self.helper, "_obtain", side_effect=AssertionError("download")))
        self.enterContext(patch.object(self.cli, "processes", side_effect=AssertionError("real editor discovery")))
        self.enterContext(patch.dict(sys.modules))
        self.info = {"schema": self.helper.SCHEMA, "portable": True, "products": [],
                     "release": "portable-dev", "bridge_artifacts": "engine/bridge",
                     "business_engine": "engine/business/McgsEngineering.Portable.dll",
                     "business_engines": {"stu": "engine/business/stu/McgsStuBusinessEngine.dll"}}

    def write(self, path, obj):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj), encoding="utf-8")
        return self.helper._sha(path)

    def fixture(self):
        # Synthetic release pins exist only on this private module instance.
        # The production manifest verifier and CLI still perform real file I/O.
        h = self.helper
        self.write(self.root / "bundle.json", self.info)
        (self.skill / "scripts").mkdir()
        shutil.copyfile(SCRIPTS / "turnkey_delivery.py", self.skill / "scripts/turnkey_delivery.py")
        bridge = self.root / self.info["bridge_artifacts"]
        h._BRIDGE_FILES = {name: self.write(bridge / name, name) for name in ("client.exe", "bridge.dll", "hook.dll")}
        contract = "mcgs-portable-bridge/v6"
        identity = dict(zip(("client_file", "bridge_file", "hook_file"), h._BRIDGE_FILES), release=contract)
        self.write(bridge / "portable-bridge-manifest.json", {
            "contract": contract, "identity": identity,
            "artifacts": [{"file": name, "sha256": sha} for name, sha in h._BRIDGE_FILES.items()]})
        self.pro_assets = self.skill / "assets/pro-native-bridge"
        manifest = {"source_count": 1,
                    "sources": [{"name": "Point.cs", "sha256": hashlib.sha256(b"class Point {}").hexdigest()}],
                    "owned_artifacts": [{"task_relative_file": "sample.json",
                                        "sha256": hashlib.sha256(b"{}").hexdigest()}]}
        pins = {k: self.write(self.pro_assets / rel, manifest if k == "source_manifest_sha256" else k)
                for k, rel in h._PRO_INPUTS.items()}
        pro = self.root / self.info["business_engine"]
        h._PRO_SHA = self.write(pro, "Pro")
        self.write(pro.with_name("portable-engine-manifest.json"), {
            **pins, "schema": "mcgs-portable-engine-release/v1", "file": pro.name, "sha256": h._PRO_SHA})
        stu = self.root / self.info["business_engines"]["stu"]
        h._STU_SHA = self.write(stu, "Stu")
        sources = [{"file": path, "sha256": self.write(self.skill / path, path)}
                   for path in ("assets/stu-native/src/build-engine.py", "assets/stu-native/profile/reference.json")]
        self.write(stu.with_name("stu-engine-manifest.json"), {
            "family": "stu", "file": stu.name, "sha256": h._STU_SHA, "sources": sources})
        h._STU_SOURCE = h.stu_engine_source_sha256(self.skill)
        self.write(self.skill / "turnkey-location.json", {
            "schema": 1, "bundle_root": "bundle", "release": self.info["release"], "source_contract": pins,
            "packaged_engine_sha256": h._PRO_SHA, "stu_engine_sha256": h._STU_SHA,
            "stu_engine_source_sha256": h._STU_SOURCE})

    def cli_result(self, *args):
        out = io.StringIO()
        with patch.object(sys, "argv", ["turnkey.py", *args]), contextlib.redirect_stdout(out):
            self.assertEqual(self.cli.main(), 0)
        return json.loads(out.getvalue())

    def test_component_checks_reject_case_variants_before_release_or_materialization(self):
        self.fixture()
        bridge = self.root / self.info["bridge_artifacts"]
        transport = bridge / "portable-bridge-manifest.json"
        original = json.loads(transport.read_bytes())
        original["schema"] = 1
        for row in original["artifacts"]:
            row["bytes"] = (bridge / row["file"]).stat().st_size
        self.write(transport, original)
        self.helper.verify_complete(self.root)
        for field in ("bytes", "file", "sha256"):
            for duplicate in (False, True):
                with self.subTest(key=field, duplicate=duplicate):
                    bad = json.loads(json.dumps(original))
                    row = bad["artifacts"][0]
                    row[field.title()] = row[field] if duplicate else row.pop(field)
                    self.write(transport, bad)
                    for strict in (False, True):
                        with self.assertRaisesRegex(ValueError, "noncanonical"):
                            self.helper.verify_complete(self.root, strict_release=strict)
        self.write(transport, original)
        for path, member, field in (
                (transport, "artifacts", "sha256"),
                ((self.root / self.info["business_engine"]).with_name("portable-engine-manifest.json"), "", "sha256"),
                ((self.root / self.info["business_engines"]["stu"]).with_name("stu-engine-manifest.json"),
                 "sources", "sha256"),
                (self.skill / "turnkey-location.json", "", "stu_engine_sha256")):
            data = json.loads(path.read_bytes())
            good = path.read_bytes()
            record = data[member][0] if member else data
            self.assertNotEqual(record[field].upper(), record[field])
            record[field] = record[field].upper()
            self.write(path, data)
            with self.subTest(name=path.name), self.assertRaisesRegex(ValueError, "lowercase SHA"):
                self.helper.verify_complete(self.root, strict_release=True)
            path.write_bytes(good)
        self.helper.verify_complete(self.root)

    def test_release_requires_index_and_nonempty_managed_sources_legacy_read_is_explicit(self):
        self.fixture()
        h = self.helper
        stu = self.root / self.info["business_engines"]["stu"]
        meta = json.loads(stu.with_name("stu-engine-manifest.json").read_bytes())
        h.verify_complete(self.root, strict_release=False)
        with self.assertRaisesRegex(ValueError, "package index"):
            h.verify_complete(self.root, strict_release=True)
        index = self.skill / "references/package-files.sha256.json"

        def publish():
            rows = [dict(r, bytes=(self.skill / r["file"]).stat().st_size) for r in meta["sources"]]
            descriptor = "".join(r["file"] + chr(0) + r["sha256"] + chr(10) for r in rows)
            self.write(index, dict(schema=1, file_count=len(rows), files=rows, self_excluded=True,
                                   descriptor_sha256=hashlib.sha256(descriptor.encode()).hexdigest()))

        publish()
        with self.assertRaisesRegex(ValueError, "C#"):
            h.verify_stu_sources(self.skill, meta, require_index=True)
        name = "assets/stu-native/src/Business.cs"
        local = self.skill / name
        local.write_text("  ", "utf-8")
        meta["sources"].append(dict(file=name, sha256=h._sha(local)))
        publish()
        with self.assertRaisesRegex(ValueError, "Empty"):
            h.verify_stu_sources(self.skill, meta, require_index=True)
        local.write_text("class Business {}", "utf-8")
        meta["sources"][-1]["sha256"] = h._sha(local)
        publish()
        self.assertEqual(h.verify_stu_sources(self.skill, meta, require_index=True),
                         h.stu_engine_source_sha256(self.skill))
        native = self.skill / "scripts/native/s7plus_aglink.py"
        native.parent.mkdir(parents=True)
        native.write_bytes(b"")
        self.write(stu.with_name("stu-engine-manifest.json"), meta)
        with self.assertRaisesRegex(ValueError, "s7plus_aglink"):
            h._release_sources(self.root, self.info)

    def test_verify_and_prepare_both_families_without_runtime_media_or_global_cache(self):
        self.fixture()
        with patch.object(self.cli, "online_target", return_value=(None, None, None, {"status": "mock"})) as target, \
             patch.object(subprocess, "run", side_effect=AssertionError("unexpected subprocess")):
            report = self.cli_result("verify", "--full")
            self.assertEqual(report["files_verified"], sum(p.is_file() and p.name != "bundle.json" for p in self.root.rglob("*")))
            self.assertFalse(report["vendor_media_verified"])
            for family in ("stu", "pro"):
                result = self.cli_result("fetch-bundle", "--family", family, "--no-download")
                self.assertEqual(Path(result["runtime"]["python"]), Path(sys.executable).resolve())
                self.assertEqual(result["runtime"]["powershell"], os.environ["MCGS_PWSH"])
                self.assertEqual(self.cli_result("prepare-online", "--family", family, "--pid", "123",
                                                 "--no-download"), {"family": family, "status": "mock"})
                target.assert_called_with(None, None, 123, family)
        self.assertFalse((self.tmp / "local").exists())

    def test_portable_mismatch_cannot_update_or_borrow_another_installation(self):
        self.fixture()
        delivery = load("turnkey_delivery")
        with patch.object(delivery, "matches", return_value=False), \
             patch.object(self.helper, "default_cache", side_effect=AssertionError("cache")):
            with self.assertRaises(self.helper.BundleUnavailable) as error:
                delivery.ensure_matching(self.skill, self.root, self.info, self.helper, family="stu")
        self.assertEqual(error.exception.report["status"], "portable_release_mismatch")

    def test_portable_setup_only_selects_existing_editor_even_in_interactive_mode(self):
        self.write(self.root / "bundle.json", self.info)
        installer = load("turnkey_installation")
        with patch.object(installer, "discover_installations") as discover, \
             patch.object(installer, "run_ui_helper", side_effect=AssertionError("UI")), \
             patch.object(installer, "make_plan", side_effect=AssertionError("installer")):
            for n, status in enumerate(("editor_not_found", "current_installation_selected",
                                        "installation_selection_required")):
                discover.return_value = {"installations": [{"family": "Stu"}] * n}
                result = installer.setup_bundle(self.root, "stu", interactive=True)
                self.assertEqual(result["status"], status)
                self.assertEqual(result["editor_ready"], n == 1)
                self.assertFalse(result["software_changed"])
        self.assertFalse((self.tmp / "local").exists())

    def test_isolated_python_imports_only_asset_siblings_with_unicode_arguments(self):
        assets = self.skill / "assets/目录"
        assets.mkdir(parents=True)
        (assets / "sibling.py").write_text("VALUE = 42", encoding="utf-8")
        script = assets / "fixture.py"
        script.write_text("import sibling,sys,json;print(json.dumps([sibling.VALUE,sys.argv[1]]))", encoding="utf-8")
        bootstrap = ("import importlib.util as u,sys;from pathlib import Path;"
                     "s=u.spec_from_file_location('cli',sys.argv[1]);m=u.module_from_spec(s);"
                     "s.loader.exec_module(m);m.SKILL=Path(sys.argv[2]);"
                     "print(m.run_json([sys.executable,sys.argv[3],sys.argv[4]],m.os.environ))")
        p = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", bootstrap,
                            SCRIPTS / "turnkey.py", self.skill, script, "中文 参数"],
                           env=dict(os.environ, MCGS_PYTHON=sys.executable), cwd=self.tmp,
                           capture_output=True, encoding="utf-8", check=True, timeout=15)
        self.assertEqual(p.stdout.strip(), "[42, '中文 参数']")

    def test_windows_powershell_version_only_falls_back_for_portable_packages(self):
        doctor = load("pro_native_doctor")
        shell = self.tmp / "powershell.exe"
        shell.touch()
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "5.1.26100.1")):
            self.assertEqual(doctor.command_check(shell, [], version=True, portable=True)["status"], "passed")
            self.assertEqual(doctor.command_check(shell, [], version=True)["status"], "failed")

    @unittest.skipUnless(os.name == "nt", "ACE provider discovery requires Windows")
    def test_portable_ace_probe_uses_the_same_local_policy_as_data_worker(self):
        probe = load("ace_probe")
        response = subprocess.CompletedProcess([], 0, '{"ready": true}')
        for portable in (True, False):
            with self.subTest(portable=portable), patch.object(subprocess, "run", return_value=response) as child:
                self.assertTrue(probe.offline_status(portable=portable)["offline_ready"])
                argv = child.call_args.args[0]
                self.assertEqual(argv[:-1], [os.environ["MCGS_PWSH"], "-NonInteractive", "-NoProfile",
                                            "-ExecutionPolicy", "Bypass", "-EncodedCommand"])

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell command probes")
    def test_command_probes_keep_process_policy_before_command(self):
        installation = load("turnkey_installation")
        doctor = load("pro_native_doctor")
        shell = Path(os.environ["MCGS_PWSH"])
        shell.touch()
        options = SimpleNamespace(powershell_executable=str(shell), install_root=None, editor_executable=None)
        results = [subprocess.CompletedProcess([], 0, "[]"), subprocess.CompletedProcess([], 0, "7.4.1")]
        with (patch.object(doctor, "_distribution", return_value=None),
              patch.object(doctor, "locator_dependency_check", return_value={"status": "passed"}),
              patch.object(subprocess, "run", side_effect=results) as child):
            self.assertEqual(installation._powershell_processes(), [])
            report, _ = doctor.preflight(options)
        self.assertEqual(report["checks"]["powershell"]["status"], "passed")
        self.assertEqual(child.call_count, 2)
        for call in child.call_args_list:
            self.assertEqual(call.args[0][1:-1], ["-NonInteractive", "-NoProfile",
                                                  "-ExecutionPolicy", "Bypass", "-Command"])

    def test_doctor_verifies_portable_payload_without_vendor_file_index(self):
        self.fixture()
        doctor = load("pro_native_doctor")
        doctor.__file__ = str(self.skill / "scripts/pro_native_doctor.py")
        with patch.object(doctor, "importlib") as imports:
            imports.util.module_from_spec.return_value = self.helper
            files, inputs, shell = doctor._distribution(None)
            self.assertEqual(inputs["status"], "failed")
            self.assertFalse(inputs["reference_catalog_valid"])
            self.assertEqual(inputs["first_invalid_profile"], "sample.json")
            self.write(self.pro_assets / "delivery/source/artifacts/sample.json", {})
            catalog = self.pro_assets / "abi-adapter/catalogs/reference.json.gz"
            catalog.write_bytes(gzip.compress(b'{"schema":"mcgs-native-reference-catalog/v1"}'))
            self.assertEqual(doctor._distribution(None)[1]["status"], "passed")
            self.assertEqual(str(shell), os.environ["MCGS_PWSH"])
            self.assertEqual(set(files), {self.info["business_engine"],
                             *("engine/bridge/" + name for name in self.helper._BRIDGE_FILES)})
            (self.root / self.info["business_engine"]).write_bytes(b"tampered")
            with self.assertRaises(self.helper.BundleUnavailable):
                doctor._distribution(None)

    def test_complete_zip_and_doctor_validate_the_same_in_memory_files(self):
        self.fixture()
        stage = self.pro_assets / "delivery/source"
        archive = stage / "pro-source-pack.zip"
        catalog = self.pro_assets / "abi-adapter/catalogs/reference.json.gz"
        catalog.write_bytes(gzip.compress(b'{"schema":"mcgs-native-reference-catalog/v1"}'))
        doctor = load("pro_native_doctor")
        for broken in (None, "sources/Point.cs", "artifacts/sample.json"):
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as packed:
                for name, raw in [("artifacts/sample.json", b"{}"), ("sources/Point.cs", b"class Point {}")]:
                    packed.writestr(name, raw + (b"!" if name == broken else b""))
            with self.subTest(tampered=broken):
                if broken:
                    with self.assertRaises(self.helper.BundleUnavailable):
                        self.helper.resolve(self.skill, allow_download=True)
                    with self.assertRaises(ValueError):
                        doctor._portable_pro_inputs(self.helper, self.skill)
                else:
                    self.assertEqual(self.cli_result("verify", "--full")["files_verified"], sum(p.is_file() and p.name != "bundle.json" for p in self.root.rglob("*")))
                    self.assertEqual(doctor._portable_pro_inputs(self.helper, self.skill)["profiles_verified"], 1)
            self.assertFalse((stage / "artifacts").exists())
            self.assertFalse((stage / "sources").exists())


class ProSourcePack(unittest.TestCase):
    def setUp(self):
        self.stage = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="便携 源码 "))).resolve()
        spec = importlib.util.spec_from_file_location(
            "tested_pro_support", SCRIPTS.parent / "assets/pro-native-bridge/portable-engine/portable_support.py")
        self.support = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.support)
        self.archive = self.stage / "pro-source-pack.zip"
        self.code = "sources/Point.cs"
        self.profile = "artifacts/" + "config/" * 40 + "profile.json"
        self.data = {self.code: b"\xef\xbb\xbfclass Point {}\r\n", self.profile: b'{"v": 1}'}
        self.manifest = {
            "source_count": 1,
            "sources": [{"name": "Point.cs", "sha256": self.support.digest(self.data[self.code])}],
            "owned_artifacts": [{"task_relative_file": self.profile.split("/", 1)[1],
                                 "sha256": self.support.digest(self.data[self.profile])}],
        }

    def pack(self, members):
        with warnings.catch_warnings(), zipfile.ZipFile(self.archive, "w", zipfile.ZIP_DEFLATED) as archive:
            warnings.filterwarnings("ignore", "Duplicate name:", UserWarning)
            for name, raw in members:
                archive.writestr(name, raw)

    def read(self):
        return self.support.verified_source_files(self.stage, self.manifest)

    def make_public_pack(self):
        raw = b'{"local_official_help":{"path":"publisher-only"},"v":1}'
        self.data[self.profile] = b'{"local_official_help":{"path":""},"v":1}'
        self.origin = self.support.digest(raw)
        self.public = self.support.digest(self.data[self.profile])
        self.manifest["owned_artifacts"][0]["sha256"] = self.origin
        self.contract = self.stage / "source-and-dependency-manifest.json"
        self.raw = self.support.encoded(self.manifest)
        self.contract.write_bytes(self.raw)
        self.index = self.stage / "pro-source-public.json"
        self.mapping = dict(schema="mcgs-public-proof/v1", source_manifest_sha256=self.support.digest(self.raw),
                            files=[dict(path=self.profile, origin_sha256=self.origin, sha256=self.public)])
        self.index.write_bytes(self.support.encoded(self.mapping))
        self.pack(self.data.items())

    def test_public_pack_direct_turnkey_and_repeated_reads_keep_original_pins(self):
        self.make_public_pack()
        (self.stage / "turnkey_bundle.py").write_text("raise AssertionError('untrusted stage')", encoding="utf8")
        before = {p: p.read_bytes() for p in self.stage.iterdir()}
        with patch.dict(sys.modules, {"turnkey_bundle": None}):
            self.assertEqual(self.read(), self.data)
            self.assertEqual(self.read(), self.data)
            self.assertEqual(load("turnkey_bundle")._verified_pro_pack(self.stage), set(self.data))
        row = self.manifest["owned_artifacts"][0]
        self.assertEqual(row["sha256"], self.public)
        self.assertEqual(row["origin_sha256_aliases"], [self.origin])
        aliases = self.support.reference_aliases(self.stage, self.manifest, {self.origin: row["task_relative_file"]})
        self.assertEqual(aliases[self.origin], aliases[self.public])
        self.assertEqual({p: p.read_bytes() for p in self.stage.iterdir()}, before)

    def test_verified_engine_inputs_verify_original_before_applying_public_proofs(self):
        self.make_public_pack()
        # Only the managed metadata reader is simulated. Materialization's
        # digest, manifest, archive and alias checks run on synthetic bytes.
        module_path = Path(self.support.__file__).with_name("materialize.py")
        spec = importlib.util.spec_from_file_location("test_pro_materialize", module_path)
        materialize = importlib.util.module_from_spec(spec)
        catalog = self.stage / "abi-adapter/catalogs/source-addresses.json"
        catalog.parent.mkdir(parents=True)
        catalog.write_bytes(b"{}")
        values = {"SourceManifestSha256": self.support.digest(self.raw),
                  "SourceCatalogSha256": self.support.digest(catalog.read_bytes()), "EvidenceLayout": "flat-v1"}
        managed = SimpleNamespace(
            verify_scope_binding=lambda *_: {"runtime_scope_binding": self.support.CONTRACT},
            ManagedImage=lambda _: SimpleNamespace(string_constant=lambda _, key, **kw: values[key]))
        engine = b"synthetic"
        with patch.dict(sys.modules, {"portable_support": self.support, "managed_pe": managed}):
            spec.loader.exec_module(materialize)
            materialize.ROOT = self.stage
            args = (self.stage, engine, self.support.digest(engine))
            raw, manifest, files, compact = materialize.verified_engine_inputs(*args)
            self.assertEqual(raw, self.raw)
            self.assertTrue(compact)
            self.assertEqual(files, self.data)
            self.assertEqual(self.read(), files)
            self.assertEqual(manifest, self.manifest)
            for field in ("SourceManifestSha256", "SourceCatalogSha256"):
                with self.subTest(field=field), patch.dict(values, {field: "0"*64}), self.assertRaises(ValueError):
                    materialize.verified_engine_inputs(*args)
            with self.assertRaises(ValueError):
                materialize.verified_engine_inputs(self.stage, b"changed", args[-1])

    def test_public_pack_rejects_invalid_indexes_without_mutating_the_caller(self):
        self.make_public_pack()
        item = self.mapping["files"][0]
        for invalid in ({"schema": "unknown"}, {"source_manifest_sha256": "0"*64},
                        {"files": [item, item]}, {"files": [dict(item, path=self.code)]},
                        {"files": [dict(item, origin_sha256="a"*64)]}, {"files": [dict(item, sha256="b"*64)]},
                        {"files": None}, {"files": [{}]}):
            with self.subTest(invalid=invalid):
                self.index.write_bytes(self.support.encoded({**self.mapping, **invalid}))
                with self.assertRaises(ValueError):
                    self.read()
                self.assertEqual(self.manifest, json.loads(self.raw))
        self.index.unlink()
        with self.assertRaises(ValueError):
            self.read()

    def test_public_input_fingerprint_tracks_index_and_archive(self):
        self.make_public_pack()
        root = self.stage / "runtime"
        for name in ("abi-adapter/catalogs/reference.json.gz", "abi-adapter/catalogs/source-addresses.json",
                     "abi-adapter/catalogs/profile-field-modules.json", "portable-engine/materialize.py",
                     "delivery/bind_common_delivery.v5.py", "delivery/delivery_file_support.py",
                     "delivery/device-entry-v2/native_delivery_config.py"):
            file = root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"inert")
        with patch.object(self.support, "ROOT", root), patch.dict(sys.modules, {
                "capstone": SimpleNamespace(__version__="synthetic")}):
            original = self.support.preparation_input_sha256(self.stage)
            for file in (self.index, self.archive):
                with self.subTest(file=file.name):
                    data = file.read_bytes()
                    file.write_bytes(data + b" ")
                    self.assertNotEqual(self.support.preparation_input_sha256(self.stage), original)
                    file.write_bytes(data)
                    self.assertEqual(self.support.preparation_input_sha256(self.stage), original)

    def test_public_pack_checks_scrubbed_content_and_manifest_identity(self):
        self.make_public_pack()
        self.manifest["sources"][0]["sha256"] = "0"*64
        with self.assertRaises(ValueError):
            self.read()
        self.manifest = json.loads(self.raw)
        for data in (b"not-json", b"{}", b'{"local_official_help":{"path":"still-private"}}'):
            self.mapping["files"][0]["sha256"] = self.support.digest(data)
            self.index.write_bytes(self.support.encoded(self.mapping))
            self.pack([(self.code, self.data[self.code]), (self.profile, data)])
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.read()
            self.assertEqual(self.manifest, json.loads(self.raw))

    def test_zip_only_reads_long_names_without_creating_directories(self):
        self.pack(self.data.items())
        self.assertEqual(self.read(), self.data)
        self.assertTrue(self.support.reference_aliases(self.stage, self.manifest, {}))
        self.assertEqual(list(self.stage.iterdir()), [self.archive])

    def test_partial_zip_and_loose_file_keep_strict_byte_identity(self):
        loose = self.stage / self.code
        loose.parent.mkdir()
        loose.write_bytes(self.data[self.code])
        self.pack([(self.profile, self.data[self.profile])])
        self.assertEqual(self.read(), self.data)
        self.pack(self.data.items())
        loose.write_bytes(self.data[self.code].replace(b"\r\n", b"\n"))
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.read()

    def test_loose_publisher_without_profiles_never_claims_complete_package(self):
        loose = self.stage / self.code
        loose.parent.mkdir()
        loose.write_bytes(self.data[self.code])
        self.assertEqual(self.support.verified_source_files(self.stage, self.manifest, sources_only=True),
                         {self.code: self.data[self.code]})
        with self.assertRaisesRegex(ValueError, "Missing"):
            self.read()

    def test_missing_corrupt_duplicate_or_oversized_members_are_rejected(self):
        entries = list(self.data.items())
        for bad in (entries[:1], entries[1:], entries + entries[:1],
                    [(self.profile, b"bad"), entries[0]], [(self.code, b"bad"), entries[1]]):
            with self.subTest(members=len(bad)):
                self.pack(bad)
                with self.assertRaises(ValueError):
                    self.read()
        self.pack(entries)
        with patch.object(self.support, "_MAX_FILE", 4), self.assertRaises(ValueError):
            self.read()
        self.archive.write_bytes(self.archive.read_bytes()[:-22])
        with self.assertRaises(ValueError):
            self.read()

    def test_unsafe_extra_members_never_get_ignored(self):
        for extra in ("../escape", "/absolute", "C:/absolute", "//host/share", "sources/..\\escape",
                      "sources/../Point.cs", "sources/./Point.cs", "sources//Point.cs",
                      "sources/Point.cs:stream", "sources/POINT.CS", "sources\\Point.cs",
                      "sources/CON", "sources/other.cs", "artifacts/"):
            with self.subTest(name=extra):
                self.pack([*self.data.items(), (extra, b"bad")])
                with self.assertRaises(ValueError):
                    self.read()
        self.assertEqual(list(self.stage.iterdir()), [self.archive])

    def test_link_reparse_and_non_regular_members_are_never_used(self):
        for flags in ((stat.S_IFLNK | 0o777) << 16, stat.S_IFIFO << 16,
                      stat.FILE_ATTRIBUTE_REPARSE_POINT, stat.FILE_ATTRIBUTE_DIRECTORY):
            with self.subTest(flags=flags):
                link = zipfile.ZipInfo(self.code)
                link.create_system = 3
                link.external_attr = flags
                self.pack([(link, self.data[self.code]), (self.profile, self.data[self.profile])])
                with self.assertRaises(ValueError):
                    self.read()
