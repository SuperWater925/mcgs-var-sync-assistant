"""Inert staging inputs only. No vendor applications or installed bridge."""
from hashlib import sha256
import importlib.util
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

import portable_payload as payload


REPOSITORY = Path(__file__).resolve().parents[1]
BRIDGE = REPOSITORY / "bridges/mcgs-engineering"
BRIDGE_MANIFEST = "bundle/engine/bridge/portable-bridge-manifest.json"
PRO_MANIFEST = "bundle/engine/business/portable-engine-manifest.json"
STU_MANIFEST = "bundle/engine/business/stu/stu-engine-manifest.json"
PACKAGE_INDEX = "references/package-files.sha256.json"
MATERIALIZER = "assets/pro-native-bridge/portable-bridge/materialize.py"
RELEASE_MODULES = (
    "scripts/native/s7plus_aglink.py", "scripts/native/s7plus_native_source.py",
    "scripts/native/mcs_device_s7plus.py", "scripts/native_tool.py",
    "scripts/sync_plc_to_hmi_offline.py", "scripts/sync_plc_to_hmi_online.py",
    "scripts/sync_plc_to_hmi_pro_s7plus.py", "scripts/turnkey_bundle.py",
)


def copy_stu_inputs(root):
    # Follow the compiler's own selection, independent of either JSON file.
    native = BRIDGE / "assets/stu-native"
    paths = [native / "src/build-engine.py", *native.glob("src/*.cs"),
             *native.glob("profile/*.py"), native / "profile/reference.json"]
    (root / PACKAGE_INDEX).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(BRIDGE / PACKAGE_INDEX, root / PACKAGE_INDEX)
    rows = []
    for path in sorted(paths):
        name = path.relative_to(BRIDGE).as_posix()
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, root / name)
        rows.append(dict(file=name, sha256=payload.digest(path)))
    return rows


class StuPublisherTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.rows = copy_stu_inputs(self.root)
        self.verifier = payload._delivery_verifier(REPOSITORY, self.root)
        spec = importlib.util.spec_from_file_location(
            "_stu_publisher", BRIDGE / "scripts/turnkey_publisher_assets.py")
        self.publisher = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, turnkey_bundle=self.verifier):
            spec.loader.exec_module(self.publisher)

    def publish(self, rows):
        blob = b"inert"
        record = dict(family="stu", file="sample.dll", sha256=sha256(blob).hexdigest(), sources=rows)
        files = {"stu-engine-manifest.json": payload.encoded(record), "sample.dll": blob}
        return self.publisher.stu_engine_payload(self.root, files.__getitem__)

    def test_stu_publisher_checks_index_when_source_and_row_disappear_together(self):
        self.assertEqual(self.publish(self.rows)[0], "sample.dll")
        removed = self.rows.pop()
        (self.root / removed["file"]).unlink()
        with self.assertRaisesRegex(ValueError, "package index.*extra="):
            self.publish(self.rows)
        (self.root / PACKAGE_INDEX).unlink()
        with self.assertRaisesRegex(ValueError, "Missing or redirected Stu package index"):
            self.publish(self.rows)

    def test_stu_publisher_rejects_malformed_evidence_and_path_aliases(self):
        first = self.rows[0]
        for rows in (None, {}, [], [None], [{}], [dict(file=5)], [dict(file=first["file"])],
                     [dict(first, sha256=None)], [dict(first, sha256="g" * 64)],
                     [dict(first, sha256="a" * 63)], [dict(first, file="../outside.cs")],
                     [dict(first, file=first["file"] + "/")], [dict(first, file="x:stream")],
                     [*self.rows, dict(first, file=first["file"].swapcase())]):
            with self.subTest(row=rows[-1] if rows else rows), self.assertRaises(ValueError):
                self.publish(rows)

    def test_stu_publisher_rejects_extra_input_and_independent_digest_drift(self):
        extra = self.root / "assets/stu-native/profile/addition.py"
        extra.write_bytes(b"# extra")
        with self.assertRaisesRegex(ValueError, "engine manifest.*missing="):
            self.publish(self.rows)
        extra.unlink()
        (self.root / self.rows[0]["file"]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "engine manifest.*different source"):
            self.publish(self.rows)
        self.rows[0]["sha256"] = sha256(b"changed").hexdigest()
        with self.assertRaisesRegex(ValueError, "package index.*different source"):
            self.publish(self.rows)


class PortablePayloadTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.delivery = self.root / "assets/pro-native-bridge/delivery/source"
        self.manifest = "assets/pro-native-bridge/delivery/source/source-and-dependency-manifest.json"

    def put(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = content if isinstance(content, bytes) else payload.encoded(content)
        path.write_bytes(raw)
        return sha256(raw).hexdigest()

    def test_python_selects_staged_abi(self):
        for abi in ("311", "317"):
            folder = self.root / abi
            for name in ("python.exe", f"python{abi}.zip", f"python{abi}.dll", f"python{abi}._pth"):
                self.put(folder / name, b"inert")
            payload.configure_python(folder)
            lines = (folder / f"python{abi}._pth").read_text().splitlines()
            self.assertIn(f"python{abi}.zip", lines)
            self.assertIn("../../", lines)
            self.assertFalse(any(Path(p).is_absolute() for p in lines))

    def test_unknown_proof_name_redacted_after_verification(self):
        source = self.put("sources/hello.cs", b"// example")
        proof = self.put("artifacts/group/item.json", {"local_official_help": {"path": "local-only"}})
        original = self.put(self.manifest, {"sources": [dict(name="hello.cs", sha256=source)],
            "owned_artifacts": [dict(task_relative_file="group/item.json", sha256=proof)]})
        payload.pack_sources(self.delivery, self.root, self.root)
        self.assertEqual(payload.digest(self.root / self.manifest), original)
        record = payload.read(self.delivery / "pro-source-public.json")["files"][0]
        self.assertEqual(record["origin_sha256"], proof)
        with ZipFile(self.delivery / "pro-source-pack.zip") as packed:
            raw = packed.read(record["path"])
            self.assertNotIn(b"local-only", raw)
            self.assertEqual(record["sha256"], sha256(raw).hexdigest())

        script = Path(__file__).resolve().parents[1] / "bridges/mcgs-engineering/scripts/turnkey_bundle.py"
        spec = importlib.util.spec_from_file_location("_synthetic_bundle", script)
        verifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verifier)
        self.assertEqual(verifier._verified_pro_pack(self.delivery), {"sources/hello.cs", record["path"]})
        index = self.delivery / "pro-source-public.json"
        mapping = payload.read(index)
        for field in ("origin_sha256", "sha256"):
            original_record = dict(record)
            mapping["files"] = [dict(original_record, **{field: "a" * 64})]
            self.put(index, mapping)
            with self.subTest(field=field), self.assertRaises(ValueError):
                verifier._verified_pro_pack(self.delivery)

    def test_existing_public_proof_is_copied_verbatim(self):
        source = self.put("sources/hello.cs", b"// example")
        self.put(self.manifest, {"sources": [dict(name="hello.cs", sha256=source)], "owned_artifacts": []})
        external = self.root / "external"
        archive, proof = "pro-source-pack.zip", "pro-source-public.json"
        self.put(external / archive, b"unchanged until full verification")
        with self.assertRaisesRegex(ValueError, "together"):
            payload.prepare_pro_sources(self.delivery, self.root, external)
        self.put(external / proof, b"unchanged proof")
        (external / "artifacts").mkdir()
        with self.assertRaisesRegex(ValueError, "raw artifacts"):
            payload.prepare_pro_sources(self.delivery, self.root, external)
        (external / "artifacts").rmdir()
        payload.prepare_pro_sources(self.delivery, self.root, external)
        for name in archive, proof:
            self.assertEqual((external / name).read_bytes(), (self.delivery / name).read_bytes())

    def test_traversal_collision_and_tampering(self):
        for name in ("../escape", "x/../escape", "x:ads", "a\\b", "AUX"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                payload.checked(self.root, name)
        self.put("sources/A.cs", b"original")
        with self.assertRaises(ValueError):
            payload.checked(self.root, "sources/A.cs", "0" * 64)
        self.put(self.manifest, dict(sources=[dict(name=f, sha256="0"*64) for f in ("A.cs", "a.cs")],
                                     owned_artifacts=[]))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            payload.pack_sources(self.delivery, self.root, self.root)

    def make_publisher(self, source="Test.cs"):
        for name in (*RELEASE_MODULES, payload.BRIDGE_CONTRACT, MATERIALIZER):
            self.put(name, (BRIDGE / name).read_bytes())
        identity = payload.read(self.root / payload.BRIDGE_CONTRACT)
        files = [identity[k] for k in ("client_file", "bridge_file", "hook_file")]
        rows = [dict(file=f, bytes=len(f.encode()), sha256=self.put("bundle/engine/bridge/" + f, f.encode()))
                for f in files]
        self.put(BRIDGE_MANIFEST, dict(
            schema=1, artifacts=rows, identity=identity, contract=identity["release"],
            sources=[dict(file="example.cs", sha256=sha256(b"example").hexdigest())],
            source_inputs=[dict(file="build.py", sha256=sha256(b"build").hexdigest())],
            native_hook=dict(bytes=rows[2]["bytes"], sha256=rows[2]["sha256"]),
            receiver_compilation_required=False, vendor_files_included=False))
        pro = self.put("bundle/engine/business/pro.dll", b"inert")
        stu = self.put("bundle/engine/business/stu/stu.dll", b"sample")
        self.put(PRO_MANIFEST, dict(
            schema="mcgs-portable-engine-release/v1", engine_contract="mcgs-portable-engine/v1",
            file="pro.dll", size=len(b"inert"), sha256=pro, source_manifest_sha256=self.put(self.manifest, dict(
                sources=[dict(name=source, sha256=self.put("sources/" + source, b"// demo"))], owned_artifacts=[])),
            source_catalog_sha256=self.put("assets/pro-native-bridge/abi-adapter/catalogs/source-addresses.json", {})))
        payload.pack_sources(self.delivery, self.root, self.root)
        self.put(STU_MANIFEST, dict(family="stu", file="stu.dll", sha256=stu,
                                    sources=copy_stu_inputs(self.root)))
        payload.write_pointer(self.root)
        return pro, stu

    def test_stu_fingerprint_matches_compiler_inputs_regardless_of_row_order(self):
        self.make_publisher()
        release = payload.read(self.root / STU_MANIFEST)
        release["sources"].reverse()
        self.put(STU_MANIFEST, release)
        payload.write_pointer(self.root)
        pairs = sorted((r["file"], r["sha256"]) for r in release["sources"])
        pointer = payload.read(self.root / "turnkey-location.json")
        self.assertEqual(pointer["stu_engine_source_sha256"], sha256(payload.encoded(pairs)).hexdigest())
        payload.verify_delivery(REPOSITORY, self.root)

    def assert_release_rejected(self, reason):
        before = [(self.root / name).read_bytes() for name in ("turnkey-location.json", "bundle/bundle.json")]
        with self.assertRaisesRegex(ValueError, reason):
            payload.write_pointer(self.root, "must-not-publish")
        self.assertEqual(before, [(self.root / name).read_bytes()
                                  for name in ("turnkey-location.json", "bundle/bundle.json")])
        with self.assertRaisesRegex(ValueError, reason):
            payload.verify_delivery(REPOSITORY, self.root)

    def assert_stu_rejected(self, release, reason):
        self.put(STU_MANIFEST, release)
        # Even a forged, internally consistent pointer must fail on readback.
        pairs = sorted((r["file"], r["sha256"]) for r in release["sources"])
        pointer = payload.read(self.root / "turnkey-location.json")
        pointer["stu_engine_source_sha256"] = sha256(payload.encoded(pairs)).hexdigest()
        self.put("turnkey-location.json", pointer)
        self.assert_release_rejected(reason)

    def test_stu_missing_manifest_row_and_joint_omission(self):
        self.make_publisher()
        release = payload.read(self.root / STU_MANIFEST)
        lost = release["sources"].pop()
        self.assert_stu_rejected(release, "engine manifest.*missing=")
        (self.root / lost["file"]).unlink()
        self.assert_stu_rejected(release, "package index.*extra=")
        index = payload.read(self.root / PACKAGE_INDEX)
        index["files"] = [r for r in index["files"] if r["file"] != lost["file"]]
        self.put(PACKAGE_INDEX, index)
        self.assert_stu_rejected(release, "Checksum mismatch.*package-files")

    def test_stu_duplicate_paths_and_windows_case_aliases(self):
        self.make_publisher()
        release = payload.read(self.root / STU_MANIFEST)
        rows = release["sources"]
        for name in (rows[0]["file"], rows[0]["file"].swapcase()):
            with self.subTest(name=name):
                self.assert_stu_rejected(dict(release, sources=rows + [dict(rows[0], file=name)]),
                                         "duplicate Stu source path")

    def test_stu_unlisted_sources_and_extra_manifest_rows(self):
        self.make_publisher()
        release = payload.read(self.root / STU_MANIFEST)
        for extra in ("src/Extra.cs", "profile/extra.py"):
            name = "assets/stu-native/" + extra
            with self.subTest(name=name):
                row = dict(file=name, sha256=self.put(name, b"extra"))
                self.assert_stu_rejected(release, "engine manifest.*missing=")
                expanded = dict(release, sources=release["sources"] + [row])
                self.assert_stu_rejected(expanded, "package index.*missing=")
                (self.root / name).unlink()
                self.assert_stu_rejected(expanded, "engine manifest.*extra=")

    def test_stu_replaced_source_even_if_manifest_is_rehashed(self):
        self.make_publisher()
        release = payload.read(self.root / STU_MANIFEST)
        row = release["sources"][-1]
        original = (self.root / row["file"]).read_bytes()
        changed = self.put(row["file"], bytes([original[0] ^ 1]) + original[1:])
        self.assert_stu_rejected(release, "engine manifest.*different source")
        row["sha256"] = changed
        self.assert_stu_rejected(release, "package index.*different source")

    def test_publisher_manifests_drive_component_selection(self):
        pro, stu = self.make_publisher()
        pointer = payload.read(self.root / "turnkey-location.json")
        self.assertEqual(pointer["packaged_engine_sha256"], pro)
        self.assertEqual(pointer["stu_engine_sha256"], stu)
        self.assertEqual(pointer["bundle_root"], "bundle")
        repository = Path(__file__).resolve().parents[1]
        bundle, info = payload.verify_delivery(repository, self.root)
        self.assertEqual(bundle, self.root / "bundle")
        self.assertTrue(info["portable"])
        self.assertEqual(pointer["release"], payload.RELEASE)
        self.assertEqual(info["release"], payload.RELEASE)
        for name in ("turnkey-location.json", "bundle/bundle.json"):
            original = payload.read(self.root / name)
            self.put(name, dict(original, release="stale"))
            with self.assertRaisesRegex(ValueError, "must target"):
                payload.verify_delivery(repository, self.root)
            self.put(name, original)
        self.put("bundle/engine/bridge/undeclared.bin", b"not declared")
        with self.assertRaisesRegex(ValueError, "unexpected files"):
            payload.verify_delivery(repository, self.root)
        client = payload.read(self.root / BRIDGE_MANIFEST)["identity"]["client_file"]
        self.put("bundle/engine/bridge/" + client, b"changed")
        with self.assertRaisesRegex(ValueError, "Checksum"):
            payload.write_pointer(self.root)

    def test_transport_lengths_are_required_even_with_matching_digests(self):
        self.make_publisher()
        inventory = payload.read(self.root / BRIDGE_MANIFEST)
        for row in inventory["artifacts"]:
            size = row.pop("bytes")
            for value in (None, size + 1, float(size), str(size), True):
                with self.subTest(name=row["file"], value=value):
                    if value is not None:
                        row["bytes"] = value
                    self.put(BRIDGE_MANIFEST, inventory)
                    self.assert_release_rejected("Component byte count mismatch.*" + row["file"])
            row["bytes"] = size
        for hook in (dict(bytes=1), dict(sha256="0" * 64), dict(bytes=float(inventory["native_hook"]["bytes"])),
                     dict(size=0), dict(file="different.dll")):
            with self.subTest(hook=hook):
                self.put(BRIDGE_MANIFEST, dict(inventory, native_hook={**inventory["native_hook"], **hook}))
                self.assert_release_rejected("Native hook differs")
        del inventory["native_hook"]
        self.put(BRIDGE_MANIFEST, inventory)
        self.assert_release_rejected("Native hook differs")

    def component_fields(self):
        """Yield independent mutations, including the hook copy and nested source declarations."""
        self.make_publisher()
        payload.verify_delivery(REPOSITORY, self.root)
        for name, paths in (
            (BRIDGE_MANIFEST, [(), ("identity",), ("native_hook",), ("sources", 0), ("source_inputs", 0),
                               *(("artifacts", i) for i in range(3))]),
            (PRO_MANIFEST, [()]), (STU_MANIFEST, [(), ("sources", 0)]),
            ("turnkey-location.json", [(), ("source_contract",)]),
            ("bundle/bundle.json", [(), ("business_engines",)]),
        ):
            original = (self.root / name).read_bytes()
            for path in paths:
                row = json.loads(original)
                for part in path:
                    row = row[part]
                for key in row:
                    with self.subTest(name=name, path=path, key=key):
                        try:
                            yield name, original, payload.encoded(row), key
                        finally:
                            self.put(name, original)

    def assert_field_rejected(self, name, reason):
        if name in (BRIDGE_MANIFEST, PRO_MANIFEST, STU_MANIFEST):
            self.assert_release_rejected(reason)
        else:  # Generated at publish time, checked independently on readback.
            with self.assertRaisesRegex(ValueError, reason):
                payload.verify_delivery(REPOSITORY, self.root)

    def test_component_keys_must_match_runtime_spelling(self):
        for name, raw, row, key in self.component_fields():
            changed = row.replace(payload.encoded(key) + b":", payload.encoded(key.capitalize()) + b":", 1)
            self.put(name, raw.replace(row, changed, 1))
            self.assert_field_rejected(name, "Noncanonical component field")
        for name in (STU_MANIFEST, PRO_MANIFEST):
            original = payload.read(self.root / name)
            for field in ("Bytes", "bytes ", "_bytes", "1size", "sha256\n", "甲", ""):
                with self.subTest(name=name, field=field):
                    self.put(name, {**original, field: 0})
                    self.assert_release_rejected("Noncanonical component field")
            self.put(name, original)

    def test_duplicate_component_keys_rejected_before_json_collapses_them(self):
        for name, raw, row, key in self.component_fields():
            keys = [payload.encoded(key), payload.encoded(key.upper())]
            if key == "bytes":
                keys.append(b'"\\u0062ytes"')
            for spelling in keys:
                with self.subTest(spelling=spelling):
                    # A permissive parser would keep the valid, final value.
                    self.put(name, raw.replace(row, b"{" + spelling + b":null," + row[1:], 1))
                    self.assert_field_rejected(name, "(Duplicate|Noncanonical) component field")

    def test_component_digests_require_lowercase_hex_everywhere(self):
        for name, raw, row, key in self.component_fields():
            if key == "sha256" or key.endswith("_sha256"):
                value = json.loads(row)[key].encode("ascii")
                self.assertNotEqual(value, value.upper())
                self.put(name, raw.replace(row, row.replace(value, value.upper(), 1), 1))
                self.assert_field_rejected(name, "Expected lowercase SHA-256")
        inventory = payload.read(self.root / BRIDGE_MANIFEST)
        inventory["native_hook"]["imports"] = {"kernel32.dll": [], "example-lib.dll": []}
        inventory["uses_sha256"] = "0" * 64
        inventory["nonsha256"] = True
        self.put(BRIDGE_MANIFEST, inventory)
        payload.verify_delivery(REPOSITORY, self.root)
        for value in (None, "g" * 64, "a" * 63, "a" * 64 + "\n"):
            with self.subTest(value=value):
                self.put(BRIDGE_MANIFEST, dict(inventory, uses_sha256=value))
                self.assert_release_rejected("Expected lowercase SHA-256")

    def test_business_component_lengths_and_contracts(self):
        self.make_publisher()
        for name in (PRO_MANIFEST, STU_MANIFEST):
            original = payload.read(self.root / name)
            for field in ("size", "bytes"):
                for value in (0, 12, True, None):
                    with self.subTest(name=name, field=field, value=value):
                        self.put(name, dict(original, **{field: value}))
                        self.assert_release_rejected(f"Component byte count mismatch .*{field}")
            if name == PRO_MANIFEST:
                self.put(name, {k: v for k, v in original.items() if k != "size"})
                self.assert_release_rejected("Component byte count mismatch .*size")
            for key in (("schema", "engine_contract") if name == PRO_MANIFEST else ("family",)):
                with self.subTest(name=name, key=key):
                    self.put(name, dict(original, **{key: "unknown"}))
                    self.assert_release_rejected("Unexpected business engine contract")
            self.put(name, original)
        payload.verify_delivery(REPOSITORY, self.root)

    def test_transport_contract_is_exact_and_independently_bound(self):
        self.make_publisher()
        inventory = payload.read(self.root / BRIDGE_MANIFEST)
        identity = inventory["identity"]
        for key in identity:
            with self.subTest(key=key):
                value = "00000000-0000-0000-0000-000000000000" if key.endswith("_guid") else None
                altered = dict(identity, **{key: value})
                self.put(BRIDGE_MANIFEST, dict(inventory, identity=altered))
                self.assert_release_rejected("Transport identity")
        for change in (dict(schema=True), dict(contract="other"), dict(vendor_files_included=True),
                       dict(receiver_compilation_required=True), dict(identity=dict(identity, schema=True)),
                       dict(identity=dict(identity, extra=1)), dict(identity={})):
            with self.subTest(change=change):
                self.put(BRIDGE_MANIFEST, dict(inventory, **change))
                self.assert_release_rejected("Transport identity")
        # Changing both staged copies of the GUID cannot redefine the publisher's contract.
        altered = dict(identity, class_guid=identity["interface_guid"])
        self.put(BRIDGE_MANIFEST, dict(inventory, identity=altered))
        self.put(payload.BRIDGE_CONTRACT, altered)
        self.assert_release_rejected("Checksum mismatch.*contract.json")

    def test_transport_roles_require_unique_exact_artifact_names(self):
        self.make_publisher()
        inventory = payload.read(self.root / BRIDGE_MANIFEST)
        rows = inventory["artifacts"]
        extra = dict(file="new-resource.dat", bytes=4, sha256=self.put("bundle/engine/bridge/new-resource.dat", b"data"))
        for altered in (rows[:2], rows + [extra]):
            with self.subTest(count=len(altered)):
                self.put(BRIDGE_MANIFEST, dict(inventory, artifacts=altered))
                self.assert_release_rejected("Expected exactly three bridge artifacts")
        for altered in (rows[:2] + [rows[0]], rows[:2] + [extra]):
            with self.subTest(file=altered[-1]["file"]):
                self.put(BRIDGE_MANIFEST, dict(inventory, artifacts=altered))
                self.assert_release_rejected("duplicate or unexpected bridge artifact")
        name = rows[0]["file"]
        self.put("bundle/engine/bridge/" + name.swapcase(), name.encode())
        rows[0]["file"] = name.swapcase()
        self.put(BRIDGE_MANIFEST, inventory)
        self.assert_release_rejected("duplicate or unexpected bridge artifact")

    def test_release_disallows_missing_index_even_for_external_delivery(self):
        self.make_publisher()
        verifier = payload._delivery_verifier(REPOSITORY, self.root)
        (self.root / PACKAGE_INDEX).unlink()
        verifier.verify_complete(self.root / "bundle")  # Legacy external read is still supported.
        self.assert_release_rejected("Missing Stu package index")

    def test_release_requires_stu_csharp_sources(self):
        self.make_publisher()
        release = payload.read(self.root / STU_MANIFEST)
        for row in release["sources"]:
            if row["file"].lower().endswith(".cs"):
                (self.root / row["file"]).unlink()
        release["sources"] = [r for r in release["sources"] if not r["file"].lower().endswith(".cs")]
        self.put(STU_MANIFEST, release)
        with self.assertRaisesRegex(ValueError, "Release requires indexed Stu C# sources"):
            payload.write_pointer(self.root)
        with self.assertRaisesRegex(ValueError, "Stu package index.*extra="):
            payload.verify_delivery(REPOSITORY, self.root)

    def test_strict_release_rejects_pro_pack_without_csharp(self):
        self.make_publisher(source="note.txt")
        verifier = payload._delivery_verifier(REPOSITORY, self.root)
        verifier.verify_complete(self.root / "bundle")
        with self.assertRaisesRegex(ValueError, "Missing portable Pro C# release sources"):
            payload.verify_delivery(REPOSITORY, self.root)

    def test_strict_release_requires_all_indexed_bridge_modules_nonempty(self):
        self.make_publisher()
        for name in RELEASE_MODULES:
            with self.subTest(name=name):
                self.put(name, b" \r\n\t")
                with self.assertRaisesRegex(ValueError, "empty or unindexed release module: " + name):
                    payload.verify_delivery(REPOSITORY, self.root)
                self.put(name, (BRIDGE / name).read_bytes())
        payload.verify_delivery(REPOSITORY, self.root)

    def test_release_requires_the_allowlisted_indexed_bridge_materializer(self):
        self.make_publisher()
        original = (self.root / MATERIALIZER).read_bytes()
        self.put("assets/pro-native-bridge/portable-engine/materialize.py", original)
        for content in (None, b"", b"\xef\xbb\xbf \r\n\t", b" " * len(original), b"#" * len(original)):
            with self.subTest(length=None if content is None else len(content)):
                if content is None:
                    (self.root / MATERIALIZER).unlink()
                else:
                    self.put(MATERIALIZER, content)
                with self.assertRaisesRegex(ValueError, "empty or unindexed release module: " + MATERIALIZER):
                    payload.verify_delivery(REPOSITORY, self.root)
        self.put(MATERIALIZER, original)
        read = payload.read

        def without_materializer(path):
            doc = read(path)
            if path.name == "Portable-AllowList.json":
                doc["bridgeSources"].remove(MATERIALIZER)
            return doc

        with patch.object(payload, "read", side_effect=without_materializer):
            with self.assertRaisesRegex(ValueError, "allow-list entry: " + MATERIALIZER):
                payload.verify_delivery(REPOSITORY, self.root)
        payload.verify_delivery(REPOSITORY, self.root)

    def test_staged_verifier_is_rejected_without_importing_it(self):
        self.make_publisher()
        self.put("scripts/turnkey_bundle.py", b"raise AssertionError('untrusted script')")
        payload.write_pointer(self.root)
        with self.assertRaisesRegex(ValueError, "unindexed release module: scripts/turnkey_bundle.py"):
            payload.verify_delivery(REPOSITORY, self.root)

    def test_outer_manifest_cannot_authorize_extra_modules(self):
        """A self-consistent inert light kit cannot extend the trusted module list."""
        kit = self.root
        app = "app/PlcMcgsSync.App/bin/Release/net10.0-windows/PlcMcgsSync.App"
        collector = "collectors/TiaOpennessCollector/bin/Release/net48/TiaOpennessCollector.exe"
        spec = Path(__file__).with_name("Portable-Requirements.psd1").read_text(encoding="utf-8-sig")
        modules = [line.strip().strip("'") for line in spec.splitlines() if line.strip().startswith("'engine/")]
        self.assertEqual(len(modules), 71)
        here = Path(__file__).resolve().parent
        for name in [*modules, collector, collector + ".config", "LICENSE", "THIRD_PARTY_NOTICES.md",
                     "README.md", "docs/ARCHITECTURE_AND_SPEC.md", "Verify-Bundle.ps1",
                     "scripts/Start-PlcMcgsSync.ps1", "scripts/Stop-PlcMcgsSync.ps1",
                     *(app + ext for ext in (".exe", ".dll", ".deps.json", ".runtimeconfig.json")),
                     *(f"packaging/{n}" for n in ("README.md", "Portable-Requirements.psd1", "Portable-Inventory.ps1",
                                                "Doctor.ps1", "Install-Shortcuts.ps1")),
                     *(entry.name for entry in (here / "launchers").glob("*.cmd"))]:
            self.put(kit / name, (REPOSITORY / name).read_bytes()
                     if name in {"LICENSE", "THIRD_PARTY_NOTICES.md", "packaging/Portable-Inventory.ps1",
                                 "packaging/Portable-Requirements.psd1"} else b"inert")

        def check(expected, rejected_helper=None):
            listing = [dict(path=f.relative_to(kit).as_posix(), bytes=f.stat().st_size, sha256=payload.digest(f))
                       for f in kit.rglob("*") if f.is_file() and f.name != "bundle-manifest.json"]
            self.put(kit / "bundle-manifest.json", dict(schema="PlcMcgsSync.portable/v1", standalone=False,
                     files=listing, engineModules=modules, totalBytes=sum(f["bytes"] for f in listing),
                     fileCount=len(listing)))
            shells = {exe for n in ("powershell.exe", "pwsh") if (exe := shutil.which(n))}
            if os.name == "nt":
                self.assertTrue(shells)
            env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
            for shell in shells:
                result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", str(here / "Verify-Bundle.ps1"), "-BundleRoot", str(kit), "-Json", "-Strict"],
                    env=env, capture_output=True, timeout=40, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                report = json.loads(result.stdout.decode("utf8", errors="replace"))
                self.assertEqual(report["ok"], expected, report)
                self.assertEqual(result.returncode == 0, expected, result.stderr)
                if rejected_helper:
                    self.assertIn(rejected_helper, " ".join(report["errors"]))
                    self.assertNotIn(b"unexpected-helper-execution", result.stdout + result.stderr)

        check(True)
        self.put("engine/__init__.py", b"")
        check(False, "engine/__init__.py")  # Includes an updated size and SHA-256 in the outer manifest.
        self.put("engine/__init__.py", b"inert")
        helper = "packaging/Portable-Inventory.ps1"
        self.put(helper, b"throw 'unexpected-helper-execution'")
        check(False, helper)  # Even a recomputed outer manifest cannot replace trusted helpers.
        self.put(helper, (REPOSITORY / helper).read_bytes())
        modules.append("engine/extension/new.py")
        self.put(modules[-1], b"inert")
        check(False)
