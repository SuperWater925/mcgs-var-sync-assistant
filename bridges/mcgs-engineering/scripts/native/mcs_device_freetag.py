"""McgsStu WndDevice/1 (Inovance_EVOs_Ethernet_FreeTag) & ObjData 完整离线二进制编解码器。

纯字节级实现：不调用原厂 DLL/EXE，不访问数据库。
已通过黄金双样本（BEFORE 1210通道/1728对象 <-> AFTER 1264通道/1782对象）
100% 字节精确回环、正向重建（0字节差异）与逆向还原（0字节差异）验证。
"""
from __future__ import annotations

import copy
import re
import struct
import sys
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# 同目录纯字节归档模块（对象归档 / mcgs_native_zip）
_NATIVE_DIR = str(Path(__file__).resolve().parent)
if _NATIVE_DIR not in sys.path:
    sys.path.insert(0, _NATIVE_DIR)

import mcgs_native_zip as native_zip  # noqa: E402
import 对象归档 as obj_arch  # noqa: E402


class CodecError(ValueError):
    """二进制格式不匹配、未知结构或不变量校验失败时抛出。"""


# ============================================================================
# 1. MFC CArchive UTF-16LE / Narrow CString 与 UTF-8 定长串工具
# ============================================================================

@dataclass
class MfcString:
    """保留原始字节编码形式的 MFC CArchive CString。"""
    value: str
    original: bytes
    is_unicode: bool = True

    def encode(self) -> bytes:
        cur = BinaryCursor(self.original)
        if cur.read_mfc_string().value == self.value and cur.pos == len(self.original):
            return self.original
        return encode_mfc_string(self.value)

    @classmethod
    def new(cls, value: str) -> "MfcString":
        return cls(value=value, original=encode_mfc_string(value), is_unicode=True)


def encode_mfc_string(text: str) -> bytes:
    """编码为 McgsStu 原厂 Unicode CString（\\xff\\xfe\\xff + 长度 + UTF-16LE）。"""
    raw = text.encode("utf-16le", errors="surrogatepass")
    n = len(raw) // 2
    if n < 0xFF:
        length_bytes = bytes([n])
    elif n < 0xFFFF:
        length_bytes = b"\xff" + struct.pack("<H", n)
    else:
        length_bytes = b"\xff\xff\xff" + struct.pack("<I", n)
    return b"\xff\xfe\xff" + length_bytes + raw


class BinaryCursor:
    """严格边界检查的顺序二进制游标。"""

    def __init__(self, data: bytes, pos: int = 0) -> None:
        self.data = data
        self.pos = pos

    @property
    def remaining(self) -> int:
        return len(self.data) - self.pos

    def read(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.data):
            raise CodecError(f"二进制流越界: offset={self.pos}, need={n}, total={len(self.data)}")
        out = self.data[self.pos : self.pos + n]
        self.pos += n
        return out

    def u8(self) -> int:
        return self.read(1)[0]

    def u16(self) -> int:
        return struct.unpack("<H", self.read(2))[0]

    def u32(self) -> int:
        return struct.unpack("<I", self.read(4))[0]

    def i32(self) -> int:
        return struct.unpack("<i", self.read(4))[0]

    def f64(self) -> float:
        return struct.unpack("<d", self.read(8))[0]

    def read_utf8_len32(self) -> str:
        n = self.u32()
        raw = self.read(n)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CodecError(f"UTF-8 字符串解码失败: offset={self.pos - n}, len={n}: {exc}") from exc

    def read_mfc_string(self) -> MfcString:
        start = self.pos
        first = self.u8()
        is_unicode = False
        if first == 0xFF:
            word = self.u16()
            if word == 0xFFFE:
                is_unicode = True
                first2 = self.u8()
                word = self.u16() if first2 == 0xFF else first2
            length = self.u32() if word == 0xFFFF else word
        else:
            length = first
        byte_len = length * (2 if is_unicode else 1)
        if byte_len > self.remaining:
            raise CodecError(f"MFC CString 长度越界: offset={start}, chars={length}, unicode={is_unicode}")
        raw = self.read(byte_len)
        if is_unicode:
            text = raw.decode("utf-16le", errors="surrogatepass")
        else:
            text = raw.decode("gb18030", errors="strict")
        return MfcString(value=text, original=self.data[start : self.pos], is_unicode=is_unicode)


def pack_utf8_len32(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


# ============================================================================
# 2. IEC 61131-3 类型码映射与命名规范
# ============================================================================

@dataclass(frozen=True)
class IecTypeSpec:
    """Inovance_EVOs_Ethernet_FreeTag 驱动内部标量类型规格。"""
    iec_name: str       # 标准 IEC 名称（如 REAL / STRING(80) / WSTRING(10)）
    type_name: str      # 驱动类型表名（如 T_REAL / T_WSTRING10）
    tcode: int          # 驱动私有类型码 (0..18)
    byte_size: int      # 字节长度
    hmi_kind: int       # McgsStu 对象类型: 1=开关, 2=数值, 3=字符
    proven_level: str   # "golden_channel" | "builtin_table"


# 黄金样本 sub[2] 末尾固化的 15 个内置原始类型（严格按字母排序）
BUILTIN_PRIMITIVE_SPECS: tuple[IecTypeSpec, ...] = (
    IecTypeSpec("BOOL",  "BOOL",  0,  1, 1, "golden_channel"),
    IecTypeSpec("BYTE",  "BYTE",  15, 1, 2, "golden_channel"),
    IecTypeSpec("DINT",  "DINT",  5,  4, 2, "golden_channel"),
    IecTypeSpec("DWORD", "DWORD", 17, 4, 2, "golden_channel"),
    IecTypeSpec("INT",   "INT",   3,  2, 2, "golden_channel"),
    IecTypeSpec("LINT",  "LINT",  7,  8, 2, "builtin_table"),
    IecTypeSpec("LREAL", "LREAL", 10, 8, 2, "golden_channel"),
    IecTypeSpec("LWORD", "LWORD", 18, 8, 2, "builtin_table"),
    IecTypeSpec("REAL",  "REAL",  9,  4, 2, "golden_channel"),
    IecTypeSpec("SINT",  "SINT",  1,  1, 2, "builtin_table"),
    IecTypeSpec("UDINT", "UDINT", 6,  4, 2, "golden_channel"),
    IecTypeSpec("UINT",  "UINT",  4,  2, 2, "golden_channel"),
    IecTypeSpec("ULINT", "ULINT", 8,  8, 2, "builtin_table"),
    IecTypeSpec("USINT", "USINT", 2,  1, 2, "golden_channel"),
    IecTypeSpec("WORD",  "WORD",  16, 2, 2, "golden_channel"),
)

# 全部已验证 tcode -> HMI ObjData.kind 映射
TCODE_TO_HMI_KIND: dict[int, int] = {
    0: 1,   # BOOL -> 开关型
    1: 2,   # SINT -> 数值型
    2: 2,   # USINT -> 数值型
    3: 2,   # INT -> 数值型
    4: 2,   # UINT -> 数值型
    5: 2,   # DINT -> 数值型
    6: 2,   # UDINT / TIME / DATE_AND_TIME -> 数值型
    7: 2,   # LINT -> 数值型
    8: 2,   # ULINT -> 数值型
    9: 2,   # REAL -> 数值型
    10: 2,  # LREAL -> 数值型
    11: 3,  # STRING -> 字符型
    12: 3,  # WSTRING -> 字符型
    # 13, 14 未在样本与内置表出现，故意不盲猜映射
    15: 2,  # BYTE -> 数值型
    16: 2,  # WORD -> 数值型
    17: 2,  # DWORD -> 数值型
    18: 2,  # LWORD -> 数值型
}

# 标准简单类型表（XML T_* 名称规范）
_BASE_SIMPLE_TYPES: dict[str, IecTypeSpec] = {
    "BOOL":          IecTypeSpec("BOOL",          "T_BOOL",          0,  1,   1, "golden_channel"),
    "SINT":          IecTypeSpec("SINT",          "T_SINT",          1,  1,   2, "builtin_table"),
    "USINT":         IecTypeSpec("USINT",         "T_USINT",         2,  1,   2, "golden_channel"),
    "INT":           IecTypeSpec("INT",           "T_INT",           3,  2,   2, "golden_channel"),
    "UINT":          IecTypeSpec("UINT",          "T_UINT",          4,  2,   2, "golden_channel"),
    "DINT":          IecTypeSpec("DINT",          "T_DINT",          5,  4,   2, "golden_channel"),
    "UDINT":         IecTypeSpec("UDINT",         "T_UDINT",         6,  4,   2, "golden_channel"),
    "TIME":          IecTypeSpec("TIME",          "T_TIME",          6,  4,   2, "golden_channel"),
    "DATE_AND_TIME": IecTypeSpec("DATE_AND_TIME", "T_DATE_AND_TIME", 6,  4,   2, "golden_channel"),
    "DT":            IecTypeSpec("DATE_AND_TIME", "T_DATE_AND_TIME", 6,  4,   2, "golden_channel"),
    "LINT":          IecTypeSpec("LINT",          "T_LINT",          7,  8,   2, "builtin_table"),
    "ULINT":         IecTypeSpec("ULINT",         "T_ULINT",         8,  8,   2, "builtin_table"),
    "REAL":          IecTypeSpec("REAL",          "T_REAL",          9,  4,   2, "golden_channel"),
    "LREAL":         IecTypeSpec("LREAL",         "T_LREAL",         10, 8,   2, "golden_channel"),
    "STRING":        IecTypeSpec("STRING",        "T_STRING",        11, 81,  3, "golden_channel"),
    "WSTRING":       IecTypeSpec("WSTRING",       "T_WSTRING",       12, 162, 3, "golden_channel"),
    "BYTE":          IecTypeSpec("BYTE",          "T_BYTE",          15, 1,   2, "golden_channel"),
    "WORD":          IecTypeSpec("WORD",          "T_WORD",          16, 2,   2, "golden_channel"),
    "DWORD":         IecTypeSpec("DWORD",         "T_DWORD",         17, 4,   2, "golden_channel"),
    "LWORD":         IecTypeSpec("LWORD",         "T_LWORD",         18, 8,   2, "builtin_table"),
}

# CODESYS XML typeclass -> tcode 映射
XML_TYPECLASS_TO_TCODE: dict[str, int] = {
    "Bool": 0,
    "Sint": 1,
    "Usint": 2,
    "Int": 3,
    "Uint": 4,
    "Dint": 5,
    "Udint": 6,
    "Time": 6,
    "DateAndTime": 6,
    "Lint": 7,
    "Ulint": 8,
    "Real": 9,
    "Lreal": 10,
    "String": 11,
    "WString": 12,
    "Wstring": 12,
    "Byte": 15,
    "Word": 16,
    "Dword": 17,
    "Lword": 18,
}

# 通道访问权限映射（0=只读已在系统通道实证，2=读写已在1264通道实证，1=只写按McgsStu枚举推断）
ACCESS_STR_TO_RW_DIR: dict[str, int] = {
    "read": 0,
    "readonly": 0,
    "r": 0,
    "ro": 0,
    "write": 1,
    "writeonly": 1,
    "w": 1,
    "wo": 1,
    "readwrite": 2,
    "rw": 2,
    "public": 2,
}


def parse_access_rw(access: str | int | None) -> int:
    if access is None:
        return 2
    if isinstance(access, int):
        if access not in (0, 1, 2):
            raise CodecError(f"不支持的通道读写权限码: {access}")
        return access
    key = re.sub(r"[\s_\-]+", "", str(access).strip().lower())
    if key not in ACCESS_STR_TO_RW_DIR:
        raise CodecError(f"不支持的通道访问权限字符串: {access!r}")
    return ACCESS_STR_TO_RW_DIR[key]


def resolve_iec_type(iec_type: str, byte_size: int | None = None) -> IecTypeSpec:
    """将 IEC 61131-3 类型名或 CODESYS T_* 名称解析为驱动类型规格。"""
    raw = iec_type.strip()
    upper = raw.upper()

    # 兼容 T_BOOL / T_REAL / T_WSTRING10 / T_STRING40 等写法
    if upper.startswith("T_"):
        inner = upper[2:]
        if inner in _BASE_SIMPLE_TYPES:
            base = _BASE_SIMPLE_TYPES[inner]
            if byte_size is not None and byte_size != base.byte_size:
                return IecTypeSpec(base.iec_name, raw, base.tcode, byte_size, base.hmi_kind, base.proven_level)
            return base
        m_ws = re.fullmatch(r"WSTRING(\d+)", inner)
        if m_ws:
            n = int(m_ws.group(1))
            sz = byte_size if byte_size is not None else (n + 1) * 2
            return IecTypeSpec(f"WSTRING({n})", f"T_WSTRING{n}", 12, sz, 3, "golden_channel")
        m_s = re.fullmatch(r"STRING(\d+)", inner)
        if m_s:
            n = int(m_s.group(1))
            sz = byte_size if byte_size is not None else (n + 1)
            return IecTypeSpec(f"STRING({n})", f"T_STRING{n}", 11, sz, 3, "golden_channel")

    # 标准 IEC 写法：STRING(n) / STRING[n] / WSTRING(n) / WSTRING[n]
    m_ws2 = re.fullmatch(r"WSTRING\s*[\(\[]\s*(\d+)\s*[\)\]]", upper)
    if m_ws2:
        n = int(m_ws2.group(1))
        sz = byte_size if byte_size is not None else (n + 1) * 2
        tname = "T_WSTRING" if n == 80 else f"T_WSTRING{n}"
        return IecTypeSpec(f"WSTRING({n})", tname, 12, sz, 3, "golden_channel")

    m_s2 = re.fullmatch(r"STRING\s*[\(\[]\s*(\d+)\s*[\)\]]", upper)
    if m_s2:
        n = int(m_s2.group(1))
        sz = byte_size if byte_size is not None else (n + 1)
        tname = "T_STRING" if n == 80 else f"T_STRING{n}"
        return IecTypeSpec(f"STRING({n})", tname, 11, sz, 3, "golden_channel")

    if upper in _BASE_SIMPLE_TYPES:
        base = _BASE_SIMPLE_TYPES[upper]
        if byte_size is not None and byte_size != base.byte_size:
            return IecTypeSpec(base.iec_name, base.type_name, base.tcode, byte_size, base.hmi_kind, base.proven_level)
        return base

    raise CodecError(f"未实证或不支持的 IEC 数据类型: {iec_type!r}")


def default_hmi_name(dev_name: str, plc_tag: str) -> str:
    """原厂 FreeTag 默认对象命名规则（1264/1264 通道 100% 实证匹配）。"""
    return f"{dev_name}_" + re.sub(r"[.\[\]]", "_", plc_tag)


# ============================================================================
# 3. 驱动私有块 TLV 容器 (magic=40000) 与 FreeTag 类型树 (id=3)
# ============================================================================

@dataclass
class TlvEntry:
    entry_id: int
    payload: bytes


@dataclass
class TlvContainer:
    """McgsStu 驱动通用定长目录 TLV 容器（magic=40000）。

    结构:
      [0..20]:  <5I = (magic=40000, total_size, reserved=0, count, dir_offset)
      [20..dir_offset]: 各 entry 原始字节连续拼接
      [dir_offset..total_size]: count * <3I = (entry_id, offset, size)
    """
    magic: int
    reserved: int
    entries: list[TlvEntry]

    @classmethod
    def parse(cls, data: bytes) -> "TlvContainer":
        if len(data) < 20:
            raise CodecError(f"TLV 容器过短: {len(data)}")
        magic, total_size, reserved, count, dir_off = struct.unpack("<5I", data[:20])
        if magic != 40000:
            raise CodecError(f"未知 TLV 容器魔数: {magic} (期望 40000)")
        if total_size != len(data):
            raise CodecError(f"TLV 总长度不符: header={total_size}, actual={len(data)}")
        if dir_off < 20 or dir_off + count * 12 != total_size:
            raise CodecError(f"TLV 目录偏移不合法: dir_off={dir_off}, count={count}, total={total_size}")
        entries: list[TlvEntry] = []
        expected_off = 20
        for i in range(count):
            eid, off, sz = struct.unpack("<3I", data[dir_off + i * 12 : dir_off + (i + 1) * 12])
            if off != expected_off or off + sz > dir_off:
                raise CodecError(f"TLV 条目#{i} (id={eid}) 布局不连续或越界: off={off}, expected={expected_off}, sz={sz}")
            entries.append(TlvEntry(entry_id=eid, payload=data[off : off + sz]))
            expected_off += sz
        if expected_off != dir_off:
            raise CodecError(f"TLV 载荷与目录之间存在未解析间隙: {expected_off} != {dir_off}")
        return cls(magic=magic, reserved=reserved, entries=entries)

    def encode(self) -> bytes:
        chunks: list[bytes] = []
        directory: list[bytes] = []
        offset = 20
        for ent in self.entries:
            sz = len(ent.payload)
            chunks.append(ent.payload)
            directory.append(struct.pack("<3I", ent.entry_id, offset, sz))
            offset += sz
        dir_off = offset
        total_size = dir_off + len(self.entries) * 12
        header = struct.pack("<5I", self.magic, total_size, self.reserved, len(self.entries), dir_off)
        return header + b"".join(chunks) + b"".join(directory)

    def get(self, entry_id: int) -> TlvEntry:
        for ent in self.entries:
            if ent.entry_id == entry_id:
                return ent
        raise CodecError(f"TLV 容器缺少 entry_id={entry_id}")

    def set_payload(self, entry_id: int, payload: bytes) -> None:
        self.get(entry_id).payload = payload


@dataclass
class StructFieldDef:
    name: str
    type_name: str
    unk1: int = 0
    unk2: int = 0


@dataclass
class FreeTagTypeDef:
    """sub[2] (id=3) 中的单个类型节点：kind=0(Simple), 1(Array), 2(Struct)。"""
    kind: int           # 0=Simple, 1=Array, 2=Struct
    tcode: int          # 0..18 for Simple, 19 for Array, 20 for Struct
    name: str
    flag_a: int = 0     # 实证全为 0
    byte_size: int = 0  # 字节长度
    rw: int = 2         # 实证全为 2 (ReadWrite)
    # kind == 1 (Array)
    elem_type: str = ""
    dims: list[tuple[int, int]] = field(default_factory=list)
    # kind == 2 (Struct)
    fields: list[StructFieldDef] = field(default_factory=list)

    def encode(self) -> bytes:
        parts = [
            struct.pack("<BI", self.kind, self.tcode),
            pack_utf8_len32(self.name),
            struct.pack("<3I", self.flag_a, self.byte_size, self.rw),
        ]
        if self.kind == 0:
            pass
        elif self.kind == 1:
            parts.append(pack_utf8_len32(self.elem_type))
            parts.append(struct.pack("<I", len(self.dims)))
            for lo, hi in self.dims:
                parts.append(struct.pack("<2i", lo, hi))
        elif self.kind == 2:
            parts.append(struct.pack("<I", len(self.fields)))
            for f in self.fields:
                parts.append(pack_utf8_len32(f.name))
                parts.append(pack_utf8_len32(f.type_name))
                parts.append(struct.pack("<2I", f.unk1, f.unk2))
        else:
            raise CodecError(f"不支持的类型 kind={self.kind}")
        return b"".join(parts)


@dataclass
class FlattenedTag:
    plc_tag: str
    type_name: str
    tcode: int
    hmi_kind: int
    is_array_elem: int
    rw: int


@dataclass
class FreeTagTypeTree:
    """Inovance_EVOs_Ethernet_FreeTag 驱动私有符号与类型树（内层 TLV id=3）。"""
    root_name: str
    types: list[FreeTagTypeDef]

    @classmethod
    def parse(cls, data: bytes) -> "FreeTagTypeTree":
        cur = BinaryCursor(data)
        root_name = cur.read_utf8_len32()
        count = cur.u32()
        types: list[FreeTagTypeDef] = []
        for idx in range(count):
            kind = cur.u8()
            tcode = cur.u32()
            name = cur.read_utf8_len32()
            flag_a, byte_size, rw = cur.u32(), cur.u32(), cur.u32()
            if kind == 0:
                types.append(FreeTagTypeDef(kind=0, tcode=tcode, name=name, flag_a=flag_a, byte_size=byte_size, rw=rw))
            elif kind == 1:
                if tcode != 19:
                    raise CodecError(f"数组类型#{idx} ({name}) tcode={tcode} != 19")
                elem_type = cur.read_utf8_len32()
                dim_cnt = cur.u32()
                dims = [(cur.i32(), cur.i32()) for _ in range(dim_cnt)]
                types.append(FreeTagTypeDef(
                    kind=1, tcode=tcode, name=name, flag_a=flag_a, byte_size=byte_size, rw=rw,
                    elem_type=elem_type, dims=dims,
                ))
            elif kind == 2:
                if tcode != 20:
                    raise CodecError(f"结构体类型#{idx} ({name}) tcode={tcode} != 20")
                field_cnt = cur.u32()
                fields = [
                    StructFieldDef(
                        name=cur.read_utf8_len32(),
                        type_name=cur.read_utf8_len32(),
                        unk1=cur.u32(),
                        unk2=cur.u32(),
                    )
                    for _ in range(field_cnt)
                ]
                types.append(FreeTagTypeDef(
                    kind=2, tcode=tcode, name=name, flag_a=flag_a, byte_size=byte_size, rw=rw,
                    fields=fields,
                ))
            else:
                raise CodecError(f"未知类型树节点 kind={kind} at idx={idx}, pos={cur.pos}")
        if cur.remaining != 0:
            raise CodecError(f"FreeTagTypeTree 尾部存在未解析字节: {cur.remaining}")
        return cls(root_name=root_name, types=types)

    def encode(self) -> bytes:
        parts = [pack_utf8_len32(self.root_name), struct.pack("<I", len(self.types))]
        for t in self.types:
            parts.append(t.encode())
        return b"".join(parts)

    def by_name(self) -> dict[str, FreeTagTypeDef]:
        mapping: dict[str, FreeTagTypeDef] = {}
        for t in self.types:
            if t.name in mapping:
                raise CodecError(f"FreeTagTypeTree 存在重复类型名: {t.name}")
            mapping[t.name] = t
        return mapping

    def flatten(self) -> list[FlattenedTag]:
        """按原厂前序 DFS 展开 MCGS_ROOT，精确生成有序 FreeTag 叶子通道列表。"""
        table = self.by_name()
        if self.root_name not in table:
            raise CodecError(f"FreeTagTypeTree 缺少根节点定义: {self.root_name}")
        out: list[FlattenedTag] = []

        def walk_array(elem_type: str, dims: list[tuple[int, int]], prefix: str) -> None:
            lo, hi = dims[0]
            rest = dims[1:]
            for idx in range(lo, hi + 1):
                if rest:
                    walk_array(elem_type, rest, f"{prefix}[{idx}]")
                else:
                    walk(elem_type, f"{prefix}[{idx}]", True)

        def walk(type_name: str, prefix: str, in_array: bool) -> None:
            if type_name not in table:
                raise CodecError(f"类型树引用未定义类型: {type_name} (path={prefix})")
            t = table[type_name]
            if t.kind == 0:
                if t.tcode not in TCODE_TO_HMI_KIND:
                    raise CodecError(f"类型 {type_name} 的 tcode={t.tcode} 尚未实证 HMI 映射")
                out.append(FlattenedTag(
                    plc_tag=prefix,
                    type_name=t.name,
                    tcode=t.tcode,
                    hmi_kind=TCODE_TO_HMI_KIND[t.tcode],
                    is_array_elem=1 if in_array else 0,
                    rw=t.rw,
                ))
            elif t.kind == 1:
                if not t.dims:
                    raise CodecError(f"数组类型 {type_name} 维度为空")
                walk_array(t.elem_type, t.dims, prefix)
            elif t.kind == 2:
                for f in t.fields:
                    next_prefix = f"{prefix}.{f.name}" if prefix else f.name
                    walk(f.type_name, next_prefix, in_array)
            else:
                raise CodecError(f"未知类型 kind={t.kind}")

        walk(self.root_name, "", False)
        return out

    def canonicalize_postorder(self) -> None:
        """按原厂实证算法重排类型表：从 MCGS_ROOT 后序 DFS + 末尾 15 个内置原始类型。

        同时自动裁剪不再被根节点引用的孤立非内置类型。
        """
        table = self.by_name()
        visited: set[str] = set()
        ordered: list[FreeTagTypeDef] = []

        def dfs(name: str) -> None:
            if name in visited:
                return
            if name not in table:
                raise CodecError(f"后序重排缺少类型定义: {name}")
            visited.add(name)
            t = table[name]
            if t.kind == 1:
                dfs(t.elem_type)
            elif t.kind == 2:
                for f in t.fields:
                    dfs(f.type_name)
            ordered.append(t)

        dfs(self.root_name)

        for spec in BUILTIN_PRIMITIVE_SPECS:
            if spec.type_name not in visited:
                if spec.type_name in table:
                    ordered.append(table[spec.type_name])
                else:
                    ordered.append(FreeTagTypeDef(
                        kind=0,
                        tcode=spec.tcode,
                        name=spec.type_name,
                        flag_a=0,
                        byte_size=spec.byte_size,
                        rw=2,
                    ))
                visited.add(spec.type_name)

        self.types = ordered

    def recompute_container_sizes(self, extra_struct_names: set[str] | None = None) -> None:
        """重算逻辑容器节点（GVL / Application / MCGS_ROOT 及指定结构体）的 byte_size。

        注意：PLC UDT 结构体（T_St_* 等）保留原厂对齐后字节数，不盲目覆盖。
        """
        table = self.by_name()
        root = table.get(self.root_name)
        if root is None or root.kind != 2:
            raise CodecError(f"根节点 {self.root_name} 非结构体")
        targets: set[str] = set(extra_struct_names or ())
        targets.add(self.root_name)
        for app_f in root.fields:
            app_node = table.get(app_f.type_name)
            if app_node and app_node.kind == 2:
                targets.add(app_node.name)
                for gvl_f in app_node.fields:
                    gvl_node = table.get(gvl_f.type_name)
                    if gvl_node and gvl_node.kind == 2:
                        targets.add(gvl_node.name)

        computed: set[str] = set()

        def calc(name: str) -> int:
            t = table[name]
            if name in computed or name not in targets:
                return t.byte_size
            if t.kind == 2:
                total = 0
                for f in t.fields:
                    total += calc(f.type_name)
                t.byte_size = total
            computed.add(name)
            return t.byte_size

        calc(self.root_name)

    def ensure_simple_type(self, spec: IecTypeSpec) -> str:
        table = self.by_name()
        if spec.type_name in table:
            existing = table[spec.type_name]
            if existing.kind != 0 or existing.tcode != spec.tcode or existing.byte_size != spec.byte_size:
                raise CodecError(
                    f"简单类型定义冲突 {spec.type_name}: existing=(kind={existing.kind}, tcode={existing.tcode}, sz={existing.byte_size}) "
                    f"vs new=(0, {spec.tcode}, {spec.byte_size})"
                )
            return spec.type_name
        self.types.append(FreeTagTypeDef(
            kind=0,
            tcode=spec.tcode,
            name=spec.type_name,
            flag_a=0,
            byte_size=spec.byte_size,
            rw=2,
        ))
        return spec.type_name

    def add_scalar_tag(self, plc_tag: str, iec_type: str, byte_size: int | None = None) -> IecTypeSpec:
        """向类型树增量添加一个三段式（Application.<GVL>.<Var>）或多段标量 FreeTag。"""
        if "[" in plc_tag or "]" in plc_tag:
            raise CodecError(
                f"增量添加数组成员 {plc_tag!r} 需要完整数组维度/类型定义，请通过 CODESYS <Symbolconfiguration> XML 或类型定义表导入"
            )
        parts = plc_tag.split(".")
        if len(parts) < 3:
            raise CodecError(f"PLC 标签路径段数不足（期望至少 Application.<GVL>.<Var>）: {plc_tag!r}")
        spec = resolve_iec_type(iec_type, byte_size=byte_size)
        self.ensure_simple_type(spec)
        table = self.by_name()

        # 逐层定位或创建容器结构体（Application -> GVL -> 子结构）
        parent = table[self.root_name]
        touched_structs: set[str] = {self.root_name}
        for depth, seg in enumerate(parts[:-1]):
            existing_field = next((f for f in parent.fields if f.name == seg), None)
            if existing_field is None:
                # 新建容器结构体（如新 GVL）
                struct_type_name = seg if depth <= 1 else f"T_AUTO_{'_'.join(parts[1:depth+1])}"
                if struct_type_name not in table:
                    new_struct = FreeTagTypeDef(kind=2, tcode=20, name=struct_type_name, flag_a=0, byte_size=0, rw=2)
                    self.types.append(new_struct)
                    table[struct_type_name] = new_struct
                parent.fields.append(StructFieldDef(name=seg, type_name=struct_type_name, unk1=0, unk2=0))
                parent = table[struct_type_name]
            else:
                next_node = table[existing_field.type_name]
                if next_node.kind != 2:
                    raise CodecError(f"路径中间节点 {seg!r} 不是结构体（kind={next_node.kind}）: {plc_tag}")
                parent = next_node
            touched_structs.add(parent.name)

        leaf_name = parts[-1]
        if any(f.name == leaf_name for f in parent.fields):
            raise CodecError(f"类型树中已存在字段 {plc_tag!r}")
        parent.fields.append(StructFieldDef(name=leaf_name, type_name=spec.type_name, unk1=0, unk2=0))

        self.recompute_container_sizes(extra_struct_names=touched_structs)
        self.canonicalize_postorder()
        return spec

    def remove_scalar_tags(self, plc_tags: set[str]) -> int:
        """从类型树中移除指定标量标签；若某 GVL/子容器被删空则一并从父结构体移除。"""
        table = self.by_name()
        removed = 0
        touched_structs: set[str] = {self.root_name}

        for tag in plc_tags:
            if "[" in tag or "]" in tag:
                raise CodecError(f"不支持按单元素删除数组成员: {tag!r}")
            parts = tag.split(".")
            if len(parts) < 3:
                raise CodecError(f"非法标签路径: {tag!r}")
            chain: list[tuple[FreeTagTypeDef, str]] = []
            cur = table[self.root_name]
            found = True
            for seg in parts[:-1]:
                fld = next((f for f in cur.fields if f.name == seg), None)
                if fld is None:
                    found = False
                    break
                chain.append((cur, seg))
                cur = table[fld.type_name]
                if cur.kind != 2:
                    raise CodecError(f"路径中间节点非结构体: {tag!r}")
            if not found:
                continue
            leaf = parts[-1]
            before_n = len(cur.fields)
            cur.fields = [f for f in cur.fields if f.name != leaf]
            if len(cur.fields) == before_n:
                continue
            removed += 1
            touched_structs.add(cur.name)

            # 自底向上清理空容器（不删除 Application 与 MCGS_ROOT）
            child_node = cur
            for parent_node, seg_name in reversed(chain):
                touched_structs.add(parent_node.name)
                if len(child_node.fields) == 0 and parent_node.name != self.root_name:
                    parent_node.fields = [f for f in parent_node.fields if f.name != seg_name]
                    child_node = parent_node
                else:
                    break

        self.recompute_container_sizes(extra_struct_names=touched_structs)
        self.canonicalize_postorder()
        return removed


# ============================================================================
# 4. WndDevice/1/lbObjects 完整结构模型
# ============================================================================

@dataclass
class DeviceChannel:
    """CDeviceDllTag 通道表记录（4 个 MFC CString + 26 字节定长尾）。

    26 字节定长尾布局 (`<I I i I B i I B`):
      +00 (u32): obj_id        绑定实时数据库对象 ID（刚导入未 F4 编译为 0，编译后为 ObjData.id）
      +04 (u32): obj_kind      数据对象类型（1=开关, 2=数值, 3=字符）
      +08 (i32): bound_flag    句柄解析状态（刚导入未编译为 0，编译后为 -1 / 0xffffffff）
      +12 (u32): enable_flag   通道使能/连接标志（实证恒为 1）
      +16 (u8) : pad_u8        保留字节（实证恒为 0）
      +17 (i32): ch_index      通道序号（系统通道通讯状态为 -2，数据通道严格为 0..N-1）
      +21 (u32): rw_dir        读写权限（0=只读, 1=只写, 2=读写）
      +25 (u8) : is_array_elem 数组成员标记（1=位于数组维度下/含 '['，0=普通标量或纯结构体成员）
    """
    plc_tag: MfcString
    hmi_name: MfcString
    reserved_s3: MfcString
    reserved_s4: MfcString
    obj_id: int
    obj_kind: int
    bound_flag: int
    enable_flag: int
    pad_u8: int
    ch_index: int
    rw_dir: int
    is_array_elem: int

    @classmethod
    def parse(cls, cur: BinaryCursor) -> "DeviceChannel":
        s1 = cur.read_mfc_string()
        s2 = cur.read_mfc_string()
        s3 = cur.read_mfc_string()
        s4 = cur.read_mfc_string()
        raw_tail = cur.read(26)
        obj_id, obj_kind, bound_flag, enable_flag, pad_u8, ch_index, rw_dir, is_arr = struct.unpack(
            "<I I i I B i I B", raw_tail
        )
        return cls(
            plc_tag=s1,
            hmi_name=s2,
            reserved_s3=s3,
            reserved_s4=s4,
            obj_id=obj_id,
            obj_kind=obj_kind,
            bound_flag=bound_flag,
            enable_flag=enable_flag,
            pad_u8=pad_u8,
            ch_index=ch_index,
            rw_dir=rw_dir,
            is_array_elem=is_arr,
        )

    def encode(self) -> bytes:
        return b"".join([
            self.plc_tag.encode(),
            self.hmi_name.encode(),
            self.reserved_s3.encode(),
            self.reserved_s4.encode(),
            struct.pack(
                "<I I i I B i I B",
                self.obj_id,
                self.obj_kind,
                self.bound_flag,
                self.enable_flag,
                self.pad_u8,
                self.ch_index,
                self.rw_dir,
                self.is_array_elem,
            ),
        ])


@dataclass
class TcpipParentTail:
    """父设备 CDevHalTcpip 尾部网络参数块（78 字节）。"""
    proto_u32: int
    reserved_pre_u32: int
    local_ip: MfcString
    remote_ip: MfcString
    local_port: int
    remote_port: int
    net_flag: int
    reserved_end_u32: int

    @classmethod
    def parse(cls, cur: BinaryCursor) -> "TcpipParentTail":
        proto_u32 = cur.u32()
        reserved_pre_u32 = cur.u32()
        local_ip = cur.read_mfc_string()
        remote_ip = cur.read_mfc_string()
        local_port, remote_port, net_flag, reserved_end_u32 = struct.unpack("<4I", cur.read(16))
        return cls(
            proto_u32=proto_u32,
            reserved_pre_u32=reserved_pre_u32,
            local_ip=local_ip,
            remote_ip=remote_ip,
            local_port=local_port,
            remote_port=remote_port,
            net_flag=net_flag,
            reserved_end_u32=reserved_end_u32,
        )

    def encode(self) -> bytes:
        return b"".join([
            struct.pack("<2I", self.proto_u32, self.reserved_pre_u32),
            self.local_ip.encode(),
            self.remote_ip.encode(),
            struct.pack("<4I", self.local_port, self.remote_port, self.net_flag, self.reserved_end_u32),
        ])


@dataclass
class WndDeviceArchive:
    """McgsStu WndDevice/1/lbObjects 完整原生归档（单 CDevHalTcpip + 单 CDeviceDllTag FreeTag 驱动）。"""
    header_version_u32: int          # 4
    header_flag_u8: int              # 0
    header_magic_f64: float          # 12345.6
    doc_version: MfcString           # "MCGS-SET DOCUMENT;VERSION 01.00"
    parent_count_u16: int            # 1
    parent_class_schema: int         # 0
    parent_class_name: bytes         # b"CDevHalTcpip"
    parent_name: MfcString           # "通用父设备_以太网0"
    parent_type: MfcString           # "通用父设备_以太网"
    parent_mid_bytes: bytes          # 18 字节: <4I H = (1, 0, 4, 0, 0)
    child_count_u16: int             # 1
    child_class_schema: int          # 0
    child_class_name: bytes          # b"CDeviceDllTag"
    dev_name: MfcString              # "设备0"
    driver_name: MfcString           # "Inovance_EVOs_Ethernet_FreeTag"
    dev_mid_bytes: bytes             # 20 字节: <5I = (1, 1, 4, 0, 0)
    ui_path: MfcString               # "c:\\mcgsstu\\...\\inovance_evos_ethernet_freetag.ui"
    poll_interval_ms: int            # 100
    dev_init_flag: int               # 1
    dev_pad_u8: int                  # 0
    dev_param_u32: int               # 30000
    system_channel: DeviceChannel    # "通讯状态" -> "设备0_通讯状态"
    channels: list[DeviceChannel]
    outer_tlv: TlvContainer          # 外层驱动私有 TLV 容器 (id=1, id=99, id=65535)
    inner_tlv: TlvContainer          # 内层驱动私有 TLV 容器 (id=1..7, id=3 为 FreeTagTypeTree)
    type_tree: FreeTagTypeTree
    parent_tail: TcpipParentTail

    @classmethod
    def parse(cls, data: bytes) -> "WndDeviceArchive":
        if data.startswith(native_zip.MARKER):
            raise CodecError("WndDevice/1/lbObjects 预期为未压缩原厂流，收到 MCGSZIPE 封装")
        cur = BinaryCursor(data)
        header_version_u32 = cur.u32()
        header_flag_u8 = cur.u8()
        header_magic_f64 = cur.f64()
        doc_version = cur.read_mfc_string()
        if not doc_version.value.startswith("MCGS-SET DOCUMENT;VERSION"):
            raise CodecError(f"未知 WndDevice 文档头: {doc_version.value!r}")

        parent_count_u16 = cur.u16()
        if parent_count_u16 != 1:
            raise CodecError(f"当前编解码器仅支持单父设备（实测={parent_count_u16}），拒绝猜测多父设备布局")
        tag1 = cur.u16()
        if tag1 != 0xFFFF:
            raise CodecError(f"期望 MFC 新类标记 0xFFFF，实际 0x{tag1:04x}")
        parent_class_schema = cur.u16()
        pclen = cur.u16()
        parent_class_name = cur.read(pclen)
        if parent_class_name != b"CDevHalTcpip":
            raise CodecError(f"不支持的父设备类: {parent_class_name!r}")

        parent_name = cur.read_mfc_string()
        parent_type = cur.read_mfc_string()
        parent_mid_bytes = cur.read(18)

        child_count_u16 = cur.u16()
        if child_count_u16 != 1:
            raise CodecError(f"当前编解码器仅支持单子设备（实测={child_count_u16}），拒绝猜测多子设备布局")
        tag2 = cur.u16()
        if tag2 != 0xFFFF:
            raise CodecError(f"期望子设备 MFC 新类标记 0xFFFF，实际 0x{tag2:04x}")
        child_class_schema = cur.u16()
        cclen = cur.u16()
        child_class_name = cur.read(cclen)
        if child_class_name != b"CDeviceDllTag":
            raise CodecError(f"不支持的子设备类: {child_class_name!r}")

        dev_name = cur.read_mfc_string()
        driver_name = cur.read_mfc_string()
        if driver_name.value != "Inovance_EVOs_Ethernet_FreeTag":
            raise CodecError(f"非 Inovance_EVOs_Ethernet_FreeTag 驱动: {driver_name.value!r}")
        dev_mid_bytes = cur.read(20)
        ui_path = cur.read_mfc_string()
        poll_interval_ms, dev_init_flag, dev_pad_u8, dev_param_u32 = struct.unpack("<I I B I", cur.read(13))
        system_channel = DeviceChannel.parse(cur)

        ch_count = cur.u32()
        channels = [DeviceChannel.parse(cur) for _ in range(ch_count)]

        drv_blob_len = cur.u32()
        drv_blob = cur.read(drv_blob_len)
        outer_tlv = TlvContainer.parse(drv_blob)
        inner_tlv = TlvContainer.parse(outer_tlv.get(0xFFFF).payload)
        type_tree = FreeTagTypeTree.parse(inner_tlv.get(3).payload)

        # 校验内层 id=5 zlib 块及 id=6/id=7 长度一致性
        z_raw = inner_tlv.get(5).payload
        z_plain = zlib.decompress(z_raw)
        uncomp_len, _ = struct.unpack("<2I", inner_tlv.get(6).payload)
        comp_len, _ = struct.unpack("<2I", inner_tlv.get(7).payload)
        if uncomp_len != len(z_plain) or comp_len != len(z_raw):
            raise CodecError(f"内层 TLV id=5/6/7 zlib 长度不一致: ({uncomp_len},{comp_len}) vs ({len(z_plain)},{len(z_raw)})")

        parent_tail = TcpipParentTail.parse(cur)
        if cur.remaining != 0:
            raise CodecError(f"WndDevice/1/lbObjects 尾部存在 {cur.remaining} 字节未解析数据")

        return cls(
            header_version_u32=header_version_u32,
            header_flag_u8=header_flag_u8,
            header_magic_f64=header_magic_f64,
            doc_version=doc_version,
            parent_count_u16=parent_count_u16,
            parent_class_schema=parent_class_schema,
            parent_class_name=parent_class_name,
            parent_name=parent_name,
            parent_type=parent_type,
            parent_mid_bytes=parent_mid_bytes,
            child_count_u16=child_count_u16,
            child_class_schema=child_class_schema,
            child_class_name=child_class_name,
            dev_name=dev_name,
            driver_name=driver_name,
            dev_mid_bytes=dev_mid_bytes,
            ui_path=ui_path,
            poll_interval_ms=poll_interval_ms,
            dev_init_flag=dev_init_flag,
            dev_pad_u8=dev_pad_u8,
            dev_param_u32=dev_param_u32,
            system_channel=system_channel,
            channels=channels,
            outer_tlv=outer_tlv,
            inner_tlv=inner_tlv,
            type_tree=type_tree,
            parent_tail=parent_tail,
        )

    def encode(self) -> bytes:
        # 同步重建内层 id=3 -> 内层容器 -> 外层 id=0xFFFF -> 外层容器
        inner_copy = copy.deepcopy(self.inner_tlv)
        inner_copy.set_payload(3, self.type_tree.encode())
        outer_copy = copy.deepcopy(self.outer_tlv)
        outer_copy.set_payload(0xFFFF, inner_copy.encode())
        drv_blob = outer_copy.encode()

        parts = [
            struct.pack("<I B d", self.header_version_u32, self.header_flag_u8, self.header_magic_f64),
            self.doc_version.encode(),
            struct.pack("<H H H H", self.parent_count_u16, 0xFFFF, self.parent_class_schema, len(self.parent_class_name)),
            self.parent_class_name,
            self.parent_name.encode(),
            self.parent_type.encode(),
            self.parent_mid_bytes,
            struct.pack("<H H H H", self.child_count_u16, 0xFFFF, self.child_class_schema, len(self.child_class_name)),
            self.child_class_name,
            self.dev_name.encode(),
            self.driver_name.encode(),
            self.dev_mid_bytes,
            self.ui_path.encode(),
            struct.pack("<I I B I", self.poll_interval_ms, self.dev_init_flag, self.dev_pad_u8, self.dev_param_u32),
            self.system_channel.encode(),
            struct.pack("<I", len(self.channels)),
            b"".join(ch.encode() for ch in self.channels),
            struct.pack("<I", len(drv_blob)),
            drv_blob,
            self.parent_tail.encode(),
        ]
        return b"".join(parts)

    def rebuild_channels_from_tree(
        self,
        hmi_name_overrides: dict[str, str] | None = None,
        access_overrides: dict[str, int] | None = None,
        new_obj_ids: dict[str, int] | None = None,
        bind_mode: str = "native-import",
    ) -> list[DeviceChannel]:
        """根据当前 type_tree 前序 DFS 重建完整通道表，同时精确保留既有通道的全部属性。

        参数:
          - bind_mode="native-import"（默认，与原厂实测 100% 字节一致）：新增通道写入 obj_id=0, bound_flag=0。
          - bind_mode="prebound"：新增通道直接写入分配的 obj_id 与 bound_flag=-1。
        """
        if bind_mode not in ("native-import", "prebound"):
            raise CodecError(f"未知 bind_mode: {bind_mode!r}")
        existing_by_tag = {ch.plc_tag.value: ch for ch in self.channels}
        flat = self.type_tree.flatten()
        hmi_overrides = hmi_name_overrides or {}
        rw_overrides = access_overrides or {}
        id_map = new_obj_ids or {}

        rebuilt: list[DeviceChannel] = []
        newly_created: list[DeviceChannel] = []
        for idx, item in enumerate(flat):
            old = existing_by_tag.get(item.plc_tag)
            if old is not None:
                ch = copy.deepcopy(old)
                ch.ch_index = idx
                ch.obj_kind = item.hmi_kind
                ch.is_array_elem = item.is_array_elem
                rebuilt.append(ch)
            else:
                hmi_name = hmi_overrides.get(item.plc_tag) or default_hmi_name(self.dev_name.value, item.plc_tag)
                rw_dir = rw_overrides.get(item.plc_tag, item.rw)
                if bind_mode == "prebound":
                    if hmi_name not in id_map:
                        raise CodecError(f"prebound 模式缺少对象 ID: {hmi_name}")
                    oid, bflag = id_map[hmi_name], -1
                else:
                    oid, bflag = 0, 0
                ch = DeviceChannel(
                    plc_tag=MfcString.new(item.plc_tag),
                    hmi_name=MfcString.new(hmi_name),
                    reserved_s3=MfcString.new(""),
                    reserved_s4=MfcString.new(""),
                    obj_id=oid,
                    obj_kind=item.hmi_kind,
                    bound_flag=bflag,
                    enable_flag=1,
                    pad_u8=0,
                    ch_index=idx,
                    rw_dir=rw_dir,
                    is_array_elem=item.is_array_elem,
                )
                rebuilt.append(ch)
                newly_created.append(ch)
        self.channels = rebuilt
        return newly_created

    def validate(self, objdata_objects: list[Any] | None = None) -> dict[str, Any]:
        """校验 WndDevice 内部全部结构不变量（可选联动校验 ObjData 绑定一致性）。"""
        flat = self.type_tree.flatten()
        if len(flat) != len(self.channels):
            raise CodecError(f"通道数 ({len(self.channels)}) 与驱动类型树展开数 ({len(flat)}) 不一致")
        seen_tags: set[str] = set()
        seen_hmi: set[str] = set()
        unbound_count = 0
        for idx, (ch, item) in enumerate(zip(self.channels, flat)):
            if ch.ch_index != idx:
                raise CodecError(f"通道#{idx} 序号不连续: ch_index={ch.ch_index}")
            if ch.plc_tag.value != item.plc_tag:
                raise CodecError(f"通道#{idx} 标签名与类型树不一致: {ch.plc_tag.value!r} != {item.plc_tag!r}")
            if ch.obj_kind != item.hmi_kind:
                raise CodecError(f"通道#{idx} ({ch.plc_tag.value}) 类型码不一致: {ch.obj_kind} != {item.hmi_kind}")
            if ch.is_array_elem != item.is_array_elem:
                raise CodecError(f"通道#{idx} ({ch.plc_tag.value}) 数组标记不一致: {ch.is_array_elem} != {item.is_array_elem}")
            if ch.plc_tag.value in seen_tags:
                raise CodecError(f"重复 PLC 标签: {ch.plc_tag.value!r}")
            seen_tags.add(ch.plc_tag.value)
            hkey = ch.hmi_name.value.casefold()
            if hkey in seen_hmi:
                raise CodecError(f"重复 HMI 绑定对象名: {ch.hmi_name.value!r}")
            seen_hmi.add(hkey)
            if ch.obj_id == 0:
                unbound_count += 1

        if objdata_objects is not None:
            _, name_map = obj_arch.validate_objects(objdata_objects)
            for ch in [self.system_channel] + self.channels:
                hkey = ch.hmi_name.value.casefold()
                if hkey not in name_map:
                    raise CodecError(f"通道 {ch.plc_tag.value!r} 绑定的 ObjData 对象不存在: {ch.hmi_name.value!r}")
                obj = name_map[hkey]
                if obj.kind != ch.obj_kind:
                    raise CodecError(f"对象 {obj.name.value!r} 类型不匹配: ObjData={obj.kind}, WndDevice={ch.obj_kind}")
                if obj.suffix[4] != 1:
                    raise CodecError(f"设备关联对象 {obj.name.value!r} 的 ObjData suffix[4]={obj.suffix[4]} != 1")
                if ch.obj_id != 0 and ch.obj_id != obj.id:
                    raise CodecError(f"通道 {ch.plc_tag.value!r} 对象ID冲突: WndDevice={ch.obj_id} != ObjData={obj.id}")

        return {
            "channel_count": len(self.channels),
            "type_count": len(self.type_tree.types),
            "unbound_obj_id_channels": unbound_count,
            "bound_obj_id_channels": len(self.channels) - unbound_count,
            "local_ip": self.parent_tail.local_ip.value,
            "remote_ip": self.parent_tail.remote_ip.value,
            "remote_port": self.parent_tail.remote_port,
        }


# ============================================================================
# 5. System/ObjData 设备通道对象构造（精确匹配原厂 suffix[4]=1 模板）
# ============================================================================

# IEEE754 float32: +1e10 = 0x501502f9 (1343554297), -1e10 = 0xd01502f9 (3491037945), 1.0f = 0x3f800000 (1065353216)
NATIVE_FLOAT_ONE_U32 = 1065353216
NATIVE_MAX_LIMIT_U32 = 1343554297
NATIVE_MIN_LIMIT_U32 = 3491037945


def make_device_objdata_record(name: str, kind: int, obj_id: int, comment: str = "", unit: str = "") -> obj_arch.对象:
    """构造与 McgsStu 原厂导入 100% 逐字节一致的设备关联数据对象记录。

    关键已证差异：设备通道对象 `suffix[4] = 1`（纯本地内存变量为 `0`），
    且所有三种类型（1=开关, 2=数值, 3=字符）的默认初值均为 `"0"`。
    """
    if kind not in (1, 2, 3):
        raise CodecError(f"设备数据对象仅支持标量 kind in (1,2,3)，实际: {kind}")
    return obj_arch.对象(
        start=0,
        name=obj_arch.new_string(name),
        comment=obj_arch.new_string(comment),
        unit=obj_arch.new_string(unit),
        prefix=[kind, NATIVE_FLOAT_ONE_U32, 100, 0, 0, 0, 0, 0xFFFFFFFF, 0],
        extra_before_init=obj_arch.new_string(""),
        middle=[0, 0, 0, 10, 0, 0, 0],
        initial=obj_arch.new_string("0"),
        suffix=[NATIVE_MAX_LIMIT_U32, NATIVE_MIN_LIMIT_U32, 0, obj_id, 1, 0, 0, 0, 0],
        members=[],
        extra_after_init=obj_arch.new_string(""),
        tail=[0, 2, 0],
        end=0,
        alarm_extension=None,
    )


def parse_objdata_blob(raw: bytes) -> tuple[bytes, list[obj_arch.对象]]:
    plain = native_zip.unpack_if_wrapped(raw)
    return obj_arch.parse(plain)


def serialize_objdata_blob(original_raw: bytes, version: bytes, objects: list[obj_arch.对象]) -> bytes:
    obj_arch.validate_objects(objects)
    plain = obj_arch.serialize(version, objects)
    return native_zip.pack_like(original_raw, plain)


# ============================================================================
# 6. System/ObjPointerRule 精确解析器（用于验证无业务语义变化）
# ============================================================================

@dataclass
class ObjPointerRuleRecord:
    obj_name: MfcString
    rule_expr: MfcString
    words: tuple[int, int, int, int, int, int]


@dataclass
class ObjPointerRuleArchive:
    records: list[ObjPointerRuleRecord]

    @classmethod
    def parse(cls, data: bytes) -> "ObjPointerRuleArchive":
        plain = native_zip.unpack_if_wrapped(data)
        cur = BinaryCursor(plain)
        count = cur.u32()
        records: list[ObjPointerRuleRecord] = []
        for _ in range(count):
            name = cur.read_mfc_string()
            rule = cur.read_mfc_string()
            words = struct.unpack("<6I", cur.read(24))
            records.append(ObjPointerRuleRecord(obj_name=name, rule_expr=rule, words=words))
        if cur.remaining != 0:
            raise CodecError(f"ObjPointerRule 尾部存在未解析字节: {cur.remaining}")
        return cls(records=records)

    def encode(self) -> bytes:
        parts = [struct.pack("<I", len(self.records))]
        for r in self.records:
            parts.append(r.obj_name.encode())
            parts.append(r.rule_expr.encode())
            parts.append(struct.pack("<6I", *r.words))
        return b"".join(parts)

    def semantic_set(self) -> set[tuple[str, str, tuple[int, ...]]]:
        return {(r.obj_name.value, r.rule_expr.value, r.words) for r in self.records}


# ============================================================================
# 7. CODESYS / InoProShop <Symbolconfiguration> XML 解析器
# ============================================================================

def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def parse_symbolconfiguration_xml(xml_path: Path) -> tuple[FreeTagTypeTree, dict[str, int]]:
    """解析 CODESYS V3 / InoProShop <Symbolconfiguration> XML 为 FreeTagTypeTree 与访问权限表。

    支持：
      - <TypeSimple>（含 BOOL/整数/浮点/TIME/DT/STRING/WSTRING(n)）
      - <TypeArray> + <ArrayDim minrange maxrange>
      - <TypeUserDef> + <UserDefElement iecname type>
      - <NodeList> 递归节点树（自动构造各 GVL、Application、MCGS_ROOT 结构体）
    """
    tree = ET.parse(xml_path)
    root = tree.getroot()
    if _strip_ns(root.tag) != "Symbolconfiguration":
        raise CodecError(f"根节点不是 Symbolconfiguration: {root.tag!r}")

    type_defs: dict[str, FreeTagTypeDef] = {}
    type_list_el = next((el for el in root if _strip_ns(el.tag) == "TypeList"), None)
    node_list_el = next((el for el in root if _strip_ns(el.tag) == "NodeList"), None)
    if type_list_el is None or node_list_el is None:
        raise CodecError("Symbolconfiguration XML 缺少 TypeList 或 NodeList")

    for el in type_list_el:
        tag = _strip_ns(el.tag)
        name = el.attrib["name"]
        size = int(el.attrib.get("size", "0"))
        if tag == "TypeSimple":
            tc_str = el.attrib.get("typeclass", "")
            iec_name = el.attrib.get("iecname", "")
            if tc_str in XML_TYPECLASS_TO_TCODE:
                tcode = XML_TYPECLASS_TO_TCODE[tc_str]
            elif iec_name:
                tcode = resolve_iec_type(iec_name, byte_size=size or None).tcode
            else:
                raise CodecError(f"无法识别 TypeSimple 的 typeclass/iecname: {el.attrib}")
            type_defs[name] = FreeTagTypeDef(kind=0, tcode=tcode, name=name, flag_a=0, byte_size=size, rw=2)
        elif tag == "TypeArray":
            basetype = el.attrib["basetype"]
            dims: list[tuple[int, int]] = []
            for child in el:
                if _strip_ns(child.tag) == "ArrayDim":
                    dims.append((int(child.attrib["minrange"]), int(child.attrib["maxrange"])))
            if not dims:
                raise CodecError(f"TypeArray {name!r} 缺少 ArrayDim")
            type_defs[name] = FreeTagTypeDef(
                kind=1, tcode=19, name=name, flag_a=0, byte_size=size, rw=2, elem_type=basetype, dims=dims
            )
        elif tag == "TypeUserDef":
            fields: list[StructFieldDef] = []
            for child in el:
                if _strip_ns(child.tag) == "UserDefElement":
                    fields.append(StructFieldDef(
                        name=child.attrib["iecname"],
                        type_name=child.attrib["type"],
                        unk1=0,
                        unk2=0,
                    ))
            type_defs[name] = FreeTagTypeDef(
                kind=2, tcode=20, name=name, flag_a=0, byte_size=size, rw=2, fields=fields
            )
        else:
            raise CodecError(f"TypeList 中存在未支持元素: <{tag}> ({name})")

    access_by_tag: dict[str, int] = {}

    def walk_node(el: ET.Element, prefix: str) -> StructFieldDef:
        node_name = el.attrib["name"]
        full_path = f"{prefix}.{node_name}" if prefix else node_name
        node_type = el.attrib.get("type")
        child_nodes = [c for c in el if _strip_ns(c.tag) == "Node"]
        if node_type and not child_nodes:
            if node_type not in type_defs:
                raise CodecError(f"Node {full_path!r} 引用未定义类型 {node_type!r}")
            acc = parse_access_rw(el.attrib.get("access", "ReadWrite"))
            # 展开数组/结构体叶子以记录每条叶子的访问权限
            _record_leaf_access(type_defs, node_type, full_path, acc, access_by_tag)
            return StructFieldDef(name=node_name, type_name=node_type, unk1=0, unk2=0)

        # 容器节点（如 Application / GVL）
        struct_name = node_name
        if struct_name in type_defs and type_defs[struct_name].kind != 2:
            struct_name = f"N_{full_path.replace('.', '_')}"
        sub_fields = [walk_node(c, full_path) for c in child_nodes]
        total_size = sum(type_defs[sf.type_name].byte_size for sf in sub_fields)
        type_defs[struct_name] = FreeTagTypeDef(
            kind=2, tcode=20, name=struct_name, flag_a=0, byte_size=total_size, rw=2, fields=sub_fields
        )
        return StructFieldDef(name=node_name, type_name=struct_name, unk1=0, unk2=0)

    root_fields = [walk_node(c, "") for c in node_list_el if _strip_ns(c.tag) == "Node"]
    root_size = sum(type_defs[sf.type_name].byte_size for sf in root_fields)
    type_defs["MCGS_ROOT"] = FreeTagTypeDef(
        kind=2, tcode=20, name="MCGS_ROOT", flag_a=0, byte_size=root_size, rw=2, fields=root_fields
    )

    ft_tree = FreeTagTypeTree(root_name="MCGS_ROOT", types=list(type_defs.values()))
    ft_tree.canonicalize_postorder()
    return ft_tree, access_by_tag


def _record_leaf_access(
    type_defs: dict[str, FreeTagTypeDef],
    type_name: str,
    prefix: str,
    acc: int,
    out: dict[str, int],
) -> None:
    t = type_defs[type_name]
    if t.kind == 0:
        out[prefix] = acc
    elif t.kind == 1:
        def walk_arr(dims: list[tuple[int, int]], p: str) -> None:
            lo, hi = dims[0]
            for i in range(lo, hi + 1):
                if len(dims) > 1:
                    walk_arr(dims[1:], f"{p}[{i}]")
                else:
                    _record_leaf_access(type_defs, t.elem_type, f"{p}[{i}]", acc, out)
        walk_arr(t.dims, prefix)
    elif t.kind == 2:
        for f in t.fields:
            _record_leaf_access(type_defs, f.type_name, f"{prefix}.{f.name}", acc, out)


_TCODE_TO_XML_TYPECLASS: dict[int, str] = {
    0: "Bool",
    1: "Sint",
    2: "Usint",
    3: "Int",
    4: "Uint",
    5: "Dint",
    6: "Udint",
    7: "Lint",
    8: "Ulint",
    9: "Real",
    10: "Lreal",
    11: "String",
    12: "WString",
    15: "Byte",
    16: "Word",
    17: "Dword",
    18: "Lword",
}

_RW_TO_XML_ACCESS: dict[int, str] = {
    0: "Read",
    1: "Write",
    2: "ReadWrite",
}


def export_symbolconfiguration_xml(
    ft_tree: FreeTagTypeTree,
    access_by_tag: dict[str, int] | None = None,
) -> str:
    """将 FreeTagTypeTree 导出为标准 CODESYS V3 <Symbolconfiguration> XML 字符串。"""
    table = ft_tree.by_name()
    root_node = table[ft_tree.root_name]
    app_names = {f.type_name for f in root_node.fields}
    gvl_names: set[str] = set()
    for an in app_names:
        if an in table and table[an].kind == 2:
            for gf in table[an].fields:
                gvl_names.add(gf.type_name)
    container_names = {ft_tree.root_name} | app_names | gvl_names
    builtin_names = {s.type_name for s in BUILTIN_PRIMITIVE_SPECS}

    root_el = ET.Element("Symbolconfiguration", {"xmlns": "http://www.3s-software.com/schemas/Symbolconfiguration.xsd"})
    type_list_el = ET.SubElement(root_el, "TypeList")

    for t in ft_tree.types:
        if t.name in container_names or t.name in builtin_names:
            continue
        if t.kind == 0:
            tc = _TCODE_TO_XML_TYPECLASS.get(t.tcode, "Udint")
            if t.name == "T_TIME":
                tc = "Time"
            elif t.name == "T_DATE_AND_TIME":
                tc = "DateAndTime"
            iec = t.name[2:] if t.name.startswith("T_") else t.name
            ET.SubElement(type_list_el, "TypeSimple", {
                "name": t.name,
                "size": str(t.byte_size),
                "typeclass": tc,
                "iecname": iec,
            })
        elif t.kind == 1:
            arr_el = ET.SubElement(type_list_el, "TypeArray", {
                "name": t.name,
                "size": str(t.byte_size),
                "nativesize": str(t.byte_size),
                "typeclass": "Array",
                "basetype": t.elem_type,
            })
            for lo, hi in t.dims:
                ET.SubElement(arr_el, "ArrayDim", {
                    "minrange": str(lo),
                    "maxrange": str(hi),
                    "dimsize": str(hi - lo + 1),
                })
        elif t.kind == 2:
            ud_el = ET.SubElement(type_list_el, "TypeUserDef", {
                "name": t.name,
                "size": str(t.byte_size),
                "nativesize": str(t.byte_size),
                "typeclass": "Userdef",
                "pouclass": "STRUCTURE",
                "iecname": t.name[2:] if t.name.startswith("T_") else t.name,
            })
            for f in t.fields:
                ET.SubElement(ud_el, "UserDefElement", {
                    "iecname": f.name,
                    "type": f.type_name,
                    "vartype": "VAR",
                })

    node_list_el = ET.SubElement(root_el, "NodeList")
    acc_map = access_by_tag or {}

    def emit_container(parent_el: ET.Element, field_def: StructFieldDef, prefix: str) -> None:
        cur_path = f"{prefix}.{field_def.name}" if prefix else field_def.name
        if field_def.type_name in container_names:
            el = ET.SubElement(parent_el, "Node", {"name": field_def.name})
            for sub_f in table[field_def.type_name].fields:
                emit_container(el, sub_f, cur_path)
        else:
            acc = acc_map.get(cur_path, 2)
            ET.SubElement(parent_el, "Node", {
                "name": field_def.name,
                "type": field_def.type_name,
                "access": _RW_TO_XML_ACCESS.get(acc, "ReadWrite"),
            })

    for top_f in root_node.fields:
        emit_container(node_list_el, top_f, "")

    ET.indent(root_el, space="  ")
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root_el, encoding="unicode") + "\n"


def merge_from_xml_tree(
    target_tree: FreeTagTypeTree,
    xml_tree: FreeTagTypeTree,
    selected_tags: set[str] | None = None,
    replace_tree: bool = False,
) -> int:
    """将解析自 CODESYS <Symbolconfiguration> XML 的类型树合并入 target_tree。

    - replace_tree=True（无过滤且用于完整 XML 同步）：直接采用 xml_tree 的拓扑与类型定义，
      前提是原有已导入标签不丢失（防止误删已绑定的 HMI 通道）。
    - replace_tree=False（增量合并模式）：仅将 selected_tags（或 xml_tree 中尚未存在的标签）
      对应的 GVL 字段及其依赖的简单/数组/结构体类型安全并入 target_tree，保持既有 GVL 顺序不变。
    """
    existing_tags = {x.plc_tag for x in target_tree.flatten()}
    xml_flat = xml_tree.flatten()
    xml_tags = {x.plc_tag for x in xml_flat}

    if replace_tree:
        missing_old = existing_tags - xml_tags
        if missing_old:
            sample = sorted(missing_old)[:5]
            raise CodecError(
                f"replace_tree 拒绝：新 XML 缺少工程中已有的 {len(missing_old)} 条通道（示例: {sample}）"
            )
        target_tree.root_name = xml_tree.root_name
        target_tree.types = copy.deepcopy(xml_tree.types)
        target_tree.canonicalize_postorder()
        return len(xml_tags - existing_tags)

    wanted = (xml_tags - existing_tags) if selected_tags is None else ((selected_tags & xml_tags) - existing_tags)
    if not wanted:
        return 0

    src_map = xml_tree.by_name()
    dst_map = target_tree.by_name()

    def copy_type_recursive(tname: str) -> None:
        if tname not in src_map:
            raise CodecError(f"源 XML 缺少类型定义: {tname}")
        src_t = src_map[tname]
        if tname in dst_map:
            dst_t = dst_map[tname]
            if dst_t.encode() != src_t.encode():
                raise CodecError(f"增量合并发现同名异构类型冲突: {tname!r}，请改用完整 XML 同步模式")
            return
        if src_t.kind == 1:
            copy_type_recursive(src_t.elem_type)
        elif src_t.kind == 2:
            for f in src_t.fields:
                copy_type_recursive(f.type_name)
        cloned = copy.deepcopy(src_t)
        target_tree.types.append(cloned)
        dst_map[tname] = cloned

    # 遍历源 XML 的 Application -> GVL -> field，把包含任意 wanted 叶子的未导入字段安全并入
    src_root = src_map[xml_tree.root_name]
    dst_root = dst_map[target_tree.root_name]
    added_leaf_count = 0

    for app_f in src_root.fields:
        src_app = src_map[app_f.type_name]
        dst_app_f = next((f for f in dst_root.fields if f.name == app_f.name), None)
        if dst_app_f is None:
            new_app = FreeTagTypeDef(kind=2, tcode=20, name=app_f.type_name, flag_a=0, byte_size=0, rw=2)
            target_tree.types.append(new_app)
            dst_map[new_app.name] = new_app
            dst_root.fields.append(StructFieldDef(name=app_f.name, type_name=new_app.name))
            dst_app = new_app
        else:
            dst_app = dst_map[dst_app_f.type_name]

        for gvl_f in src_app.fields:
            src_gvl = src_map[gvl_f.type_name]
            gvl_prefix = f"{app_f.name}.{gvl_f.name}"
            # 筛出此 GVL 中包含目标 wanted 叶子的顶层成员
            gvl_selected_fields: list[tuple[StructFieldDef, set[str]]] = []
            for mem_f in src_gvl.fields:
                mem_prefix = f"{gvl_prefix}.{mem_f.name}"
                mem_leaves: set[str] = set()
                _collect_leaves(src_map, mem_f.type_name, mem_prefix, mem_leaves)
                hit = mem_leaves & wanted
                if not hit:
                    continue
                if mem_leaves & existing_tags:
                    raise CodecError(
                        f"复合字段 {mem_prefix!r} 同时包含已存在与新增成员，不支持部分字段拆分合并；请使用完整 XML 同步"
                    )
                if hit != mem_leaves:
                    raise CodecError(
                        f"复合字段（数组/结构体）{mem_prefix!r} 必须整组导入（选中 {len(hit)}/{len(mem_leaves)} 个成员）"
                    )
                gvl_selected_fields.append((mem_f, hit))

            if not gvl_selected_fields:
                continue

            dst_gvl_f = next((f for f in dst_app.fields if f.name == gvl_f.name), None)
            if dst_gvl_f is None:
                new_gvl = FreeTagTypeDef(kind=2, tcode=20, name=gvl_f.type_name, flag_a=0, byte_size=0, rw=2)
                target_tree.types.append(new_gvl)
                dst_map[new_gvl.name] = new_gvl
                dst_app.fields.append(StructFieldDef(name=gvl_f.name, type_name=new_gvl.name))
                dst_gvl = new_gvl
            else:
                dst_gvl = dst_map[dst_gvl_f.type_name]

            for mem_f, hit in gvl_selected_fields:
                copy_type_recursive(mem_f.type_name)
                if any(f.name == mem_f.name for f in dst_gvl.fields):
                    raise CodecError(f"目标 GVL {gvl_f.name!r} 已存在同名字段 {mem_f.name!r}")
                dst_gvl.fields.append(copy.deepcopy(mem_f))
                added_leaf_count += len(hit)

    target_tree.recompute_container_sizes()
    target_tree.canonicalize_postorder()
    return added_leaf_count


def _collect_leaves(
    type_defs: dict[str, FreeTagTypeDef],
    type_name: str,
    prefix: str,
    out: set[str],
) -> None:
    t = type_defs[type_name]
    if t.kind == 0:
        out.add(prefix)
    elif t.kind == 1:
        def walk_arr(dims: list[tuple[int, int]], p: str) -> None:
            lo, hi = dims[0]
            for i in range(lo, hi + 1):
                if len(dims) > 1:
                    walk_arr(dims[1:], f"{p}[{i}]")
                else:
                    _collect_leaves(type_defs, t.elem_type, f"{p}[{i}]", out)
        walk_arr(t.dims, prefix)
    elif t.kind == 2:
        for f in t.fields:
            _collect_leaves(type_defs, f.type_name, f"{prefix}.{f.name}", out)



# ============================================================================
# 8. 过滤匹配与离线同步规划器（含四重回环/逆向/尾部不变证明）
# ============================================================================

def matches_tag_filters(
    plc_tag: str,
    hmi_name: str,
    gvls: list[str] | None = None,
    prefixes: list[str] | None = None,
    globs: list[str] | None = None,
    regexes: list[str] | None = None,
) -> bool:
    import fnmatch

    gvls = gvls or []
    prefixes = prefixes or []
    globs = globs or []
    regexes = regexes or []
    if not (gvls or prefixes or globs or regexes):
        return True
    parts = plc_tag.split(".")
    gvl = parts[1] if len(parts) >= 2 else ""
    if gvls and gvl not in gvls:
        return False
    if prefixes and not any(plc_tag.startswith(p) or hmi_name.startswith(p) for p in prefixes):
        return False
    if globs and not any(fnmatch.fnmatch(plc_tag, g) or fnmatch.fnmatch(hmi_name, g) for g in globs):
        return False
    if regexes and not any(re.search(r, plc_tag) or re.search(r, hmi_name) for r in regexes):
        return False
    return True


def plan_freetag_sync(
    *,
    wd_raw: bytes,
    od_raw: bytes,
    xml_path: Path,
    gvls: list[str] | None = None,
    prefixes: list[str] | None = None,
    globs: list[str] | None = None,
    regexes: list[str] | None = None,
    explicit_tags: list[str] | None = None,
    xml_mode: str = "auto",
    bind_mode: str = "native-import",
    rw_mode: str = "native-rw",
    reuse_existing_obj: bool = False,
) -> dict[str, Any]:
    """离线规划 WndDevice/1 + System/ObjData 原子更新并执行四重字节证明。"""
    gvls = gvls or []
    prefixes = prefixes or []
    globs = globs or []
    regexes = regexes or []

    # 证明 1: 输入原始字节精确回环
    wd = WndDeviceArchive.parse(wd_raw)
    if wd.encode() != wd_raw:
        raise CodecError("WndDevice 输入字节回环校验失败")
    od_ver, objs = parse_objdata_blob(od_raw)
    if serialize_objdata_blob(od_raw, od_ver, objs) != od_raw:
        raise CodecError("System/ObjData 输入字节回环校验失败")
    before_stats = wd.validate(objs)
    before_tail = wd.parent_tail.encode()
    before_snapshot_wd = copy.deepcopy(wd)

    existing_tags = {ch.plc_tag.value for ch in wd.channels}
    existing_hmi_by_cf = {o.name.value.casefold(): o for o in objs}
    dev_name = wd.dev_name.value

    xml_tree, xml_access = parse_symbolconfiguration_xml(Path(xml_path))
    xml_flat = xml_tree.flatten()
    xml_tag_set = {x.plc_tag for x in xml_flat}
    has_filters = bool(gvls or prefixes or globs or regexes or explicit_tags)

    if xml_mode == "auto":
        effective_xml_mode = "replace-tree" if (not has_filters and existing_tags.issubset(xml_tag_set)) else "incremental"
    elif xml_mode in ("replace-tree", "incremental"):
        effective_xml_mode = xml_mode
    else:
        raise CodecError(f"不支持的 xml_mode: {xml_mode!r}")

    if effective_xml_mode == "replace-tree" and has_filters:
        raise CodecError("replace-tree 模式不允许与过滤条件联用；过滤同步请使用 incremental 或 auto")
    if rw_mode not in ("native-rw", "from-xml"):
        raise CodecError(f"不支持的 rw_mode: {rw_mode!r}")

    explicit_set = set(explicit_tags) if explicit_tags else None
    access_overrides: dict[str, int] = {}
    skipped_existing: list[str] = []
    filtered_out_count = 0
    selected_set: set[str] | None = None

    if effective_xml_mode == "incremental":
        selected_set = set()
        for item in xml_flat:
            hname = default_hmi_name(dev_name, item.plc_tag)
            if explicit_set is not None and item.plc_tag not in explicit_set:
                filtered_out_count += 1
                continue
            if not matches_tag_filters(item.plc_tag, hname, gvls, prefixes, globs, regexes):
                filtered_out_count += 1
                continue
            if item.plc_tag in existing_tags:
                skipped_existing.append(item.plc_tag)
                continue
            selected_set.add(item.plc_tag)
            access_overrides[item.plc_tag] = 2 if rw_mode == "native-rw" else xml_access.get(item.plc_tag, item.rw)
    else:
        for item in xml_flat:
            if item.plc_tag in existing_tags:
                skipped_existing.append(item.plc_tag)
            else:
                access_overrides[item.plc_tag] = 2 if rw_mode == "native-rw" else xml_access.get(item.plc_tag, item.rw)

    added_tree_count = merge_from_xml_tree(
        wd.type_tree,
        xml_tree,
        selected_tags=selected_set,
        replace_tree=(effective_xml_mode == "replace-tree"),
    )

    probe_wd = copy.deepcopy(wd)
    probe_newly = probe_wd.rebuild_channels_from_tree(access_overrides=access_overrides, bind_mode="native-import")

    objs_new = list(objs)
    next_id = (max(o.id for o in objs_new) + 1) if objs_new else 0
    allocated_objects: list[dict[str, Any]] = []
    reused_objects: list[dict[str, Any]] = []
    new_obj_ids: dict[str, int] = {}

    for ch in probe_newly:
        hname = ch.hmi_name.value
        hkey = hname.casefold()
        if hkey in existing_hmi_by_cf:
            ex_obj = existing_hmi_by_cf[hkey]
            if not reuse_existing_obj:
                raise CodecError(
                    f"ObjData 已存在同名对象 {ex_obj.name.value!r} (id={ex_obj.id}, kind={ex_obj.kind})；"
                    "默认拒绝覆盖，如需复用请传 --reuse-existing-obj"
                )
            if ex_obj.kind != ch.obj_kind:
                raise CodecError(f"已有对象 {ex_obj.name.value!r} 类型不匹配: ObjData={ex_obj.kind} vs WndDevice={ch.obj_kind}")
            new_obj_ids[hname] = ex_obj.id
            reused_objects.append({"name": ex_obj.name.value, "id": ex_obj.id, "kind": ex_obj.kind})
        else:
            rec = make_device_objdata_record(name=hname, kind=ch.obj_kind, obj_id=next_id)
            objs_new.append(rec)
            existing_hmi_by_cf[hkey] = rec
            new_obj_ids[hname] = next_id
            allocated_objects.append({"name": hname, "id": next_id, "kind": ch.obj_kind, "plc_tag": ch.plc_tag.value})
            next_id += 1

    newly_channels = wd.rebuild_channels_from_tree(
        access_overrides=access_overrides,
        new_obj_ids=new_obj_ids,
        bind_mode=bind_mode,
    )
    after_stats = wd.validate(objs_new)
    new_wd_raw = wd.encode()
    new_od_raw = serialize_objdata_blob(od_raw, od_ver, objs_new)

    # 证明 2: 修改后字节精确回环 & 尾部 IP/端口字节不变
    wd_re = WndDeviceArchive.parse(new_wd_raw)
    if wd_re.encode() != new_wd_raw:
        raise CodecError("WndDevice 输出字节二次回环校验失败")
    if wd_re.parent_tail.encode() != before_tail:
        raise CodecError("CDevHalTcpip 父设备网络尾部发生非预期变动")
    od_re_ver, od_re_objs = parse_objdata_blob(new_od_raw)
    if serialize_objdata_blob(new_od_raw, od_re_ver, od_re_objs) != new_od_raw:
        raise CodecError("System/ObjData 输出字节二次回环校验失败")
    wd_re.validate(od_re_objs)

    # 证明 3: 逆向还原（按原 type_tree 与原 channels/objects 恢复）与原字节 100% 一致
    inv_wd = copy.deepcopy(wd_re)
    inv_wd.type_tree = copy.deepcopy(before_snapshot_wd.type_tree)
    inv_wd.channels = copy.deepcopy(before_snapshot_wd.channels)
    inv_od_raw = serialize_objdata_blob(new_od_raw, od_re_ver, od_re_objs[: len(objs)])
    inverse_exact = (inv_wd.encode() == wd_raw) and (inv_od_raw == od_raw)
    if not inverse_exact:
        raise CodecError("逆向还原字节证明失败")

    return {
        "changed": (new_wd_raw != wd_raw) or (new_od_raw != od_raw),
        "new_wd_raw": new_wd_raw,
        "new_od_raw": new_od_raw,
        "effective_xml_mode": effective_xml_mode,
        "bind_mode": bind_mode,
        "rw_mode": rw_mode,
        "device_name": dev_name,
        "driver_name": wd.driver_name.value,
        "before_stats": before_stats,
        "after_stats": after_stats,
        "before_obj_count": len(objs),
        "after_obj_count": len(objs_new),
        "added_channel_count": len(newly_channels),
        "added_tree_leaf_count": added_tree_count,
        "allocated_object_count": len(allocated_objects),
        "reused_object_count": len(reused_objects),
        "skipped_existing_count": len(skipped_existing),
        "filtered_out_count": filtered_out_count,
        "allocated_objects_sample": allocated_objects[:20],
        "proofs": {
            "before_roundtrip_exact": True,
            "after_roundtrip_exact": True,
            "inverse_exact": inverse_exact,
            "tail_preserved": True,
        },
    }
