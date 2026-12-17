"""Self-contained ZIP checks. No editor, downloaded binaries or user profiles."""
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from engine import bridge_paths as paths
from engine.adapters.hmi import native_aliases as aliases, stu_delete_capability as stu


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def fixture(skill, rules):
    """Use the published source contract and inert substitutes for executable files."""
    root = skill / "bundle"
    bridge = root / "engine/bridge"
    business = root / "engine/business"
    (business / "stu").mkdir(parents=True)
    bridge.mkdir()
    transport = {}
    for filename in ("client.exe","bridge.dll","hook.dll"):
        (bridge / filename).write_bytes(filename.encode())
        transport[filename] = rules._sha(bridge / filename)
    client, library, hook = transport
    write_json(bridge / "portable-bridge-manifest.json", {
        "contract": "mcgs-portable-bridge/v6",
        "identity": dict(client_file=client, bridge_file=library, hook_file=hook,
                         release="mcgs-portable-bridge/v6"),
        "artifacts": [dict(file=key, sha256=value) for key, value in transport.items()],
    })
    pro = business / "McgsEngineering.Portable.dll"
    engine = business / "stu/McgsStuBusinessEngine.dll"
    pro.write_bytes(b"inert Pro")
    engine.write_bytes(b"inert Stu")
    inputs = []
    for path in (skill / "assets/stu-native").rglob("*"):
        if path.suffix == ".cs" or path.name in ("build-engine.py", "reference.json") or (
                path.parent.name == "profile" and path.suffix == ".py"):
            inputs.append(dict(file=path.relative_to(skill).as_posix(), sha256=rules._sha(path)))
    write_json(engine.parent / "stu-engine-manifest.json", dict(
        file=engine.name, sha256=rules._sha(engine), family="stu", sources=inputs))
    contract = {key: rules._sha(skill / "assets/pro-native-bridge" / relative)
                for key, relative in rules._PRO_INPUTS.items()}
    write_json(business / "portable-engine-manifest.json", dict(
        schema="mcgs-portable-engine-release/v1", file=pro.name, sha256=rules._sha(pro), **contract))
    write_json(root / "bundle.json", dict(
        schema=rules.SCHEMA, release="compatible-next", portable=True, products=[],
        bridge_artifacts="engine/bridge", business_engine=pro.relative_to(root).as_posix(),
        business_engines={"stu": engine.relative_to(root).as_posix()}))
    write_json(skill / "turnkey-location.json", dict(
        schema=1, release="compatible-next", bundle_root="bundle", receiver_compilation_required=False,
        stu_engine_source_sha256=rules.stu_engine_source_sha256(skill), stu_engine_sha256=rules._sha(engine),
        source_contract=contract, packaged_engine_sha256=rules._sha(pro)))
    return transport, rules._sha(pro), rules._sha(engine)


class PortableRelease(TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory(prefix="中文 解压 "))).resolve()
        self.skill = base / "同步 助手/bridges/mcgs-engineering"
        self.root = self.skill / "bundle"
        self.pointer = self.skill / "turnkey-location.json"
        self.verifier = rules = paths._bundle_verifier()
        self.enterContext(patch.dict(os.environ, HOME=str(base), USERPROFILE=str(base),
                                     LOCALAPPDATA=str(base), MCGS_ENGINEERING_ROOT="",
                                     MCGS_BUNDLE_ROOT=str(base / "not-selected")))
        source = paths._bundled_root()
        for name in ("src", "profile"):
            rel = "assets/stu-native/" + name
            shutil.copytree(source / rel, self.skill / rel, ignore=shutil.ignore_patterns("__pycache__"))
        for path in rules._PRO_INPUTS.values():
            rel = "assets/pro-native-bridge/" + path
            (self.skill / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / rel, self.skill / rel)
        (self.skill / "scripts").mkdir()
        (self.skill / "scripts/turnkey.py").touch()
        (self.skill / "run.ps1").touch()
        self.enterContext(patch.object(paths, "_bundled_root", return_value=self.skill))
        transport, pro, engine = fixture(self.skill, rules)
        self.pro_sha = pro

    def test_relocated_and_independent_of_cwd_and_cache(self):
        self.assertEqual(paths.bridge_root(), self.skill)
        self.assertEqual(paths.portable_bundle(), self.root)
        self.assertEqual(stu._release(), (self.skill / "scripts/turnkey.py", self.root))
        self.assertTrue(aliases._installed_pro_bridge())
        self.assertTrue(aliases.check_online_budget("mcgs_pro", [{"var_name": "设" * 256}],
                                                   engine_sha256=self.pro_sha))
        self.assertFalse(aliases._installed_pro_bridge("0" * 64))
        with self.assertRaises(ValueError):
            aliases.check_online_budget("mcgs_pro", [{"var_name": "设" * 256}], capabilities={})
        with patch.object(self.verifier, "default_cache", side_effect=AssertionError("global cache")):
            root, info = self.verifier.resolve(self.skill, allow_download=True)
            self.assertEqual(root, self.root)
            self.assertEqual(self.verifier.skill_directory(root, info), self.skill)
            self.assertEqual(self.verifier.python_executable(root, info), Path(sys.executable).resolve())
        self.assertFalse((self.root / "runtime").exists())
        self.assertFalse((self.root / "vendor").exists())

    def test_manifest_controls_future_transport_and_covers_new_components(self):
        folder = self.root / "engine/bridge"
        manifest = folder / "portable-bridge-manifest.json"
        metadata = json.loads(manifest.read_bytes())
        metadata["contract"] = metadata["identity"]["release"] = "next-transport"
        resource = folder / "辅助资源.bin"
        resource.write_bytes(b"inert")
        metadata["artifacts"].append(dict(file=resource.name, sha256=self.verifier._sha(resource)))
        write_json(manifest, metadata)
        self.assertEqual(paths.portable_bundle(), self.root)
        resource.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            paths.portable_bundle()

    def test_windows_powershell_fallback(self):
        shell = str(self.skill / "powershell.exe")
        with patch.dict(os.environ, MCGS_PWSH=""), patch.object(
                shutil, "which", side_effect=lambda name: shell if name == "powershell.exe" else None):
            self.assertEqual(paths.powershell_executable(), shell)
            self.assertEqual(self.verifier.powershell_executable(self.root, {"portable": True}), Path(shell))

    def test_incomplete_zip_never_loads_clients_from_another_distribution(self):
        from engine.adapters.hmi import stu_daemon
        (self.skill / "run.ps1").touch()
        self.pointer.unlink()
        with patch.object(stu_daemon.subprocess, "Popen", side_effect=AssertionError("child started")):
            with self.assertRaises(ValueError):
                stu_daemon._Client(self.skill / "run.ps1")
        with self.assertRaises(self.verifier.BundleUnavailable):
            self.verifier.resolve(self.skill, allow_download=True)

    def test_invalid_paths_do_not_fall_back_or_download(self):
        doc = json.loads(self.pointer.read_bytes())
        (self.skill.parent / "escape").mkdir()
        for value in ("../escape", "..\\escape", "x:bundle", "/bad/../escape",
                      "\\device", ".", "bundle.", "bundle:stream", "CON", "", None):
            with self.subTest(value=value):
                write_json(self.pointer, dict(doc, bundle_root=value))
                with self.assertRaises(self.verifier.BundleUnavailable), \
                        patch.object(self.verifier, "_obtain", side_effect=AssertionError("download")):
                    self.verifier.resolve(self.skill, allow_download=False)
                with self.assertRaises(ValueError):
                    stu._release()
                self.assertFalse(aliases._installed_pro_bridge())

    def test_normalized_path_keeps_resolved_boundary(self):
        self.assertEqual(self.verifier.pointer_root(self.pointer, "bundle/../bundle"), self.root)

    def test_junction_or_link_hiding_a_bundle(self):
        dest = self.skill.parent / "escaped"
        self.root.rename(dest)
        try:
            self.root.symlink_to(dest, target_is_directory=True)
        except OSError:
            # Model the resolved destination when Windows cannot create links.
            self.root.mkdir()
            resolve = Path.resolve
            def redirect(path, *args, **kwargs):
                return dest if path == self.root else resolve(path, *args, **kwargs)
            self.enterContext(patch.object(Path, "resolve", redirect))
        with self.assertRaisesRegex(ValueError, "link|junction"):
            self.verifier.pointer_root(self.pointer, "bundle")

    def test_tampered_executables_are_rejected(self):
        for dll in [*self.root.rglob("*.dll"), *self.root.rglob("*.exe")]:
            with self.subTest(component=dll.name):
                original = dll.read_bytes()
                dll.write_bytes(original + b"!")
                try:
                    with self.assertRaises(ValueError):
                        paths.portable_bundle(self.skill)
                    with self.assertRaises(self.verifier.BundleUnavailable):
                        self.verifier.resolve(self.skill)
                    self.assertFalse(aliases._installed_pro_bridge())
                finally:
                    dll.write_bytes(original)
        self.assertEqual(paths.portable_bundle(self.skill), self.root)

    def test_source_and_metadata_cross_checks(self):
        for file in [self.pointer, self.root / "bundle.json", *self.root.rglob("*manifest.json"),
                     self.skill / "assets/stu-native/profile/reference.json"]:
            with self.subTest(file=file.name):
                original = file.read_bytes()
                try:
                    write_json(file, {"release": "old"})
                    with self.assertRaises(ValueError):
                        paths.portable_bundle(self.skill)
                finally:
                    file.write_bytes(original)
        for key in ("release", "stu_engine_sha256", "stu_engine_source_sha256", "packaged_engine_sha256"):
            with self.subTest(key=key):
                original = self.pointer.read_bytes()
                try:
                    write_json(self.pointer, {**json.loads(original), key: "0" * 64})
                    with self.assertRaises(ValueError):
                        paths.portable_bundle(self.skill)
                finally:
                    self.pointer.write_bytes(original)
        (self.root / "extra.dll").touch()
        with self.assertRaises(ValueError):
            paths.portable_bundle(self.skill)
