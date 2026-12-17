"""A delayed Jet flush after data-edit, with no connection to an editor."""
from hashlib import sha256
from pathlib import Path
from struct import pack, pack_into
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from engine.adapters.hmi import stu_comment_proof as proof
from engine.core.hmi_reference_scanner import _Jet
from engine.adapters.hmi.jet_inventory import _tables
from engine.core.rollback import create_backup
from tests import test_comment_sync as comments
from tests.test_stu_equivalence import _image


def _record(name, ident, note, *, kind=1, unit=""):
    def text(value):
        raw = value.encode("utf-16le")
        return b"\xff\xfe\xff" + bytes([len(raw) // 2]) + raw
    return (text(name) + text(note) + text(unit) + pack("<9I", kind, *([0] * 8)) + text("")
            + bytes(28) + text("0") + pack("<9I", 0, 0, 0, ident, 1, 0, 0, 0, 0) + text("")
            + pack("<3I", 0, 2, 0))


def _stu(note="", *, name="Old", ident=2, other="保留", unit="", changed=None, compact=False):
    """A synthetic Jet catalog with a small native Stu 16.0 ObjData stream."""
    data = bytearray(_image(compact=compact, changed=changed))
    index = _tables(_Jet(bytes(data)))["System"]
    definition = bytearray(4096)
    definition[0] = 2
    pack_into("<I", definition, 16, 2)
    pack_into("<H", definition, 45, 2)
    pos = 113
    for col, (field, kind) in enumerate((("strName", 10), ("lbContext", 11))):
        offset = 63 + 25 * col
        definition[offset] = kind
        pack_into("<HH", definition, offset + 5, col, col)
        raw = field.encode("utf-16le")
        pack_into("<H", definition, pos, len(raw))
        definition[pos + 2:pos + 2 + len(raw)] = raw
        pos += 2 + len(raw)
    body = (pack("<I", 2) + _record(name, ident, note, unit=unit)
            + _record("余项", 14, other, kind=2))
    blob = pack("<fI", 16.0, len(body)) + body
    page = bytearray(4096)
    page[0] = 1
    pack_into("<I", page, 4, index)
    pack_into("<H", page, 12, 2)
    end = len(page)
    for slot, (key, payload) in enumerate((("ObjData", blob), ("MCGSVER", "McgsStu 3.5.3.9198 SP1\0".encode("utf-16le")))):
        key = key.encode("utf-16le")
        row = pack("<H", 2) + key + pack("<III", 0x80000000 | len(payload), 0, 0) + payload
        row += pack("<HHHHB", len(row), 2 + len(key), 2, 2, 3)
        page[end - len(row):end] = row
        end -= len(row)
        pack_into("<H", page, 14 + 2 * slot, end)
    data[index * 4096:(index + 2) * 4096] = definition + page
    return bytes(data)


class CommentProofTests(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory(dir=Path(__file__).parent))
        self.original = Path(folder, "备份.MCS")
        self.current = Path(folder, "当前.MCS")
        self.name = "设备0_PLC_Blocks_数据块_1_Static_2_1__int"
        self.original.write_bytes(_stu(name=self.name, ident=13))
        self.changes = {self.name: (13, 1, "", "测试注释_温度设定")}

    def check(self, *, changes=None, note="测试注释_温度设定", **kw):
        self.current.write_bytes(_stu(note, name=self.name, ident=13, compact=True, **kw))
        return proof.prove_comment_only(self.original, self.current,
                                        self.changes if changes is None else changes,
                                        original_sha256=sha256(self.original.read_bytes()).hexdigest(),
                                        current_sha256=sha256(self.current.read_bytes()).hexdigest())

    def test_exact_saved_note_and_repacked_container(self):
        self.assertTrue(self.check())
        self.assertTrue(self.check(changes={**self.changes, "余项": (14, 2, "保留", "")}, other=""))
        self.assertFalse(proof.prove_comment_only(self.original, self.current, self.changes,
                                                 current_sha256="0"*64))
        with patch.object(proof, "_sha256", return_value="0"*64):
            self.assertFalse(self.check())

    def test_never_claim_operator_edits_or_accept_incomplete_evidence(self):
        for fields in ({"note": "手改"}, {"other": "手改"}, {"unit": "℃"}, {"changed": "WndDevice"},
                       {"changed": "WndDevice"}, {"changes": {}}, {"changes": {self.name: (12, 1, "", "测试注释_温度设定")}},
                       {"changes": {self.name: (13, 2, "", "测试注释_温度设定")}},
                       {"changes": {self.name: (13, 1, "旧", "测试注释_温度设定")}},
                       {"changes": {self.name.lower(): (13, 1, "", "测试注释_温度设定")}}):
            with self.subTest(fields=fields):
                self.assertFalse(self.check(**fields))
        self.original.write_bytes(b"invalid")
        self.assertFalse(self.check())


class LateSaveTests(TestCase):
    def prepare(self, *, changed=None, tamper_backup=False):
        model = comments.TestWarmComments()
        self.addCleanup(model.doCleanups)
        model.setUp()
        f = model.f
        initial = _stu(model.old_note)
        f.project.write_bytes(initial)
        f.original = f.row["snapshot_sha256"] = sha256(initial).hexdigest()
        f.project.with_suffix(".MCS.bak").write_bytes(b"sidecar")
        model.backup = create_backup(f.project, f.root / "snapshots")

        def rpc(command, **kw):
            reply = model.rpc(command, **kw)
            if command == "data-edit":
                f.project.write_bytes(initial)  # save reported, on-disk bytes still stale
            elif command == "data-catalog" and "compile" in f.events and "project-save" not in f.events:
                f.project.write_bytes(_stu(model.new_note, compact=True, changed=changed))
                if tamper_backup:
                    Path(model.backup["bak_path"]).write_bytes(b"altered")
            return reply

        f.transport.side_effect = rpc
        return model

    def test_flush_during_post_f4_catalogue_no_retry(self):
        model = self.prepare()
        model.submit(model.edit)
        self.assertEqual([op for op in model.f.events if op in ("data-edit", "compile", "project-save")],
                         ["data-edit", "compile", "project-save"])

    def test_unapproved_change_is_not_a_delayed_flush(self):
        model = self.prepare(changed="WndDevice")
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            model.submit(model.edit)
        self.assertNotIn("project-save", model.f.events)

    def test_sidecar_backup_is_reauthenticated(self):
        model = self.prepare(tamper_backup=True)
        with self.assertRaisesRegex(RuntimeError, "禁止重放"):
            model.submit(model.edit)
        self.assertNotIn("project-save", model.f.events)
