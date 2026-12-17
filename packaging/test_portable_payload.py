"""Inert staging inputs only. No vendor applications or installed bridge."""
from hashlib import sha256
import importlib.util
from pathlib import Path
import json
import os
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from zipfile import ZipFile

import portable_payload as payload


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

    def make_publisher(self):
        files = ["client.exe", "transport.dll", "hook.dll", "new-resource.dat"]
        identities = dict(zip(("client_file", "bridge_file", "hook_file"), files), release="test/next")
        rows = [dict(file=f, sha256=self.put("bundle/engine/bridge/" + f, f.encode())) for f in files]
        self.put("bundle/engine/bridge/portable-bridge-manifest.json", dict(
            artifacts=rows, identity=identities, contract="test/next"))
        pro = self.put("bundle/engine/business/pro.dll", b"inert")
        stu = self.put("bundle/engine/business/stu/stu.dll", b"sample")
        self.put("bundle/engine/business/portable-engine-manifest.json", dict(
            file="pro.dll", sha256=pro, source_manifest_sha256=self.put(self.manifest, dict(
                sources=[dict(name="Test.cs", sha256=self.put("sources/Test.cs", b"// demo"))], owned_artifacts=[])),
            source_catalog_sha256=self.put("assets/pro-native-bridge/abi-adapter/catalogs/source-addresses.json", {})))
        self.put("bundle/engine/business/stu/stu-engine-manifest.json", dict(
            family="stu", file="stu.dll", sha256=stu, sources=[dict(file="src.cs", sha256=self.put("src.cs", b"//example"))]))
        payload.write_pointer(self.root)
        return pro, stu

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
        self.put("bundle/engine/bridge/undeclared.bin", b"not declared")
        with self.assertRaisesRegex(ValueError, "unexpected files"):
            payload.verify_delivery(repository, self.root)
        self.put("bundle/engine/bridge/new-resource.dat", b"changed")
        with self.assertRaisesRegex(ValueError, "Checksum"):
            payload.write_pointer(self.root)

    def test_outer_manifest_cannot_hide_an_inconsistent_component(self):
        """Run the trusted verifier on inert names only. No executable is loaded from the kit."""
        self.make_publisher()
        payload.pack_sources(self.delivery, self.root, self.root)
        self.put("LICENSE", b"example license")
        # Keep all cleanup under one fresh temporary directory.
        kit = Path(self.enterContext(TemporaryDirectory())).resolve()
        skill = kit / "bridges/mcgs-engineering"
        shutil.copytree(self.root, skill)
        app = "app/PlcMcgsSync.App/bin/Release/net10.0-windows/PlcMcgsSync.App"
        collector = "collectors/TiaOpennessCollector/bin/Release/net48/TiaOpennessCollector.exe"
        modules = ["engine/cli.py", "engine/server.py", "engine/extension/new.py"]
        here = Path(__file__).resolve().parent
        for name in [*modules, collector, collector + ".config", "LICENSE", "THIRD_PARTY_NOTICES.md",
                     "README.md", "docs/ARCHITECTURE_AND_SPEC.md", "Verify-Bundle.ps1",
                     "scripts/Start-PlcMcgsSync.ps1", "scripts/Stop-PlcMcgsSync.ps1",
                     "runtime/python/python.exe", "runtime/python/python317._pth",
                     *(app + ext for ext in (".exe", ".dll", ".deps.json", ".runtimeconfig.json")),
                     *(str(Path(app).parent / lib) for lib in ("hostfxr.dll", "coreclr.dll", "PresentationFramework.dll")),
                     *(f"packaging/{n}" for n in ("README.md", "Portable-Requirements.psd1", "Portable-Inventory.ps1",
                                                "Doctor.ps1", "Install-Shortcuts.ps1")),
                     *(entry.name for entry in (here / "launchers").glob("*.cmd"))]:
            self.put(kit / name, b"example license" if name == "LICENSE" else b"inert")

        def check(expected):
            listing = [dict(path=f.relative_to(kit).as_posix(), bytes=f.stat().st_size, sha256=payload.digest(f))
                       for f in kit.rglob("*") if f.is_file() and f.name != "bundle-manifest.json"]
            self.put(kit / "bundle-manifest.json", dict(schema="PlcMcgsSync.portable/v1", standalone=True,
                     files=listing, engineModules=modules, totalBytes=sum(f["bytes"] for f in listing),
                     fileCount=len(listing)))
            shells = {exe for n in ("powershell.exe", "pwsh") if (exe := shutil.which(n))}
            if os.name == "nt":
                self.assertTrue(shells)
            env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
            for shell in shells:
                result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", str(here / "Verify-Bundle.ps1"), "-BundleRoot", str(kit), "-Json"],
                    env=env, capture_output=True, timeout=40, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                report = json.loads(result.stdout.decode("utf8", errors="replace"))
                self.assertEqual(report["ok"], expected, report)
                self.assertEqual(result.returncode == 0, expected, result.stderr)

        check(True)
        self.put(skill / "bundle/engine/bridge/new-resource.dat", b"changed")
        check(False)
