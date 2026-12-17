"""No real editor, queue discovery, prepare-online calls or DLL loads."""
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from tests.external_samples import native_enabled
from unittest.mock import patch

from engine.adapters.hmi import auto_route, stu_delete_capability as caps
from engine.adapters.hmi.stu_lifecycle import _Session
from engine.ir.models import BindingConfig


class _Bridge(_Session):
    NATIVE = {**_Session.NATIVE, "capabilities": "capabilities"}


class DeleteCapabilityTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.root / "工程.MCS"
        self.project.write_bytes(b"project")
        self.connection = self.root / "original.json"
        self.work = self.root / "connections"
        self.binding = BindingConfig(hmi_device="设备0", hmi_project_path=str(self.project), hmi_mode="online_stu",
                                     hmi_options={"connection": str(self.connection)})
        self.enterContext(patch.object(auto_route, "_stu_processes", return_value={214: 172300000}))
        self.prepare = self.enterContext(patch.object(caps, "_prepare", return_value=self.doc()))
        self.release = self.enterContext(patch.object(caps, "_release", return_value=(self.root / "turnkey.py", self.root)))
        self.enterContext(patch.dict(caps._CAPS, clear=True))
        self.enterContext(patch.dict(caps._HANDOFFS, clear=True))
        self.failure = ""
        self.ops = []
        def intercept(bridge, operation, **kw):
            self.assertEqual(operation, "capabilities")
            doc = json.loads(Path(bridge.connection).read_bytes())
            active = doc["active_engine"]
            updated = active["sha256"] not in ("1"*64, "d"*64)
            self.ops.append(updated)
            features = {op: {"state": "located"} for op in caps._OPS} if updated else {}
            result = dict(op=operation, ok=True, read_only=True, engine_family="McgsStu",
                          project_path=bridge.project, application_project_path=bridge.project,
                          actual_project=bridge.project, process_id=214, thread_id=11, creation_filetime=172300000,
                          engineering_delivery_scope_sha256=doc["scope_sha256"], engine_sha256=active["sha256"],
                          bridge_bootstrap_scope_sha256="b"*64, features=features, native_write=list(features))
            if not updated:
                result["features"]["unrelated"] = {"state": "located"}
                result["native_write"].append("unrelated")
            if self.failure == "feature":
                result["features"]["data-delete-batch"]["state"] = "unavailable"
            elif self.failure == "not registered":
                result["features"]["device-channel-delete"]["registered"] = False
            elif self.failure == "unexpected action":
                result["features"]["data-delete-batch"]["native_action_executed"] = True
            elif self.failure == "write":
                result["native_write"] = ["data-delete-batch"]
            elif self.failure == "wrong path":
                result["application_project_path"] = str(self.root / "other.MCS")
            elif self.failure == "scope":
                result["engineering_delivery_scope_sha256"] = "a"*64
            elif self.failure == "changed":
                self.project.write_bytes(b"different")
            return result
        self.enterContext(patch.object(_Bridge, "_run", intercept))

    def doc(self, old=False):
        scope = ("c" if old else "e")*64
        return dict(status="connected", family="stu", phase="ready", reused_connection=True, project_written=False,
                    queue_liveness={"verified": True}, scope_sha256=scope,
                    target=dict(editor=str(self.root / "McgsSetStu.exe"), pid=214, ui_thread=11,
                                creation_filetime=172300000),
                    active_engine=dict(bootstrap_scope_sha256="b"*64, engine_scope_sha256=scope,
                                       sha256="d"*64 if old else caps.ENGINE_SHA256))

    def pin(self, old=False):
        self.connection.write_text(json.dumps(self.doc(old)), encoding="utf-8")
        bridge = _Bridge.from_binding(self.binding, work_dir=self.root)
        bridge.pin(sha256(b"project").hexdigest())
        return bridge

    def test_supported_hot_cache_still_pins_session(self):
        for _ in range(3):
            bridge = self.pin()
            self.assertFalse(caps.is_verified_v2(bridge))
            self.assertIs(caps.ensure_delete_capability(bridge, self.work), bridge)
            self.assertEqual(bridge._session[3], caps.ENGINE_SHA256)
            self.assertTrue(caps.is_verified_v2(bridge))
        self.assertEqual(self.ops, [True])
        self.prepare.assert_not_called()
        bridge = self.pin()
        self.connection.write_bytes(self.connection.read_bytes()+b" ")
        with self.assertRaisesRegex(ValueError, "变化"):
            caps.ensure_delete_capability(bridge, self.work)
        self.assertFalse(caps.is_verified_v2(bridge))

    def test_invalidated_v2_receipt_or_release_cannot_authorize_a_middle_delete(self):
        bridge = caps.ensure_delete_capability(self.pin(), self.work)
        self.assertTrue(caps.is_verified_v2(bridge))
        self.connection.write_bytes(self.connection.read_bytes() + b" ")
        self.assertFalse(caps.is_verified_v2(bridge))
        bridge = caps.ensure_delete_capability(self.pin(), self.work)
        self.release.side_effect = ValueError("指针变化")
        self.assertFalse(caps.is_verified_v2(bridge))
        with self.assertRaisesRegex(ValueError, "指针变化"):
            caps.ensure_delete_capability(bridge, self.work)
        self.assertEqual(self.ops, [True])
        self.prepare.assert_not_called()

    def test_v1_must_upgrade_and_v2_capabilities_must_be_reread(self):
        doc = self.doc(old=True)
        doc["active_engine"]["sha256"] = ("1" * 64)
        self.connection.write_text(json.dumps(doc), encoding="utf-8")
        old = _Bridge.from_binding(self.binding, work_dir=self.root)
        old.pin(sha256(b"project").hexdigest())
        new = caps.ensure_delete_capability(old, self.work)
        self.assertFalse(caps.is_verified_v2(old))
        self.assertTrue(caps.is_verified_v2(new))
        self.assertEqual(self.ops, [False, True])
        self.prepare.assert_called_once()
        self.assertEqual(json.loads(self.connection.read_bytes()), doc)

    def test_old_cached_v1_handoff_is_a_route_hint_only(self):
        original = self.pin(old=True)
        self.work.mkdir()
        intermediate = caps._path(self.work, original._connection_sha.hex())
        doc = self.doc()
        doc["active_engine"]["sha256"] = ("1" * 64)
        intermediate.write_bytes(json.dumps(doc).encode())
        self.assertEqual(caps.switched_connection(self.connection, self.work), intermediate)
        fresh = caps.ensure_delete_capability(original, self.work)
        self.assertTrue(caps.is_verified_v2(fresh))
        self.assertEqual(caps.switched_connection(self.connection, self.work), Path(fresh.connection))
        self.assertEqual(self.ops, [False, True])
        self.prepare.assert_called_once()
        self.assertEqual(json.loads(intermediate.read_bytes()), doc)

    def test_once_only_reselect_uses_private_receipt_and_verifies_pin(self):
        previous = self.pin(old=True)
        original = self.connection.read_bytes()
        digest = sha256(original).hexdigest()
        handle = caps.ensure_delete_capability(previous, self.work)
        self.assertNotEqual(handle.connection, previous.connection)
        self.assertEqual(self.connection.read_bytes(), original)
        self.assertEqual(handle._session[3], caps.ENGINE_SHA256)
        self.assertEqual(handle.expected, previous.expected)
        self.assertEqual(self.ops, [False, True])
        # A concurrent preflight with the same original receipt reuses the transition.
        self.assertEqual(caps.ensure_delete_capability(previous, self.work).connection, handle.connection)
        self.prepare.assert_called_once()
        cmd = self.prepare.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--pid")+1], "214")
        self.assertIn("--no-download", cmd)
        self.assertNotIn("pwsh", cmd)
        with patch.object(auto_route, "_matches", return_value="f"*64):
            for configured in (True, False):
                b = self.binding if configured else replace(self.binding, hmi_options={})
                with patch.object(auto_route, "_prepare", return_value=self.connection):
                    active = auto_route._online_stu(b, self.project, self.work)
                self.assertEqual(active.hmi_options["connection"], handle.connection)
        row = {"context": {"source_pin": {"connection": digest, "cache": "pin"}}}
        caps.reconcile_pin(handle.binding, row, self.work)
        self.assertEqual(row["context"]["source_pin"], {
            "connection": sha256(Path(handle.connection).read_bytes()).hexdigest(), "cache": "pin"})
        row["context"]["source_pin"]["connection"] = digest
        Path(handle.connection).write_bytes(b"replaced")
        caps.reconcile_pin(handle.binding, row, self.work)
        self.assertEqual(row["context"]["source_pin"]["connection"], digest)

    def test_different_engine_digest_can_negotiate_identical_capability(self):
        doc = self.doc()
        doc["active_engine"]["sha256"] = "7" * 64
        self.connection.write_text(json.dumps(doc), encoding="utf-8")
        bridge = _Bridge.from_binding(self.binding, work_dir=self.root)
        bridge.pin(sha256(b"project").hexdigest())
        self.assertTrue(caps.is_verified_v2(caps.ensure_delete_capability(bridge, self.work)))
        self.prepare.assert_not_called()

    def test_capabilities_fail_closed(self):
        for problem in ("write", "feature", "wrong path", "scope", "not registered", "unexpected action", "changed"):
            self.failure = problem
            with self.subTest(problem=problem), self.assertRaises((ValueError, RuntimeError)):
                caps.ensure_delete_capability(self.pin(), self.work)
        self.prepare.assert_not_called()
        self.assertFalse(caps._CAPS)

    def test_hot_switch_requires_same_thread_and_never_repeats_after_error(self):
        bridge = self.pin(old=True)
        self.prepare.return_value["target"]["ui_thread"] += 1
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "禁止重放"):
                caps.ensure_delete_capability(bridge, self.work)
        self.prepare.assert_called_once()
        self.assertFalse(list(self.work.glob("*.json")))

    def test_timeout_never_replayed(self):
        self.prepare.side_effect = TimeoutError("unknown deployment")
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "禁止重放"):
                caps.ensure_delete_capability(self.pin(True), self.work)
        self.prepare.assert_called_once()

    def test_v1_receipt_cannot_satisfy_a_v2_handoff(self):
        self.prepare.return_value["active_engine"]["sha256"] = ("1" * 64)
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            caps.ensure_delete_capability(self.pin(True), self.work)
        self.assertFalse(caps._CAPS)
        self.assertEqual(self.ops, [False, False])  # Both the previous and replacement session were queried.
        self.prepare.assert_called_once()


class InstalledContract(TestCase):
    def test_selected_pointer_source_and_dll_must_match_without_peer_installations(self):
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        selected, other, bundle = home / "选择目录", home / "other", home / "next"
        folder = bundle / "engine/business/stu"
        for path in (selected / "scripts", other, folder):
            path.mkdir(parents=True)
        script = selected / "scripts/turnkey.py"
        script.write_bytes(b"# fixture only")
        dll = folder / "McgsStuBusinessEngine.dll"
        dll.write_bytes(b"fixture DLL")
        engine_sha = sha256(dll.read_bytes()).hexdigest()
        source = selected / "test.cs"
        source.write_bytes(b"// example")
        inputs = [("test.cs", sha256(source.read_bytes()).hexdigest())]
        source_sha = sha256(json.dumps(inputs, separators=(",", ":")).encode()).hexdigest()
        self.enterContext(patch.object(caps, "_skill_root", return_value=selected))
        metadata = dict(schema=1, release="next", bundle_root=str(bundle),
                        stu_engine_sha256=engine_sha, stu_engine_source_sha256=source_sha)
        (bundle / "bundle.json").write_bytes(json.dumps({"release": "next"}).encode())
        manifest = folder / "stu-engine-manifest.json"
        manifest.write_bytes(json.dumps(dict(family="stu", file=dll.name, sha256=engine_sha,
            sources=[dict(file=f, sha256=h) for f,h in inputs])).encode())
        pointer = selected / "turnkey-location.json"
        pointer.write_bytes(json.dumps(metadata).encode())
        self.assertEqual(caps._release(), (script, bundle))
        (other / "turnkey-location.json").write_bytes(b"unrelated")
        self.assertEqual(caps._release(), (script, bundle))
        for part in (dll, source, manifest, pointer):
            data = part.read_bytes()
            with self.subTest(part=part.name):
                part.write_bytes(b"corrupt")
                with self.assertRaisesRegex(ValueError, "删除包"):
                    caps._release()
                part.write_bytes(data)
                self.assertEqual(caps._release(), (script, bundle))

    def test_reject_wrong_stu_pointer(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "turnkey-location.json").write_text(json.dumps(
            dict(bundle_root=str(root), stu_engine_sha256="c"*64, stu_engine_source_sha256="b" * 64)))
        with patch.object(caps, "_skill_root", return_value=root), patch.object(Path, "home", return_value=root):
            with self.assertRaisesRegex(ValueError, "删除包"):
                caps._release()

    @skipUnless(native_enabled(), "需要显式启用已安装的 Stu 桥")
    def test_installed_delete_release_and_cli_flags_without_dispatch(self):
        skill = caps._skill_root()
        if not (skill / "turnkey-location.json").is_file():
            self.skipTest("缺少在线删除包指针")
        script, bundle = caps._release()
        command = caps._prepare_args(script, bundle, {"target": {"pid": 999,
                                    "editor": str(skill / "Never" / "McgsSetStu.exe")}})
        # Parse only the real parser declarations. Never invoke main or touch a live process.
        code = """
import ast, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parent))
import turnkey
tree = ast.parse(Path(sys.argv[1]).read_text(encoding='utf-8-sig'))
body = next(node for node in tree.body if getattr(node,'name',None)=='main').body
i = next(i for i,n in enumerate(body) if isinstance(n,ast.Assign) and
         isinstance(n.value,ast.Call) and getattr(n.value.func,'attr','')=='parse_args')
scope=vars(turnkey).copy()
exec(compile(ast.Module(body[:i],[]), sys.argv[1],'exec'),scope)
args=scope['parser'].parse_args(sys.argv[2:])
assert args.pid==999 and args.no_download and args.family=='stu' and args.command=='prepare-online'
"""
        subprocess.run([sys.executable,"-I","-B","-X","utf8","-c",code,*command[7:]], timeout=10, check=True,
                       creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
