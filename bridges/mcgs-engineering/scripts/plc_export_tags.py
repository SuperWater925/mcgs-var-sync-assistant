#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
汇川 iFA Evolution 符号表自动导出工具 (只读安全版)

功能：
  自动从汇川 iFA 工程提取带网络访问权限（symbol / NetAccess）的全部 PLC 变量、
  自定义结构体（DUT）、数组（含常量表达式边界展开）、枚举/别名、以及功能块实例，
  生成：
    1. 昆仑通态 Inovance_EVOs_Ethernet_FreeTag 驱动原生可识别的标准 <Symbolconfiguration> XML
       （默认：generated_plc.<设备名>.<应用名>.xml）
    2. 标准化平铺标签清单 JSON（默认：plc_tags_manifest.json）

支持三种只读数据源（严禁调用任何 save/close/import/delete/kill/compile 写操作）：
  1. 实时 iFA OpenApi 模式：--addr http://localhost:9000
     直接读取运行中 iFA 内存里的最新工程（未编译/未保存改动也能读到），并可通过 --inoapp 只读关联
     本地已编译 .inoapp 解析系统库功能块（如 SysHC_ModbusRtuSlaveDiagnose）与精确偏移。
  2. 离线 .inoapp 模式（无需打开 iFA）：--inoapp <xxx.inoapp> 或 --project <工程目录/.fasln>
     纯 Python 直接解析 .inoapp 编译产物，未识别的类型在导出警告中列出。
  3. 离线 PLCopenXML 模式（无需打开 iFA）：--plcopen <xxx.xml> [--inoapp <xxx.inoapp>]
"""

from __future__ import annotations

import argparse
import ast
from contextlib import contextmanager, ExitStack
import gzip
import hashlib
import json
import ntpath
import os
import re
import stat
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit
from xml.sax.saxutils import escape as _xml_escape


def escape(value: str) -> str:
    return _xml_escape(str(value), {'"': "&quot;"})



# 默认 iFA OpenApi gRPC 客户端路径（仅调用只读命令：devices / summary / GetPlcNodeItemsToXml）
DEFAULT_ADDR = "http://localhost:9000"
DEFAULT_DEVICE_PREFIX = ""
PLCOPEN_NS = "http://www.plcopen.org/xml/tc6_0201"

# ---------------------------------------------------------------------------
# IEC 基础数据类型规格表：(iecname, typeclass, size, align, mcgs_kind)
# mcgs_kind: 1=开关型(BOOL), 2=数值型(整数/浮点/时间/日期/位串), 3=字符型(STRING/WSTRING)
# ---------------------------------------------------------------------------
SIMPLE_TYPE_SPECS: Dict[str, Tuple[str, str, int, int, int]] = {
    "BOOL": ("BOOL", "Bool", 1, 1, 1),
    "BIT": ("BIT", "Bit", 1, 1, 1),
    "CHAR": ("CHAR", "Char", 1, 1, 2),
    "WCHAR": ("WCHAR", "WChar", 2, 2, 2),
    "BYTE": ("BYTE", "Byte", 1, 1, 2),
    "SINT": ("SINT", "SInt", 1, 1, 2),
    "USINT": ("USINT", "USInt", 1, 1, 2),
    "INT": ("INT", "Int", 2, 2, 2),
    "UINT": ("UINT", "UInt", 2, 2, 2),
    "WORD": ("WORD", "Word", 2, 2, 2),
    "DINT": ("DINT", "DInt", 4, 4, 2),
    "UDINT": ("UDINT", "UDInt", 4, 4, 2),
    "DWORD": ("DWORD", "DWord", 4, 4, 2),
    "LINT": ("LINT", "LInt", 8, 8, 2),
    "ULINT": ("ULINT", "ULInt", 8, 8, 2),
    "LWORD": ("LWORD", "LWord", 8, 8, 2),
    "REAL": ("REAL", "Real", 4, 4, 2),
    "LREAL": ("LREAL", "LReal", 8, 8, 2),
    "TIME": ("TIME", "Time", 4, 4, 2),
    "LTIME": ("LTIME", "LTime", 8, 8, 2),
    "DATE": ("DATE", "Date", 4, 4, 2),
    "DATE_AND_TIME": ("DATE_AND_TIME", "DateAndTime", 4, 4, 2),
    "DT": ("DATE_AND_TIME", "DateAndTime", 4, 4, 2),
    "TIME_OF_DAY": ("TIME_OF_DAY", "TimeOfDay", 4, 4, 2),
    "TOD": ("TIME_OF_DAY", "TimeOfDay", 4, 4, 2),
}

# iFA Compiler.ModuleManager.Types GUID -> 规范类型名映射（从 Compiler.ModuleManager.logic.dll 验证）
INOAPP_PRIM_GUIDS: Dict[str, str] = {
    "e61744e0-a89e-4d48-aa36-a4750a7a2ef0": "BOOL",
    "34947b38-f6c3-4a92-9c57-a310577df0f4": "BIT",
    "83a827e8-0202-4095-bbd2-0d798e586dd3": "BYTE",
    "d3a09ebd-3285-4b5c-a1e1-e8a6a5dde524": "SINT",
    "5fc02775-6039-4170-85c7-23c7ecbefc09": "USINT",
    "ca6aba2c-d2d2-4d7a-94c6-fc8c6eb73c15": "INT",
    "967ed9f4-88f3-4f49-9352-19a44cd03049": "UINT",
    "ddbb8e48-03c2-4418-afe1-5253dc85da37": "WORD",
    "4ec6e3c2-ca97-4eac-acec-6c4b360449c4": "DINT",
    "9c5dc745-4a25-473a-b802-1e0a673d265d": "UDINT",
    "eef27903-37d3-4f5a-9542-cb7196452268": "DWORD",
    "1f0e0b2c-cab3-4b20-90a5-bb6fed62d1a6": "LINT",
    "64a97475-1ddb-4499-9ded-c393b4faca14": "ULINT",
    "c2a27296-c8c1-4a38-ad9b-4f0642420925": "LWORD",
    "de9a54db-c654-4712-9add-a751659865b8": "REAL",
    "d9daae9c-db29-4b14-81d3-dd1c2aa7a476": "LREAL",
    "95ad9d6a-a1ea-4dbe-974e-23511d5e7b19": "TIME",
    "69230009-9ebd-46c7-8d8f-26778bdd0cde": "LTIME",
    "c140ebb7-261d-45e7-9056-6af828296f75": "DATE",
    "51f5f9d4-ef87-46d7-9759-6cf6363cfde5": "DATE_AND_TIME",
    "270fbb30-29f6-4581-98eb-4d092af3e359": "TIME_OF_DAY",
    "afff0c69-f133-469a-82ef-b554b0c910df": "DINT",   # XDIntType
    "b0ce7928-b238-43f9-a9fe-f5869825a304": "DWORD",  # XDWordType
    "b0ce1402-c060-4b7d-b71f-2a0df9fc61ba": "INT",    # XIntType
    "3a1e29b4-b8d0-43aa-b69e-44c6d1cd6df9": "LINT",   # XLIntType
    "28a53120-174f-46e5-ad12-dab454ad5704": "LWORD",  # XLWordType
    "6b2aebbf-567f-448b-8bb6-7b0e5c9ca177": "UDINT",  # XUDIntType
    "9396f770-dcfb-47f5-aa73-0fc1a33ebc14": "ULINT",  # XULIntType
    "b2da0837-429a-4b1d-a3eb-d1014e0998de": "WORD",   # XWordType
    "1a24ad23-82ad-415d-a69a-03ea246b49ec": "UINT",   # UXIntType
}

GUID_STRING = "bad06943-70c3-49c9-abf3-52fd919839cb"
GUID_WSTRING = "119966e3-da5f-4c72-8728-f5bfd46ad1a7"
GUID_ARRAY = "8cfdfd03-f5c8-4f1a-b51a-4e80a91b9002"
GUID_USERDEF = "41298aac-e9bc-4354-9062-7e63242a8870"
GUID_ENUM = "23cba7a7-2981-4138-b3a5-6ae0f22bcaa4"
GUID_ALIAS = "752ae3e0-b682-4a30-9987-880eea4b6e38"
GUID_SUBRANGE = "18b59eee-35d7-4c4a-81d9-9d332cf628ce"
GUID_INT_LIT = "128fa0fd-7cf5-401d-96f7-971e32b05526"
GUID_BINOP = "bd5e3435-3851-47e4-b910-7ba42918e1b4"
GUID_DOT = "3780a642-92c3-44d7-9dee-f96b1a25c718"
GUID_IDENT = "f32f9e26-d44e-4027-812c-d0ef67d15d88"

# 当工程从未编译（无 .inoapp）时的内置汇川常用系统诊断库功能块兜底定义
BUILTIN_SYSTEM_FBS: Dict[str, Dict[str, Any]] = {
    "syshc_modbusrtuslavediagnose": {
        "name": "SysHC_ModbusRtuSlaveDiagnose",
        "pouclass": "FUNCTION_BLOCK",
        "size": 16,
        "members": [
            ("Enable", ("simple", "BOOL", None), "readwrite", 4),
            ("ComID", ("simple", "BYTE", None), "readwrite", 5),
            ("SlaveID", ("simple", "BYTE", None), "readwrite", 6),
            ("Valid", ("simple", "BOOL", None), "readwrite", 7),
            ("Busy", ("simple", "BOOL", None), "readwrite", 8),
            ("eState", ("simple", "BOOL", None), "readwrite", 9),
            ("Error", ("simple", "BOOL", None), "readwrite", 10),
            ("ErrorID", ("simple", "INT", None), "readwrite", 12),
        ],
    },
    "syshc_modbustcpslavediagnose": {
        "name": "SysHC_ModbusTcpSlaveDiagnose",
        "pouclass": "FUNCTION_BLOCK",
        "size": 96,
        "members": [
            ("Enable", ("simple", "BOOL", None), "readwrite", 4),
            ("EtherID", ("simple", "BYTE", None), "readwrite", 5),
            ("SlaveIP", ("string", "STRING", None), "readwrite", 6),
            ("Valid", ("simple", "BOOL", None), "readwrite", 87),
            ("Busy", ("simple", "BOOL", None), "readwrite", 88),
            ("eState", ("simple", "BOOL", None), "readwrite", 89),
            ("Error", ("simple", "BOOL", None), "readwrite", 90),
            ("ErrorID", ("simple", "INT", None), "readwrite", 92),
        ],
    },
    "syshc_ethernetipslavediagnose": {
        "name": "SysHC_EthernetIPSlaveDiagnose",
        "pouclass": "FUNCTION_BLOCK",
        "size": 96,
        "members": [
            ("Enable", ("simple", "BOOL", None), "readwrite", 4),
            ("EtherID", ("simple", "BYTE", None), "readwrite", 5),
            ("SlaveIP", ("string", "STRING", None), "readwrite", 6),
            ("Valid", ("simple", "BOOL", None), "readwrite", 87),
            ("Busy", ("simple", "BOOL", None), "readwrite", 88),
            ("eState", ("simple", "BOOL", None), "readwrite", 89),
            ("Error", ("simple", "BOOL", None), "readwrite", 90),
            ("ErrorID", ("simple", "INT", None), "readwrite", 92),
        ],
    },
}


# ---------------------------------------------------------------------------
# 内部统一中间表示 (IR)
# TypeRef 表示为规范元组：
#   ("simple", canon_name, None)                # 如 ("simple", "REAL", None)
#   ("string", "STRING"|"WSTRING", length|None) # length=None 表示默认 80
#   ("array", ((lo, hi), ...), base_type_ref)   # 维度均已展开为整数
#   ("userdef", key_lower, orig_name)           # 结构体 / 功能块 / 联合体
# ---------------------------------------------------------------------------
TypeRef = Tuple[Any, ...]


@dataclass
class MemberDef:
    name: str
    type_ref: TypeRef
    access: str
    byteoffset: Optional[int] = None


@dataclass
class UserDefType:
    name: str
    pouclass: str  # "STRUCTURE" | "FUNCTION_BLOCK" | "UNION"
    members: List[MemberDef]
    size: Optional[int] = None


@dataclass
class VarDef:
    name: str
    type_ref: TypeRef
    access: str  # "readwrite" | "readonly" | "writeonly" | "public"
    offset: int = 0
    logical_address: Optional[str] = None


@dataclass
class ContainerDef:
    name: str
    kind: str  # "GVL" | "PRG"
    variables: List[VarDef]


@dataclass
class SymbolModel:
    project_name: str = ""
    device_name: str = ""
    app_name: str = "Application"
    code_id: str = "00000000-0000-0000-0000-000000000000"
    data_id: str = "00000000-0000-0000-0000-000000000000"
    identity: str = "00000000-0000-0000-0000-000000000000"
    build_mode: str = "0"
    version: str = "1.4.0.0"
    containers: List[ContainerDef] = field(default_factory=list)
    user_types: Dict[str, UserDefType] = field(default_factory=dict)  # lower_name -> UserDefType
    warnings: List[str] = field(default_factory=list)
    source: str = ""
    live_endpoint: str = ""
    live_device_id: str = ""
    multi_controller: bool = False
    program_instances: List[Dict[str, str]] = field(default_factory=list)
    unresolved_program_instances: List[Dict[str, str]] = field(default_factory=list)
    program_scope_verified: bool = False


# ---------------------------------------------------------------------------
# 安全的常量算术表达式求值器（展开如 "系统.气缸最大数量 - 1"）
# ---------------------------------------------------------------------------
def eval_const_expr(expr_text: str, constants: Dict[str, int]) -> int:
    text = expr_text.strip()
    if not text:
        raise ValueError("空数组边界表达式")
    # 兼容 IEC 十六进制/二进制/八进制字面量与 MOD 运算符
    text = re.sub(r"\b16#([0-9A-Fa-f_]+)\b", lambda m: str(int(m.group(1).replace("_", ""), 16)), text)
    text = re.sub(r"\b2#([01_]+)\b", lambda m: str(int(m.group(1).replace("_", ""), 2)), text)
    text = re.sub(r"\b8#([0-7_]+)\b", lambda m: str(int(m.group(1).replace("_", ""), 8)), text)
    text = re.sub(r"\bMOD\b", "%", text, flags=re.IGNORECASE)

    # 先按长度降序替换限定标识符（支持中文、点号、下划线）
    const_lower = {k.lower(): v for k, v in constants.items()}

    def _replace_ident(match: re.Match) -> str:
        tok = match.group(0)
        key = tok.lower()
        if key in const_lower:
            return str(const_lower[key])
        # 如果带 GVL 前缀未命中，尝试去前缀（反之亦然）
        if "." in key:
            short = key.split(".")[-1]
            if short in const_lower:
                return str(const_lower[short])
        raise KeyError(f"无法解析数组边界常量: {tok!r} (表达式: {expr_text!r})")

    # 标识符（含 Unicode 汉字及 GVL.Name 限定名），排除纯数字
    replaced = re.sub(r"(?<![0-9A-Za-z_\u4e00-\u9fff])[A-Za-z_\u4e00-\u9fff][0-9A-Za-z_\u4e00-\u9fff]*(?:\.[A-Za-z_\u4e00-\u9fff][0-9A-Za-z_\u4e00-\u9fff]*)*", _replace_ident, text)

    tree = ast.parse(replaced, mode="eval")

    def _eval(node: ast.AST) -> int:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return int(node.value)
        if isinstance(node, ast.UnaryOp):
            v = _eval(node.operand)
            if isinstance(node.op, ast.UAdd):
                return +v
            if isinstance(node.op, ast.USub):
                return -v
        if isinstance(node, ast.BinOp):
            l, r = _eval(node.left), _eval(node.right)
            if isinstance(node.op, ast.Add):
                return l + r
            if isinstance(node.op, ast.Sub):
                return l - r
            if isinstance(node.op, ast.Mult):
                return l * r
            if isinstance(node.op, (ast.Div, ast.FloorDiv)):
                return l // r
            if isinstance(node.op, ast.Mod):
                return l % r
        raise ValueError(f"不支持的常量表达式节点: {ast.dump(node)} (原式: {expr_text!r})")

    return _eval(tree)


# ---------------------------------------------------------------------------
# 路径一：纯 Python 反序列化 iFA 编译产物 .inoapp（严格只读）
# ---------------------------------------------------------------------------
class InoAppReader:
    """反序列化汇川 iFA 编译器输出的 gzip 压缩 .inoapp 二进制图。"""

    def __init__(self, raw: bytes):
        self.buf = raw
        self.pos = 20
        self.strings: Dict[int, str] = {}
        self.classes: Dict[int, Tuple[str, List[Tuple[str, int, Optional[str]]]]] = {}
        self._read_header()

    def _uvarint(self) -> int:
        val = 0
        shift = 0
        buf = self.buf
        pos = self.pos
        while True:
            b = buf[pos]
            pos += 1
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                self.pos = pos
                return val
            shift += 7

    def _read_header(self) -> None:
        str_count = self._uvarint()
        for _ in range(str_count):
            sid = self._uvarint()
            slen = self._uvarint()
            self.strings[sid] = self.buf[self.pos : self.pos + slen].decode("utf-8", errors="replace")
            self.pos += slen
        cls_count = self._uvarint()
        for _ in range(cls_count):
            cid = self._uvarint()
            gsid = self._uvarint()
            nf = self._uvarint()
            fields: List[Tuple[str, int, Optional[str]]] = []
            for _ in range(nf):
                fnsid = self._uvarint()
                ft = self.buf[self.pos]
                self.pos += 1
                ex = self.strings[self._uvarint()] if (ft & 0x80) else None
                fields.append((self.strings[fnsid], ft, ex))
            self.classes[cid] = (self.strings[gsid], fields)

    def _read_prim(self, ft: int) -> Any:
        pos = self.pos
        buf = self.buf
        if ft == 0x00:
            self.pos = pos + 1
            if buf[pos] != 0:
                raise ValueError(f".inoapp 空字段标记异常 pos={pos} val={hex(buf[pos])}")
            return None
        if ft == 0x01:
            self.pos = pos + 1
            return buf[pos] != 0
        if ft in (0x02, 0x03):
            self.pos = pos + 1
            return buf[pos]
        if ft == 0x04:
            self.pos = pos + 2
            return struct.unpack_from("<h", buf, pos)[0]
        if ft == 0x05:
            self.pos = pos + 4
            return struct.unpack_from("<f", buf, pos)[0]
        if ft == 0x06:
            self.pos = pos + 8
            return struct.unpack_from("<d", buf, pos)[0]
        if ft == 0x08:
            self.pos = pos + 4
            return struct.unpack_from("<i", buf, pos)[0]
        if ft == 0x09:
            self.pos = pos + 4
            return struct.unpack_from("<I", buf, pos)[0]
        if ft == 0x0A:
            self.pos = pos + 8
            return struct.unpack_from("<q", buf, pos)[0]
        if ft == 0x0B:
            self.pos = pos + 8
            return struct.unpack_from("<Q", buf, pos)[0]
        if ft in (0x0C, 0x0D):
            self.pos = pos + 2
            return struct.unpack_from("<H", buf, pos)[0]
        if ft == 0x0E:
            return self.strings[self._uvarint()]
        if ft == 0x0F:
            cid = self._uvarint()
            return self._read_object(cid)
        raise ValueError(f"未知 .inoapp 基本类型码 ft={hex(ft)} pos={pos}")

    def _read_tagged(self) -> Any:
        ft = self.buf[self.pos]
        self.pos += 1
        ex = self.strings[self._uvarint()] if (ft & 0x80) else None
        return self._read_field(ft, ex)

    def _read_field(self, ft: int, ex: Optional[str] = None) -> Any:
        if ft <= 0x0F:
            return self._read_prim(ft)
        if ft in (0x40, 0x81, 0x83):
            cnt = self._uvarint()
            eft = self.buf[self.pos]
            self.pos += 1
            eex = self.strings[self._uvarint()] if (eft & 0x80) else None
            if cnt == 0:
                return []
            if ex == "System.Byte" and eft in (0x02, 0x0D):
                out = self.buf[self.pos : self.pos + cnt]
                self.pos += cnt
                return out
            return [self._read_field(eft, eex) for _ in range(cnt)]
        if ft in (0x41, 0x82, 0x84):
            cnt = self._uvarint()
            return [self._read_tagged() for _ in range(cnt)]
        if ft in (0x42, 0x85):
            cnt = self._uvarint()
            kft = self.buf[self.pos]
            self.pos += 1
            kex = self.strings[self._uvarint()] if (kft & 0x80) else None
            vft = self.buf[self.pos]
            self.pos += 1
            vex = self.strings[self._uvarint()] if (vft & 0x80) else None
            if cnt == 0:
                return {}
            pairs = []
            hashable = True
            for _ in range(cnt):
                k = self._read_field(kft, kex)
                v = self._read_field(vft, vex)
                pairs.append((k, v))
                if isinstance(k, (dict, list)):
                    hashable = False
            return dict(pairs) if hashable else pairs
        if ft in (0x43, 0x86):
            cnt = self._uvarint()
            kft = self.buf[self.pos]
            self.pos += 1
            kex = self.strings[self._uvarint()] if (kft & 0x80) else None
            if cnt == 0:
                return {}
            pairs = []
            hashable = True
            for _ in range(cnt):
                k = self._read_field(kft, kex)
                v = self._read_tagged()
                pairs.append((k, v))
                if isinstance(k, (dict, list)):
                    hashable = False
            return dict(pairs) if hashable else pairs
        if ft == 0x80:
            return self.strings[self._uvarint()]
        raise ValueError(f"未知 .inoapp 复合类型码 ft={hex(ft)} ex={ex} pos={self.pos}")

    def _read_object(self, cid: int) -> Dict[str, Any]:
        guid, fields = self.classes[cid]
        obj: Dict[str, Any] = {"_guid": guid}
        for fn, ft, ex in fields:
            obj[fn] = self._read_field(ft, ex)
        return obj

    def parse(self) -> Dict[str, Any]:
        root = self._read_tagged()
        if not isinstance(root, dict):
            raise ValueError(".inoapp 根对象解析失败")
        return root


def _metadata(attributes, *keys):
    fields = {str(key).casefold().replace("_", ""): value for key, value in attributes.items()}
    for key in keys:
        value = fields.get(key.casefold())
        if isinstance(value, dict):
            value = value.get("Name") or value.get("name")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _solution_fields(data):
    """Decode only the four primitive protobuf wire types used in iFA solutions."""
    pos = 0

    def integer():
        nonlocal pos
        value = 0
        for shift in range(0, 70, 7):
            byte = data[pos]
            pos += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError("无效的 .fasln 变长整数")

    while pos < len(data):
        number, wire = divmod(integer(), 8)
        if not number or wire not in (0, 1, 2, 5):
            raise ValueError("无效的 .fasln 字段")
        if wire == 0:
            integer()
            continue
        size = integer() if wire == 2 else (8 if wire == 1 else 4)
        if pos + size > len(data):
            raise ValueError("不完整的 .fasln 字段")
        if wire == 2:
            yield number, data[pos:pos + size]
        pos += size


def solution_devices(data):
    # Field 3 carries an identifier inside a recorded path. Never join any
    # part of that value to a local path or use it to open another file.
    devices = {}
    try:
        for key, entry in _solution_fields(data):
            if key != 2:
                continue
            for field, record in _solution_fields(entry):
                if field != 2:
                    continue
                props = dict(_solution_fields(record))
                path = props.get(3, b"").decode("utf-8").strip().rstrip("/\\")
                ident = ntpath.basename(path).casefold()
                if not ident or ident in (".", "..") or "\0" in ident:
                    continue
                name = props.get(4, b"").decode("utf-8").strip() or ntpath.basename(path)
                if ident in devices and name != devices[ident]:
                    raise ValueError(".fasln 中存在相同标识的不同控制器")
                devices[ident] = name
    except (IndexError, UnicodeError) as exc:
        raise ValueError("汇川 .fasln 设备清单损坏") from exc
    return devices


def match_compiled_device(path, root, devices, reported, raw):
    """Return solution key and actual name before adding any UI qualifiers."""
    parents = path.parent.relative_to(root).parts
    if not devices:
        return "", reported
    key = next((p.casefold() for p in reversed(parents) if p.casefold() in devices), "")
    if not key and len(devices) == 1:
        key = next(iter(devices))
    if not key:
        # Some builds store only the application GUID in the directory.
        lower = raw.lower()
        matches = [k for k, name in devices.items()
                   if (reported and reported.casefold() == name.casefold())
                   or (re.fullmatch(r"[a-f0-9-]{36}", k) and k.encode() in lower)]
        if len(matches) != 1:
            raise ValueError(f"无法唯一匹配控制器 {'、'.join(devices.values())} 与 {path.name}，请直接选择 .inoapp")
        key = matches[0]
    expected = devices[key]
    if reported and reported.casefold() != expected.casefold():
        raise ValueError(f".inoapp 控制器 {reported} 与 .fasln 控制器 {expected} 不一致")
    return key, expected


def compiled_device_name(attributes):
    """Read all compiler aliases before accepting any solution/device hint."""
    names = {}
    for key, value in attributes.items():
        name = _metadata({key: value}, "DeviceName", "PLCName", "Device")
        if name:
            names.setdefault(name.casefold(), name)
    if len(names) > 1:
        raise ValueError(".inoapp 控制器元数据不一致")
    return next(iter(names.values()), "")


def _access(value):
    token = re.sub(r"[\s_/-]", "", str(value).casefold())
    return {
        "0": "readonly", "ro": "readonly", "r": "readonly", "read": "readonly",
        "1": "writeonly", "wo": "writeonly", "w": "writeonly", "write": "writeonly",
        "2": "readwrite", "3": "readwrite", "rw": "readwrite", "full": "readwrite",
        "fullaccess": "readwrite",
    }.get(token, token)


def _read_project_data(path, *, compiled):
    with (gzip.open if compiled else open)(path, "rb") as f:
        limit = int(os.environ.get("MCGS_IFA_MAX_BYTES", 512 * 1024 * 1024))
        if limit <= 0:
            raise ValueError("MCGS_IFA_MAX_BYTES 必须为正整数")
        raw = f.read(limit + 1)
        if len(raw) > limit:
            label = ".inoapp 解压数据" if compiled else ".fasln"
            raise ValueError(f"{label}过大，请调高 MCGS_IFA_MAX_BYTES")
    return raw


def load_model_from_inoapp(inoapp_path: str, device_name: str = "", project_name: str = "",
                           app_name: str = "") -> SymbolModel:
    """从 .inoapp 编译产物直接构建完整 SymbolModel（含库功能块、常量展开与精确偏移）。"""
    root = InoAppReader(_read_project_data(inoapp_path, compiled=True)).parse()
    reported = compiled_device_name(root)
    if device_name and reported and device_name.casefold() != reported.casefold():
        raise ValueError(f".inoapp 控制器 {reported} 与所选控制器 {device_name} 不一致")

    all_sigs: List[Dict[str, Any]] = [
        s for s in ((root.get("SignaturesArray") or []) + (root.get("GlobalSignaturesArray") or []))
        if isinstance(s, dict)
    ]
    sigs_by_id: Dict[int, Dict[str, Any]] = {s["CompiledId"]: s for s in all_sigs if "CompiledId" in s}

    # 收集所有编译期常量：key=(sig_id, var_id) 及 qualified name -> int
    const_by_id: Dict[Tuple[int, int], int] = {}
    const_by_name: Dict[str, int] = {}

    def eval_ast(expr: Any) -> int:
        if not isinstance(expr, dict):
            raise ValueError(f"无法求值的常量 AST: {expr!r}")
        g = expr.get("_guid", "").lower()
        if g == GUID_INT_LIT:
            v = int(expr.get("LongValue", 0))
            return -v if expr.get("Negative") else v
        if g == GUID_IDENT:
            sid = expr.get("SignatureId", -1)
            vid = expr.get("VariableId", -1)
            if (sid, vid) in const_by_id:
                return const_by_id[(sid, vid)]
            nm = (expr.get("Name") or "").lower()
            if nm in const_by_name:
                return const_by_name[nm]
            raise KeyError(f".inoapp 未找到常量标识符 sid={sid} vid={vid} name={nm!r}")
        if g == GUID_DOT:
            r = expr.get("Right") or {}
            sid = r.get("SignatureId", -1)
            vid = r.get("VariableId", -1)
            if (sid, vid) in const_by_id:
                return const_by_id[(sid, vid)]
            l = expr.get("Left") or {}
            qname = f"{l.get('Name', '')}.{r.get('Name', '')}".lower()
            if qname in const_by_name:
                return const_by_name[qname]
            raise KeyError(f".inoapp 未找到限定常量 {qname!r} (sid={sid}, vid={vid})")
        if g == GUID_BINOP:
            op = expr.get("Operator", "")
            ops = expr.get("Operands") or []
            if len(ops) == 1:
                v = eval_ast(ops[0])
                if op in ("Minus", "Negate"):
                    return -v
                if op == "Plus":
                    return +v
            if len(ops) == 2:
                lv, rv = eval_ast(ops[0]), eval_ast(ops[1])
                if op == "Plus":
                    return lv + rv
                if op == "Minus":
                    return lv - rv
                if op in ("Mult", "Mul"):
                    return lv * rv
                if op == "Div":
                    return lv // rv
                if op == "Mod":
                    return lv % rv
            raise ValueError(f"不支持的 .inoapp 常量运算符: {op} ({len(ops)} operands)")
        raise ValueError(f"不支持的 .inoapp 常量 AST GUID: {g}")

    # 预收集字面量常量（多轮迭代以支持常量依赖常量）
    pending_consts: List[Tuple[int, str, int, str, Any]] = []
    for s in all_sigs:
        sname = (s.get("NameExp") or {}).get("Name") or ""
        scid = s.get("CompiledId", -1)
        for v in s.get("VariableArray") or []:
            if not isinstance(v, dict):
                continue
            flag = str(v.get("Flag", ""))
            expr = v.get("Expression")
            if "Constant" in flag and isinstance(expr, dict):
                pending_consts.append((scid, sname, v.get("Id", -1), v.get("Name", ""), expr))

    while True:
        changed = False
        for scid, sname, vid, vname, expr in pending_consts:
            if (scid, vid) in const_by_id:
                continue
            try:
                val = eval_ast(expr)
                const_by_id[(scid, vid)] = val
                if sname:
                    const_by_name[f"{sname}.{vname}".lower()] = val
                const_by_name[vname.lower()] = val
                changed = True
            except Exception:
                pass
        if not changed:
            break

    stem = Path(inoapp_path).stem if isinstance(inoapp_path, (str, os.PathLike)) else ""
    build = re.fullmatch(r"([^.]+)\.(.+)\.[0-9a-f]{8}\.[0-9a-f]{8}", stem, re.I)
    model = SymbolModel(
        project_name=project_name or _metadata(root, "ProjectName", "SolutionName", "Project")
                     or (build[1] if build else stem),
        device_name=device_name or reported or (build[2] if build else stem),
        app_name=app_name or _metadata(root, "ApplicationName", "AppName", "Application", "Name")
                 or (build[2] if build else SymbolModel.app_name),
        code_id=str(root.get("GuidCodeId") or "00000000-0000-0000-0000-000000000000"),
        data_id=str(root.get("GuidDataId") or "00000000-0000-0000-0000-000000000000"),
        identity=str(root.get("ApplicationGuid") or "00000000-0000-0000-0000-000000000000"),
        source=f"inoapp:{inoapp_path}",
    )

    def resolve_inoapp_type(t: Any) -> Optional[TypeRef]:
        if not isinstance(t, dict):
            return None
        g = t.get("_guid", "").lower()
        if g in INOAPP_PRIM_GUIDS:
            return ("simple", INOAPP_PRIM_GUIDS[g], None)
        # New compiler types may expose their IEC name before their GUID is
        # known. Use the declared type, never infer a type from its byte size.
        simple = _metadata(t, "IecName", "TypeName", "Name").upper()
        if simple in SIMPLE_TYPE_SPECS and g not in (GUID_ARRAY, GUID_USERDEF):
            return ("simple", SIMPLE_TYPE_SPECS[simple][0], None)
        if g == GUID_STRING:
            sz_expr = t.get("SizeExpression")
            length = eval_ast(sz_expr) if isinstance(sz_expr, dict) else None
            return ("string", "STRING", length)
        if g == GUID_WSTRING:
            sz_expr = t.get("SizeExpression")
            length = eval_ast(sz_expr) if isinstance(sz_expr, dict) else None
            return ("string", "WSTRING", length)
        if g == GUID_ENUM:
            # 汇川 SymXmlHelper 将枚举展开为其底层基础整型（如 SYS_HC_ERROR -> T_INT）
            bt = resolve_inoapp_type(t.get("BaseType"))
            return bt or ("simple", "INT", None)
        if g == GUID_ALIAS:
            return resolve_inoapp_type(t.get("OrgType") or t.get("BaseType"))
        if g == GUID_SUBRANGE:
            return resolve_inoapp_type(t.get("BaseType"))
        if g == GUID_ARRAY:
            dims: List[Tuple[int, int]] = []
            for d in t.get("Dimensions") or []:
                lo = eval_ast(d["Lower"])
                hi = eval_ast(d["Upper"])
                dims.append((lo, hi))
            bt = resolve_inoapp_type(t.get("BaseType"))
            if bt is None:
                return None
            return ("array", tuple(dims), bt)
        if g == GUID_USERDEF:
            sid = t.get("SignatureId", -1)
            sig = sigs_by_id.get(sid)
            if sig is not None:
                orig_name = (sig.get("NameExp") or {}).get("Name") or (t.get("TypeDef") or {}).get("Name") or f"SIG_{sid}"
                # 检查是否为 Alias/Enum 签名
                ensure_userdef_from_sig(sig, orig_name)
                return ("userdef", orig_name.lower(), orig_name)
            td_name = (t.get("TypeDef") or {}).get("Name")
            if td_name and td_name.lower() in model.user_types:
                return ("userdef", td_name.lower(), td_name)
        return None

    def variable_type(v):
        try:
            return resolve_inoapp_type(v.get("Type"))
        except (KeyError, TypeError, ValueError, ArithmeticError, RecursionError) as exc:
            model.warnings.append(f"{v.get('Name')}: {exc}")
            return None

    def ensure_userdef_from_sig(sig: Dict[str, Any], orig_name: str) -> None:
        key = orig_name.lower()
        if key in model.user_types:
            return
        op = sig.get("Operator", "")
        if op == "FunctionBlock":
            pouclass = "FUNCTION_BLOCK"
        elif op == "Union":
            pouclass = "UNION"
        else:
            pouclass = "STRUCTURE"
        # 先占位防止自引用死循环
        placeholder = UserDefType(name=orig_name, pouclass=pouclass, members=[], size=int(sig.get("Size") or 0))
        model.user_types[key] = placeholder

        members: List[MemberDef] = []
        for v in sig.get("VariableArray") or []:
            if not isinstance(v, dict):
                continue
            attrs = v.get("Attributes")
            if not isinstance(attrs, dict) or "NetAccess" not in attrs:
                continue
            acc = _access(attrs["NetAccess"])
            tref = variable_type(v)
            if tref is None:
                model.warnings.append(f".inoapp 跳过无法解析类型的成员: {orig_name}.{v.get('Name')}")
                continue
            loc = v.get("Location") or {}
            boff = int(loc.get("Offset", 0)) if isinstance(loc, dict) else 0
            members.append(MemberDef(name=v["Name"], type_ref=tref, access=acc, byteoffset=boff))
        placeholder.members = members

    # 提取全部顶层容器（Program / VarGlobal）
    for s in all_sigs:
        op = s.get("Operator", "")
        if op not in ("Program", "VarGlobal"):
            continue
        cname = (s.get("NameExp") or {}).get("Name") or ""
        if not cname:
            continue
        sym_vars: List[VarDef] = []
        for v in s.get("VariableArray") or []:
            if not isinstance(v, dict):
                continue
            attrs = v.get("Attributes")
            if not isinstance(attrs, dict) or "NetAccess" not in attrs:
                continue
            acc = _access(attrs["NetAccess"])
            tref = variable_type(v)
            if tref is None:
                model.warnings.append(f".inoapp 跳过无法解析类型的变量: {cname}.{v.get('Name')}")
                continue
            loc = v.get("Location") or {}
            off = int(loc.get("Offset", 0)) if isinstance(loc, dict) else 0
            sym_vars.append(VarDef(name=v["Name"], type_ref=tref, access=acc, offset=off))
        if sym_vars:
            model.containers.append(
                ContainerDef(
                    name=cname,
                    kind="PRG" if op == "Program" else "GVL",
                    variables=sym_vars,
                )
            )

    return model


# ---------------------------------------------------------------------------
# 路径二：PLCopenXML 解析器（同时服务实时 iFA OpenApi 模式与离线 --plcopen 模式）
# ---------------------------------------------------------------------------
def _q(tag: str) -> str:
    return f"{{{PLCOPEN_NS}}}{tag}"


def _plcopen_permissions(var_el: ET.Element):
    # Both spellings can occur on one declaration. XML order is not a priority rule.
    return {_access(attr.get("value") or attr.text or "")
            for attr in var_el.findall(".//{*}attribute")
            if attr.get("name", "").strip().casefold() in ("symbol", "netaccess")}


def _get_plcopen_symbol_attr(var_el: ET.Element, *, warnings, path, kind="PRG") -> Optional[str]:
    access = _plcopen_permissions(var_el)
    if not access:
        return None
    known = {"readwrite", "readonly", "writeonly", "public"}
    if len(access) == 1 and access <= known:
        return next(iter(access))
    warnings.append(f"{kind} 导出权限未知或不一致，需核对变量 {path}")
    if kind != "PRG" and access <= known:
        # Retain a proven restriction for preview. Conflicting RO/WO grants
        # have no common operation and cannot be represented by one channel.
        limited = access & {"readonly", "writeonly"}
        if len(limited) == 1:
            return next(iter(limited))
    return None


def _get_plcopen_simple_init(var_el: ET.Element) -> Optional[str]:
    sv = var_el.find(f"{_q('initialValue')}/{_q('simpleValue')}")
    if sv is not None and "value" in sv.attrib:
        return sv.attrib["value"].strip()
    return None


def plcopen_targets(root: ET.Element):
    """Index a namespace-stripped document before reading any declarations."""
    configurations = list(root.iter("configuration"))
    resources = set(root.iter("resource"))
    targets, seen = {}, set()
    for config in configurations or [root]:
        if config is not root and len(list(config.iter("configuration"))) != 1:
            raise ValueError("PLCopen 控制器配置嵌套，无法确定变量归属")
        name = _metadata(config.attrib, "name") if config is not root else ""
        nested = list(config.iter("resource"))
        resources.difference_update(nested)
        for resource in nested or [None]:
            sub = _metadata(resource.attrib, "name") if resource is not None else ""
            if resource is not None and len(list(resource.iter("resource"))) != 1:
                raise ValueError("PLCopen 资源嵌套，无法确定变量归属")
            if len(nested) > 1:
                if not sub:
                    raise ValueError("PLCopen 多资源缺少资源名称")
                cpu = f"{name}/{sub}" if name else sub
            else:
                cpu = name or sub
            if (not cpu and len(configurations) > 1) or cpu.casefold() in seen:
                raise ValueError(f"PLCopen 控制器名称缺失或重复：{cpu!r}")
            seen.add(cpu.casefold())
            targets[cpu] = (config, resource)
    if resources:
        raise ValueError("PLCopen 资源不属于任何控制器配置")
    return targets


def select_plcopen_scope(root: ET.Element, device_name: str = "", *, instances=None,
                         issues=None, unresolved=None) -> Tuple[str, bool]:
    """Prune a private tree and report the selected CPU and whether it shares the source."""
    targets = plcopen_targets(root)
    requested = (device_name or "").strip()
    if not requested and len(targets) > 1:
        raise ValueError(f"PLCopen 有多个控制器，请明确选择：{'、'.join(targets)}")
    multi = len(targets) > 1
    cpu = next((key for key in targets if not key or not requested or key.casefold() == requested.casefold()), None)
    if cpu is None:
        raise ValueError(f"PLCopen 未找到控制器 {requested}，可选：{'、'.join(targets)}")
    config, resource = targets[cpu]
    shared_config = sum(parent is config for parent, _ in targets.values()) > 1
    all_refs = {_metadata(node.attrib, "typeName").casefold() for node in root.iter("pouInstance")}
    for parent in root.iter():
        parent[:] = [child for child in parent if child.tag not in ("configuration", "resource")
                     or child is config or child is resource]
    # Configuration globals belong to all its resources. Project-level GVLs
    # have no such owner in a multi-controller export.
    owner = resource if config is root and resource is not None else config
    owned = set(owner.iter())
    if multi and any(group not in owned for group in root.iter("globalVars")):
        raise ValueError("PLCopen 多控制器工程中存在归属不明的全局变量表")

    # A configuration's program declarations may also be shared by several
    # resources. Resolve shared declarations through the selected task only.
    local = set(resource.iter()) if shared_config else owned
    issues = [] if issues is None else issues
    references, types = {}, {}
    owners = {}
    ambiguous = set()
    for instance in root.iter("pouInstance"):
        if multi and instance not in local:
            raise ValueError("PLCopen 程序实例无法唯一归属到所选资源")
        typename = _metadata(instance.attrib, "typeName")
        key = typename.casefold()
        if not key:
            raise ValueError("PLCopen 程序实例缺少类型，无法确定声明归属")
        types.setdefault(key, typename)
        instance_name = _metadata(instance.attrib, "name")
        identity = (instance_name or typename).casefold()
        if owners.setdefault(identity, key) != key:
            issues.append(f"PLCopen 程序实例 {instance_name} 对应多个程序类型")
            ambiguous.add(identity)
        # A task and its resource may both list the same logical instance.
        references.setdefault(key, {}).setdefault(identity, instance_name)
    declarations = {}
    for pou in root.findall(".//pous/pou"):
        if pou.get("pouType") == "program":
            declarations.setdefault(pou.get("name", "").casefold(), []).append(pou)
    for key, uses in references.items():
        matches = declarations.get(key, ())
        if len(matches) != 1 or len(matches[0].findall("interface")) != 1:
            issues.append(f"PLCopen 程序声明或接口缺失、重复: {types[key]} ({', '.join(uses.values())})")
            ambiguous.update(uses)
        elif not all(uses.values()):
            issues.append(f"PLCopen 程序实例缺少名称: {key}")
    if unresolved is not None:
        for key, uses in references.items():
            unresolved.extend({"program_type": types[key], "instance": instance}
                              for identity, instance in uses.items() if identity in ambiguous or not instance)
    for group in root.iter("pous"):
        for pou in list(group.findall("pou")):
            if pou.get("pouType") != "program":
                continue
            name = pou.get("name", "")
            key = name.casefold()
            # An instance is the same symbol with or without sibling CPUs.
            # Keep the declaration name for a legacy, uninstantiated local POU.
            if key not in references and (pou in local or not multi and not references):
                continue
            if multi and key not in all_refs and any(_plcopen_permissions(v) for v in pou.iter("variable")):
                raise ValueError(f"PLCopen 程序 {name} 缺少可归属的控制器实例")
            group.remove(pou)
            for identity, instance in references.get(key, {}).items():
                if identity in ambiguous:
                    continue
                declaration = ET.SubElement(group, "pou", {**pou.attrib, "name": instance or name})
                declaration.extend(pou)
                if instances is not None and instance:
                    instances.append({"program_type": name, "instance": instance})
    return cpu or requested, multi


def load_model_from_plcopen_xml(
    xml_text: str,
    *,
    device_name: str = "",
    project_name: str = "",
    app_name: str = "",
    inoapp_model: Optional[SymbolModel] = None,
    source_label: str = "plcopen",
) -> SymbolModel:
    """解析标准 PLCopenXML (tc6_0201) 构建 SymbolModel，支持多段 GVL、常量表达式数组、结构体/枚举/别名/联合体。"""
    root = ET.fromstring(xml_text.lstrip("\ufeff"))
    if root.tag.rsplit("}", 1)[-1].casefold() != "project":
        raise ValueError("需要 PLCopen XML 工程")
    # TC6 revisions and namespace-free exports describe the same elements.
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    instances, issues, unresolved = [], [], []
    device_name, multi_controller = select_plcopen_scope(
        root, device_name, instances=instances, issues=issues, unresolved=unresolved)
    if device_name and inoapp_model and inoapp_model.device_name.casefold() != device_name.casefold():
        raise ValueError("PLCopen 与 .inoapp 控制器不一致，不能补充类型或偏移")
    for node in root.iter():
        node.tag = _q(node.tag.rsplit("}", 1)[-1])
    header = root.find(_q("contentHeader"))
    metadata = dict(root.attrib)
    if header is not None:
        metadata.update(header.attrib)
    for info in root.iter(_q("ProjectInfo")):
        metadata.update(info.attrib)
    for node in root.iter():
        kind = node.tag.rsplit("}", 1)[-1].casefold()
        if kind in ("application", "device", "configuration"):
            value = _metadata(node.attrib, "Name")
            if value:
                metadata.setdefault("ApplicationName" if kind == "application" else "DeviceName", value)
        elif kind in ("property", "attribute"):
            key = _metadata(node.attrib, "name").casefold()
            if key in ("applicationname", "appname", "projectname", "devicename"):
                metadata.setdefault(key, _metadata(node.attrib, "value") or node.text)
    project_name = (project_name or _metadata(metadata, "ProjectName", "SolutionName", "Name")
                    or (inoapp_model.project_name if inoapp_model else ""))
    app_name = (app_name or _metadata(metadata, "ApplicationName", "AppName", "Application")
                or (inoapp_model.app_name if inoapp_model else "") or SymbolModel.app_name)
    identified_device = device_name or _metadata(metadata, "DeviceName", "PlcName", "Device")
    device_name = (identified_device
                   or (inoapp_model.device_name if inoapp_model else "") or project_name or app_name)
    # Iterate each global declaration once, including resource-scoped GVLs.
    global_groups = []
    def globals_under(parent):
        for child in parent:
            if child.tag == _q("globalVars") and child.get("name"):
                global_groups.append(child)
            elif child.tag != _q("variable"):
                globals_under(child)
    globals_under(root)

    # 1. 收集所有全局常量与枚举值（用于展开数组边界表达式）
    constants: Dict[str, int] = {}
    enum_base_types: Dict[str, str] = {}   # lower_name -> base simple type ("INT" 等)
    alias_type_els: Dict[str, ET.Element] = {}  # lower_name -> <baseType> 子节点
    struct_defs_raw: Dict[str, Tuple[str, str, ET.Element]] = {}  # lower_name -> (orig_name, pouclass, elem)

    # 1a. 解析 dataTypes (struct / enum / union / alias / subrange)
    for dt in root.findall(f".//{_q('dataTypes')}/{_q('dataType')}"):
        dt_name = dt.attrib["name"]
        dt_key = dt_name.lower()
        if dt_key in struct_defs_raw or dt_key in alias_type_els or dt_key in enum_base_types:
            raise ValueError(f"PLCopen 数据类型声明不唯一：{dt_name}")
        bt = dt.find(_q("baseType"))
        if bt is None or len(list(bt)) == 0:
            continue
        child = list(bt)[0]
        ctag = child.tag.replace(f"{{{PLCOPEN_NS}}}", "")
        if ctag == "struct":
            struct_defs_raw[dt_key] = (dt_name, "STRUCTURE", child)
        elif ctag == "union":
            struct_defs_raw[dt_key] = (dt_name, "UNION", child)
        elif ctag == "enum":
            # 解析枚举底层整型与各枚举常量值
            base_el = child.find(_q("baseType"))
            base_simple = "INT"
            if base_el is not None and len(list(base_el)) > 0:
                btag = list(base_el)[0].tag.replace(f"{{{PLCOPEN_NS}}}", "").upper()
                if btag in SIMPLE_TYPE_SPECS:
                    base_simple = SIMPLE_TYPE_SPECS[btag][0]
            enum_base_types[dt_key] = base_simple
            next_val = 0
            for val_el in child.findall(f"./{_q('values')}/{_q('value')}"):
                vname = val_el.attrib.get("name", "")
                if "value" in val_el.attrib and val_el.attrib["value"].strip() != "":
                    try:
                        next_val = int(val_el.attrib["value"].strip(), 0)
                    except ValueError:
                        pass
                if vname:
                    constants[f"{dt_name}.{vname}"] = next_val
                    constants.setdefault(vname, next_val)
                next_val += 1
        else:
            # 别名 / 子界 / 数组别名等
            alias_type_els[dt_key] = child

    # 1b. 解析用户 FunctionBlock POU（如果用户把自定义 FB 实例设为 public 也可展开）
    user_fb_raw: Dict[str, Tuple[str, ET.Element]] = {}
    pous = root.findall(f".//{_q('pous')}/{_q('pou')}")
    for pou in pous:
        if pou.attrib.get("pouType") == "functionBlock":
            pname = pou.attrib["name"]
            iface = pou.find(_q("interface"))
            if iface is not None:
                if pname.lower() in user_fb_raw:
                    raise ValueError(f"PLCopen 功能块声明不唯一：{pname}")
                user_fb_raw[pname.lower()] = (pname, iface)

    # 1c. 收集全部 GVL 常量（含多段嵌套 <globalVars constant="true">）
    pending_const_exprs: List[Tuple[str, str, str]] = []
    const_names = set()
    for gv in global_groups:
        gname = gv.attrib.get("name", "")
        # 收集直接和嵌套的 globalVars 块
        blocks = [gv] + gv.findall(f".//{_q('globalVars')}")
        for blk in blocks:
            is_const = blk.attrib.get("constant", "").lower() == "true"
            for v in blk.findall(_q("variable")):
                vname = v.attrib["name"]
                if is_const:
                    key = (gname.casefold(), vname.casefold())
                    if key in const_names:
                        raise ValueError(f"PLCopen 常量声明不唯一：{gname}.{vname}")
                    const_names.add(key)
                    init_s = _get_plcopen_simple_init(v)
                    if init_s is not None:
                        pending_const_exprs.append((gname, vname, init_s))

    # 多轮求值常量（支持常量间相互引用）
    while True:
        changed = False
        for gname, vname, expr_s in pending_const_exprs:
            qkey = f"{gname}.{vname}" if gname else vname
            if qkey in constants:
                continue
            try:
                val = eval_const_expr(expr_s, constants)
                constants[qkey] = val
                constants.setdefault(vname, val)
                changed = True
            except Exception:
                pass
        if not changed:
            break

    model = SymbolModel(
        project_name=project_name,
        device_name=device_name,
        app_name=app_name,
        code_id=inoapp_model.code_id if inoapp_model else "00000000-0000-0000-0000-000000000000",
        data_id=inoapp_model.data_id if inoapp_model else "00000000-0000-0000-0000-000000000000",
        identity=inoapp_model.identity if inoapp_model else "00000000-0000-0000-0000-000000000000",
        source=source_label,
        multi_controller=multi_controller,
        program_instances=instances,
        unresolved_program_instances=unresolved,
        program_scope_verified=bool(identified_device) and not issues,
        warnings=issues,
    )

    # 预先建表：从 .inoapp 获取顶层变量精确 offset（仅在存在同名变量时作为参考）
    inoapp_var_offsets: Dict[Tuple[str, str], int] = {}
    if inoapp_model is not None:
        for c in inoapp_model.containers:
            for v in c.variables:
                inoapp_var_offsets[(c.name.lower(), v.name.lower())] = v.offset

    def resolve_type_elem(type_child: ET.Element, depth: int = 0) -> Optional[TypeRef]:
        if depth > int(os.environ.get("MCGS_IFA_MAX_DEPTH", 128)):
            return None
        tag = type_child.tag.replace(f"{{{PLCOPEN_NS}}}", "")
        utag = tag.upper()
        if utag in SIMPLE_TYPE_SPECS:
            return ("simple", SIMPLE_TYPE_SPECS[utag][0], None)
        if utag == "STRING":
            ln = type_child.attrib.get("length")
            return ("string", "STRING", int(ln) if ln else None)
        if utag == "WSTRING":
            ln = type_child.attrib.get("length")
            return ("string", "WSTRING", int(ln) if ln else None)
        if tag in ("enum", "subrange", "subrangeSigned", "subrangeUnsigned"):
            bt = type_child.find(_q("baseType"))
            if bt is not None and len(list(bt)) > 0:
                return resolve_type_elem(list(bt)[0], depth + 1)
            return ("simple", "INT", None)
        if tag == "array":
            dims: List[Tuple[int, int]] = []
            for d in type_child.findall(_q("dimension")):
                lo = eval_const_expr(d.attrib["lower"], constants)
                hi = eval_const_expr(d.attrib["upper"], constants)
                dims.append((lo, hi))
            bt = type_child.find(_q("baseType"))
            if bt is None or len(list(bt)) == 0:
                return None
            base_ref = resolve_type_elem(list(bt)[0], depth + 1)
            if base_ref is None:
                return None
            if not dims or any(lo > hi for lo, hi in dims):
                return None
            return ("array", tuple(dims), base_ref)
        if tag == "derived":
            dname = type_child.attrib["name"].strip()
            dkey = dname.lower()
            if dname.upper() in SIMPLE_TYPE_SPECS:
                return ("simple", SIMPLE_TYPE_SPECS[dname.upper()][0], None)
            if dkey in enum_base_types:
                return ("simple", enum_base_types[dkey], None)
            if dkey in alias_type_els:
                return resolve_type_elem(alias_type_els[dkey], depth + 1)
            # 1) 用户结构体 / 联合体
            if dkey in struct_defs_raw:
                ensure_userdef_from_plcopen(dkey)
                orig_name = struct_defs_raw[dkey][0]
                return ("userdef", dkey, orig_name)
            # 2) 用户自定义功能块
            if dkey in user_fb_raw:
                ensure_user_fb_from_plcopen(dkey)
                orig_name = user_fb_raw[dkey][0]
                return ("userdef", dkey, orig_name)
            # 3) 从关联 .inoapp 解析系统/外部库功能块或结构体（例如 SysHC_ModbusRtuSlaveDiagnose）
            if inoapp_model is not None and dkey in inoapp_model.user_types:
                copy_userdef_from_inoapp(dkey)
                orig_name = inoapp_model.user_types[dkey].name
                return ("userdef", dkey, orig_name)
            # 4) 内置系统库功能块兜底（工程尚未编译无 .inoapp 时）
            if dkey in BUILTIN_SYSTEM_FBS:
                ensure_builtin_fb(dkey)
                orig_name = BUILTIN_SYSTEM_FBS[dkey]["name"]
                return ("userdef", dkey, orig_name)
            model.warnings.append(f"未找到外部/库类型定义: {dname}")
            return None
        return None

    def copy_userdef_from_inoapp(dkey: str) -> None:
        if dkey in model.user_types or inoapp_model is None:
            return
        src = inoapp_model.user_types[dkey]
        model.user_types[dkey] = src
        # 递归复制它引用的任何子 UserDef
        def _walk_ref(tr: TypeRef) -> None:
            if tr[0] == "array":
                _walk_ref(tr[2])
            elif tr[0] == "userdef":
                sub_k = tr[1]
                if sub_k not in model.user_types and sub_k in inoapp_model.user_types:
                    copy_userdef_from_inoapp(sub_k)
        for m in src.members:
            _walk_ref(m.type_ref)

    def ensure_builtin_fb(dkey: str) -> None:
        if dkey in model.user_types:
            return
        spec = BUILTIN_SYSTEM_FBS[dkey]
        members = [
            MemberDef(name=mn, type_ref=mtr, access=macc, byteoffset=mbo)
            for mn, mtr, macc, mbo in spec["members"]
        ]
        model.user_types[dkey] = UserDefType(
            name=spec["name"],
            pouclass=spec["pouclass"],
            members=members,
            size=spec["size"],
        )

    def declared_type(element):
        try:
            return resolve_type_elem(element)
        except (KeyError, TypeError, ValueError, ArithmeticError, SyntaxError, RecursionError) as exc:
            model.warnings.append(f"类型或数组边界未解析: {exc}")
            return None

    def ensure_userdef_from_plcopen(dkey: str) -> None:
        if dkey in model.user_types:
            return
        orig_name, pouclass, struct_el = struct_defs_raw[dkey]
        ud = UserDefType(name=orig_name, pouclass=pouclass, members=[])
        model.user_types[dkey] = ud

        raw_vars = struct_el.findall(_q("variable"))
        has_any_symbol = any(_plcopen_permissions(v) for v in raw_vars)
        members: List[MemberDef] = []
        for v in raw_vars:
            sym = _get_plcopen_symbol_attr(v, warnings=model.warnings, path=f"{orig_name}.{v.get('name')}", kind="UDT")
            if has_any_symbol and sym is None:
                continue
            t_el = v.find(_q("type"))
            tref = declared_type(t_el[0]) if t_el is not None and len(t_el) else None
            if tref is None:
                model.warnings.append(f"跳过结构体不可解析成员: {orig_name}.{v.attrib['name']}")
                continue
            acc = sym or ("public" if tref[0] in ("userdef", "array") else "readwrite")
            members.append(MemberDef(name=v.attrib["name"], type_ref=tref, access=acc))
        ud.members = members

    def ensure_user_fb_from_plcopen(dkey: str) -> None:
        if dkey in model.user_types:
            return
        orig_name, iface = user_fb_raw[dkey]
        ud = UserDefType(name=orig_name, pouclass="FUNCTION_BLOCK", members=[])
        model.user_types[dkey] = ud
        members: List[MemberDef] = []
        for grp in iface:
            gtag = grp.tag.replace(f"{{{PLCOPEN_NS}}}", "")
            if gtag not in ("inputVars", "outputVars", "inOutVars", "localVars"):
                continue
            for v in grp.findall(_q("variable")):
                sym = _get_plcopen_symbol_attr(v, warnings=model.warnings, path=f"{orig_name}.{v.get('name')}", kind="FB")
                if sym is None:
                    continue
                t_el = v.find(_q("type"))
                tref = declared_type(t_el[0]) if t_el is not None and len(t_el) else None
                if tref is None:
                    model.warnings.append(f"跳过 FB 不可解析成员: {orig_name}.{v.attrib['name']}")
                    continue
                members.append(MemberDef(name=v.attrib["name"], type_ref=tref, access=sym))
        ud.members = members

    # 2. 收集全部带 symbol 属性的顶层容器（Program POUs + GVLs）
    # 2a. Program POUs（如 从站状态）
    for pou in pous:
        if pou.attrib.get("pouType") != "program":
            continue
        pname = pou.attrib["name"]
        interfaces = pou.findall(_q("interface"))
        if len(interfaces) != 1:
            model.warnings.append(f"PLCopen 程序接口缺失或重复: {pname}")
            continue
        iface = interfaces[0]
        sym_vars: List[VarDef] = []
        names = {}
        for var in iface.findall(f"*/{_q('variable')}"):
            key = var.attrib["name"].casefold()
            names[key] = names.get(key, 0) + 1
        for grp in iface:
            for v in grp.findall(_q("variable")):
                vname = v.attrib["name"]
                if names[vname.casefold()] != 1:
                    model.warnings.append(f"跳过 PRG 重复变量: {pname}.{vname}")
                    continue
                sym = _get_plcopen_symbol_attr(v, warnings=model.warnings, path=f"{pname}.{vname}")
                if sym is None:
                    continue
                t_el = v.find(_q("type"))
                tref = declared_type(t_el[0]) if t_el is not None and len(t_el) else None
                if tref is None:
                    model.warnings.append(f"跳过 PRG 不可解析变量: {pname}.{vname}")
                    continue
                off = inoapp_var_offsets.get((pname.lower(), vname.lower()), 0)
                sym_vars.append(VarDef(name=vname, type_ref=tref, access=sym, offset=off,
                                       logical_address=v.get("address")))
        if sym_vars:
            model.containers.append(ContainerDef(name=pname, kind="PRG", variables=sym_vars))

    # 2b. GVLs（含嵌套多段 <globalVars>，如 系统、配方数据）
    for gv in global_groups:
        gname = gv.attrib.get("name", "")
        if not gname:
            continue
        sym_vars = []
        seen_names = set()
        # 顺序遍历直接子节点以及嵌套在 addData 里的其余 globalVars 块
        for v in gv.findall(f".//{_q('variable')}"):
            vname = v.attrib["name"]
            key = vname.casefold()
            if key in seen_names:
                model.warnings.append(f"跳过 GVL 重复变量: {gname}.{vname}")
                continue
            seen_names.add(key)
            sym = _get_plcopen_symbol_attr(v, warnings=model.warnings, path=f"{gname}.{vname}", kind="GVL")
            if sym is None:
                continue
            t_el = v.find(_q("type"))
            tref = declared_type(t_el[0]) if t_el is not None and len(t_el) else None
            if tref is None:
                model.warnings.append(f"跳过 GVL 不可解析变量: {gname}.{vname}")
                continue
            off = inoapp_var_offsets.get((gname.lower(), vname.lower()), 0)
            sym_vars.append(VarDef(name=vname, type_ref=tref, access=sym, offset=off,
                                   logical_address=v.get("address")))
        if sym_vars:
            model.containers.append(ContainerDef(name=gname, kind="GVL", variables=sym_vars))

    names = [c.name.casefold() for c in model.containers]
    if len(set(names)) != len(names):
        raise ValueError("PLCopen 所选控制器包含重名的 GVL 或程序实例，无法唯一解析符号")
    return model


# ---------------------------------------------------------------------------
# 路径三：实时 iFA OpenApi 客户端封装（严格只读 RPC）
# ---------------------------------------------------------------------------
def _check_ifa_acl(owner, grants, trusted, *, direct):
    # DELETE, WRITE_DAC, WRITE_OWNER, generic write/all, write EA/attributes,
    # and DELETE_CHILD. Creating siblings matters in the DLL search directory.
    unsafe = 0x500D0150 | (0x06 if direct else 0)
    if owner not in trusted or any(sid not in trusted and mask & unsafe for sid, mask in grants):
        raise ValueError("iFA 工具路径的所有者不可信或其他用户具有写入权限")


def _lock_windows_ifa(path, stack):
    """Pin each component without following links. Keep the image read-only through launch."""
    import ctypes as ct
    from ctypes import wintypes as wt

    kernel = ct.WinDLL("kernel32", use_last_error=True)
    security = ct.WinDLL("advapi32", use_last_error=True)
    ptr, ref = ct.c_void_p, ct.byref
    kernel.CreateFileW.restype = wt.HANDLE
    kernel.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ptr, wt.DWORD, wt.DWORD, wt.HANDLE]
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    kernel.LocalFree.argtypes = [ptr]
    security.GetSecurityInfo.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD, ptr, ptr, ptr, ptr, ptr]

    def check(ok):
        if not ok:
            raise ct.WinError(ct.get_last_error())

    def sid_text(sid):
        result = wt.LPWSTR()
        check(security.ConvertSidToStringSidW(sid, ref(result)))
        try:
            return result.value
        finally:
            kernel.LocalFree(result)

    # Process token, not the thread identity or a username from the environment.
    token, size, elevated = wt.HANDLE(-4), wt.DWORD(), wt.DWORD()
    check(security.GetTokenInformation(token, 20, ref(elevated), 4, ref(size)))  # TokenElevation
    trusted = {"S-1-5-18", "S-1-5-32-544",  # SYSTEM, Administrators, TrustedInstaller
               "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"}
    if not elevated.value:
        user = ct.create_string_buffer(256)
        check(security.GetTokenInformation(token, 1, user, len(user), ref(size)))  # TokenUser
        trusted.add(sid_text(ptr.from_buffer(user)))

    def grants(acl):
        count = ct.c_ushort.from_address(acl.value + 4).value  # ACL.AceCount
        for i in range(count):
            ace = ptr()
            check(security.GetAce(acl, i, ref(ace)))
            kind, flags, length, mask = struct.unpack("<BBHI", ct.string_at(ace, 8))
            if flags & 0x08 or kind == 1:  # INHERIT_ONLY_ACE or ACCESS_DENIED_ACE
                continue
            if kind != 0 or length < 16:
                raise ValueError("无法确认 iFA 工具路径的访问控制项")
            yield sid_text(ptr(ace.value + 8)), mask  # ACCESS_ALLOWED_ACE.SidStart

    device = ct.create_unicode_buffer(1024)
    if (not kernel.QueryDosDeviceW(path.drive, device, len(device))
            or not re.fullmatch(r"\\Device\\HarddiskVolume\d+", device.value, re.I)
            or kernel.GetDriveTypeW(path.anchor) != 3):
        raise ValueError("iFA 工具必须位于本机固定卷，禁止映射盘及替代盘符")
    for part in (*reversed(path.parents), path):
        # OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT.
        image = part == path
        handle = kernel.CreateFileW(str(part), 0x80000000 if image else 0x20080,
                                    1 if image else 3, None, 3, 0x02200000, None)
        check(handle not in (None, wt.HANDLE(-1).value))
        stack.callback(kernel.CloseHandle, handle)
        attrs = (wt.DWORD * 2)()
        check(kernel.GetFileInformationByHandleEx(wt.HANDLE(handle), 9, ref(attrs), ct.sizeof(attrs)))
        if attrs[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT or bool(attrs[0] & stat.FILE_ATTRIBUTE_DIRECTORY) == image:
            raise ValueError("禁止 iFA 工具路径重解析或类型不符")
        owner, acl, desc = ptr(), ptr(), ptr()
        error = security.GetSecurityInfo(handle, 1, 5, ref(owner), None, ref(acl), None, ref(desc))
        if error:
            raise ct.WinError(error)
        try:
            if not owner or not acl:
                raise ValueError("iFA 工具路径没有可验证的所有者或 DACL")
            _check_ifa_acl(sid_text(owner), grants(acl), trusted, direct=part in (path, path.parent))
        finally:
            kernel.LocalFree(desc)


@contextmanager
def _verified_ifa_tool(explicit=None):
    value = os.fspath(explicit or os.environ.get("MCGS_IFA_TOOL") or "")
    path = Path(value)
    if (not path.is_absolute() or value.replace("/", "\\").startswith("\\\\")
            or ":" in str(path)[len(path.drive):] or "\0" in value
            or any(part in (".", "..") for part in re.split(r"[/\\]", value))
            or any(part.endswith((" ", ".")) for part in path.parts)
            or path.name.casefold() != "ifa接口工具.exe"):
        raise ValueError("请通过 MCGS_IFA_TOOL 或 --ifa-tool 指定本机 iFA接口工具.exe 绝对路径")
    # A path (even from the local environment) is only a candidate. The
    # expected release digest is never read from a binding, CLI or sidecar.
    expected = os.environ.get("MCGS_IFA_TOOL_SHA256", "")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
        raise ValueError("请由进程所有者配置可信发布摘要 MCGS_IFA_TOOL_SHA256")
    with ExitStack() as stack:
        if os.name == "nt":
            _lock_windows_ifa(path, stack)
        else:
            for part in (*reversed(path.parents), path):
                info = part.lstat()
                if (stat.S_ISLNK(info.st_mode) or info.st_uid not in (0, os.geteuid())
                        or info.st_mode & 0o022 and not (part not in (path, path.parent)
                                                        and info.st_mode & stat.S_ISVTX)):
                    raise ValueError("iFA 工具路径重定向或可被其他用户修改")
        if path.resolve(strict=True) != path:
            raise ValueError("禁止 iFA 工具路径重定向")
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("iFA 工具必须是普通文件，禁止硬链接")
        with path.open("rb") as stream:
            if (not os.path.samestat(info, os.fstat(stream.fileno()))
                    or hashlib.file_digest(stream, "sha256").hexdigest() != expected.lower()):
                raise ValueError("iFA 工具身份或 SHA-256 与所有者配置的发布摘要不符")
            yield str(path)


def configured_ifa_tool(explicit=None) -> str:
    """Validate during command construction and again inside the actual launcher."""
    with _verified_ifa_tool(explicit) as tool:
        return tool


def _run_ifa_cli(ifa_tool: str, args: List[str], addr: str, timeout: int = 120) -> str:
    if args not in (["devices"], ["summary"]) and not (
            len(args) == 3 and args[:2] == ["call", "GetPlcNodeItemsToXml"]):
        raise ValueError("仅支持 iFA 设备、摘要与符号只读查询")
    target = urlsplit(addr)
    if (target.scheme not in ("http", "https") or not target.hostname or target.port == 0
            or target.username is not None or target.fragment or target.netloc.endswith(":")
            or re.search(r"[\s\\\x00-\x1f\x7f]", addr)):
        raise ValueError("无效的 iFA OpenApi HTTP 或 HTTPS 地址")
    with _verified_ifa_tool(ifa_tool) as resolved:
        cmd = [resolved, *args, "--addr", addr, "--timeout", str(timeout)]
        env = {key: os.environ[key] for key in ("TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA")
               if key in os.environ}
        if os.name == "nt":
            import ctypes as ct
            windows = ct.create_unicode_buffer(32768)
            if not 0 < ct.windll.kernel32.GetSystemWindowsDirectoryW(windows, len(windows)) < len(windows):
                raise ValueError("无法确定系统目录，拒绝启动 iFA 工具")
            env["SystemRoot"] = env["WINDIR"] = windows.value
        env["PATH"] = ""
        proc = subprocess.run(cmd, executable=resolved, cwd=Path(resolved).parent, env=env, capture_output=True, text=True,
                              encoding="utf-8-sig", errors="replace", timeout=timeout + 5,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0:
        raise RuntimeError(f"iFA 接口调用失败 ({' '.join(args)}): rc={proc.returncode} {proc.stderr.strip()} {proc.stdout.strip()}")
    return proc.stdout


def find_latest_inoapp_in_project(project_dir: str, device_name: Optional[str] = None) -> Optional[str]:
    """Select a build within the supplied project, never a sibling application's newest file."""
    return _project_build(project_dir, device_name)[0]


def _project_build(project_dir, device_name):
    root = Path(project_dir).resolve(strict=True)
    selected = root if root.is_file() else None
    if selected:
        root = root.parent
    limit = int(os.environ.get("MCGS_IFA_SCAN_ENTRIES", 250_000))
    pending, visited, builds, solutions = [root], set(), {}, {}
    while pending:
        folder = pending.pop()
        if folder in visited:
            continue
        visited.add(folder)
        with os.scandir(folder) as entries:
            for entry in entries:
                limit -= 1
                if limit < 0:
                    raise ValueError("汇川目录过大，请指定子目录或调高 MCGS_IFA_SCAN_ENTRIES")
                if not entry.is_dir() and not entry.name.casefold().endswith((".inoapp", ".fasln")):
                    continue
                path = Path(entry.path).resolve()
                if not path.is_relative_to(root):
                    continue
                if entry.is_dir():
                    pending.append(path)
                elif entry.is_file() and path.suffix.casefold() == ".fasln":
                    if not selected or path == selected or path.parent != root:
                        solutions.setdefault(path.parent, set()).add(path)
                elif entry.is_file() and path.suffix.casefold() == ".inoapp":
                    match = re.fullmatch(r"[^.]+\.(.+)\.[0-9a-f]{8}\.[0-9a-f]{8}", path.stem, re.I)
                    app = match[1] if match else path.stem
                    key = path.parent, app.casefold()
                    builds[key] = max(builds.get(key, ()), (entry.stat().st_mtime_ns, path))
    devices, candidates = {}, []
    for (folder, app), (_, path) in builds.items():
        owner = next((p for p in path.parents if p in solutions), root)
        if selected and owner != root:
            continue
        if owner not in devices:
            choices = solutions.get(owner, set())
            if len(choices) > 1:
                raise ValueError("同一目录有多个汇川解决方案，请直接选择 .fasln")
            devices[owner] = solution_devices(_read_project_data(next(iter(choices)), compiled=False)) if choices else {}
        raw = _read_project_data(path, compiled=True)
        reported = compiled_device_name(InoAppReader(raw).parse())
        _, expected = match_compiled_device(path, owner, devices[owner], reported, raw)
        if device_name and device_name.casefold() not in (
                {expected.casefold()} if expected else {part.casefold() for part in (*folder.relative_to(root).parts, app)}):
            continue
        candidates.append((str(path), expected or device_name))
    if len(candidates) > 1:
        raise ValueError("检测到多个控制器或应用，请指定 --device-name 或 --inoapp 文件")
    return candidates[0] if candidates else (None, None)


def load_model_from_live_ifa(
    addr: str,
    ifa_tool: str,
    device_id: Optional[str] = None,
    explicit_inoapp: Optional[str] = None,
    use_inoapp_enrichment: bool = True,
    device_name: Optional[str] = None,
) -> SymbolModel:
    """通过只读 OpenApi 从运行中的 iFA 实例提取符号模型。"""
    # 1. 查询当前工程中的 PLC 设备列表
    dev_json = json.loads(_run_ifa_cli(ifa_tool, ["devices"], addr))
    devices = dev_json.get("data") or []
    if not devices:
        raise RuntimeError(f"iFA ({addr}) 中未找到任何 PLC 设备（请确认已打开工程）")
    matched = [d for d in devices if d.get("Identity") and
               (not device_id or str(d["Identity"]).casefold() == device_id.casefold()) and
               (not device_name or str(d.get("Name") or d["Identity"]).casefold() == device_name.casefold())]
    if len(matched) != 1:
        raise RuntimeError("未唯一匹配 iFA 控制器，请指定 --device-id 或 --device-name")
    dev = matched[0]
    dev_id = dev["Identity"]
    dev_name = dev.get("Name") or str(dev_id)

    # 2. 仅使用调用方已选择的本地文件。远程工程摘要中的路径属于远端电脑，
    #    不把它用作本机文件路径，也不会自动访问远端提供的共享目录。
    inoapp_model: Optional[SymbolModel] = None
    inoapp_path = explicit_inoapp
    warning = None
    if use_inoapp_enrichment and inoapp_path:
        try:
            compiled = load_model_from_inoapp(inoapp_path)
            if compiled.device_name.casefold() != dev_name.casefold():
                raise ValueError("本地 .inoapp 不能确认属于所选控制器")
            inoapp_model = compiled
        except (OSError, EOFError, ValueError, KeyError, IndexError, TypeError, struct.error) as exc:
            warning = f"未能补充本地编译信息: {exc}"

    # 3. 单次只读 RPC 导出当前内存完整 PLCopenXML
    xml_rsp = json.loads(_run_ifa_cli(ifa_tool, ["call", "GetPlcNodeItemsToXml", json.dumps({"deviceId": dev_id})], addr))
    xml_text = xml_rsp.get("data") or ""
    if not xml_text.strip():
        raise RuntimeError(f"GetPlcNodeItemsToXml 返回空数据: {xml_rsp.get('message')}")

    src_label = f"live-ifa:{addr} (device={dev_name}/{dev_id})"
    if inoapp_path and inoapp_model is not None:
        src_label += f" + inoapp:{os.path.basename(inoapp_path)}"

    model = load_model_from_plcopen_xml(
        xml_text, device_name=dev_name, project_name=_metadata(dev, "ProjectName", "SolutionName"),
        app_name=_metadata(dev, "ApplicationName", "AppName"), inoapp_model=inoapp_model,
        source_label=src_label,
    )
    model.live_endpoint = addr
    model.live_device_id = str(dev_id)
    if warning:
        model.warnings.append(warning)
    return model


# ---------------------------------------------------------------------------
# 类型尺寸/自然对齐计算（pack_mode=8，已与原厂全部 18 个结构体 100% 验证一致）
# + 标准 <Symbolconfiguration> XML 生成 + 平铺标签 JSON 清单生成
# ---------------------------------------------------------------------------
class SymbolEmitter:
    def __init__(self, model: SymbolModel):
        self.model = model
        self._size_cache: Dict[TypeRef, Tuple[int, int]] = {}  # tref -> (size, align)
        self._emitted_types: Dict[str, str] = {}  # xml_type_name -> xml_fragment
        self._type_order: List[str] = []

    def type_xml_name(self, tref: TypeRef) -> str:
        kind = tref[0]
        if kind == "simple":
            return f"T_{tref[1]}"
        if kind == "string":
            base, length = tref[1], tref[2]
            return f"T_{base}{length}" if length is not None else f"T_{base}"
        if kind == "userdef":
            ud = self.model.user_types[tref[1]]
            return f"T_{ud.name}"
        if kind == "array":
            dims, base_ref = tref[1], tref[2]
            base_tname = self.type_xml_name(base_ref)
            base_short = base_tname[2:] if base_tname.startswith("T_") else base_tname
            dim_parts = []
            for lo, hi in dims:
                lo_s = str(lo).replace("-", "_")
                hi_s = str(hi).replace("-", "_")
                dim_parts.append(f"{lo_s}__{hi_s}")
            return f"T_ARRAY__{'_'.join(dim_parts)}__OF__{base_short}"
        raise ValueError(f"未知 TypeRef: {tref!r}")

    def type_iec_name(self, tref: TypeRef) -> str:
        kind = tref[0]
        if kind == "simple":
            return SIMPLE_TYPE_SPECS[tref[1]][0]
        if kind == "string":
            base, length = tref[1], tref[2]
            return f"{base}({length})" if length is not None else base
        if kind == "userdef":
            ud = self.model.user_types[tref[1]]
            return ud.name.upper()
        if kind == "array":
            dims, base_ref = tref[1], tref[2]
            dim_s = ", ".join(f"{lo}..{hi}" for lo, hi in dims)
            return f"ARRAY [{dim_s}] OF {self.type_iec_name(base_ref)}"
        raise ValueError(f"未知 TypeRef: {tref!r}")

    def size_and_align(self, tref: TypeRef) -> Tuple[int, int]:
        if tref in self._size_cache:
            return self._size_cache[tref]
        kind = tref[0]
        if kind == "simple":
            _, _, sz, al, _ = SIMPLE_TYPE_SPECS[tref[1]]
            res = (sz, al)
        elif kind == "string":
            base, length = tref[1], tref[2]
            n = 80 if length is None else int(length)
            res = ((n + 1) * 2, 2) if base == "WSTRING" else (n + 1, 1)
        elif kind == "array":
            dims, base_ref = tref[1], tref[2]
            bsz, bal = self.size_and_align(base_ref)
            total_elems = 1
            for lo, hi in dims:
                total_elems *= max(0, hi - lo + 1)
            res = (bsz * total_elems, bal)
        elif kind == "userdef":
            ud = self.model.user_types[tref[1]]
            # 防递归占位
            self._size_cache[tref] = (0, 1)
            if ud.pouclass == "UNION":
                max_sz, max_al = 0, 1
                for m in ud.members:
                    msz, mal = self.size_and_align(m.type_ref)
                    if m.byteoffset is None:
                        m.byteoffset = 0
                    max_sz = max(max_sz, msz)
                    max_al = max(max_al, mal)
                calc_sz = ((max_sz + max_al - 1) // max_al) * max_al if max_al > 1 else max_sz
                res = (ud.size if ud.size is not None else calc_sz, max_al)
            else:
                off = 4 if (ud.pouclass == "FUNCTION_BLOCK" and all(m.byteoffset is None for m in ud.members)) else 0
                max_al = 4 if ud.pouclass == "FUNCTION_BLOCK" else 1
                for m in ud.members:
                    msz, mal = self.size_and_align(m.type_ref)
                    max_al = max(max_al, mal)
                    if m.byteoffset is None:
                        if mal > 1:
                            off = ((off + mal - 1) // mal) * mal
                        m.byteoffset = off
                        off += msz
                    else:
                        off = max(off, m.byteoffset + msz)
                calc_sz = ((off + max_al - 1) // max_al) * max_al if max_al > 1 else off
                final_sz = ud.size if ud.size is not None else calc_sz
                res = (final_sz, min(max_al, 8))
        else:
            raise ValueError(f"未知 TypeRef: {tref!r}")
        self._size_cache[tref] = res
        return res

    def ensure_type_emitted(self, tref: TypeRef) -> str:
        tname = self.type_xml_name(tref)
        if tname in self._emitted_types:
            return tname

        sz, _ = self.size_and_align(tref)
        kind = tref[0]
        if kind == "simple":
            iec, tcls, _, _, _ = SIMPLE_TYPE_SPECS[tref[1]]
            frag = f'    <TypeSimple name="{escape(tname)}" size="{sz}" iecname="{escape(iec)}" typeclass="{tcls}" />'
        elif kind == "string":
            base = tref[1]
            iec = self.type_iec_name(tref)
            tcls = "WString" if base == "WSTRING" else "String"
            frag = f'    <TypeSimple name="{escape(tname)}" size="{sz}" iecname="{escape(iec)}" typeclass="{tcls}" />'
        elif kind == "array":
            dims, base_ref = tref[1], tref[2]
            base_tname = self.ensure_type_emitted(base_ref)
            iec = self.type_iec_name(tref)
            lines = [
                f'    <TypeArray name="{escape(tname)}" size="{sz}" iecname="{escape(iec)}" typeclass="Array" basetype="{escape(base_tname)}">'
            ]
            for lo, hi in dims:
                lines.append(f'      <ArrayDim minrange="{lo}" maxrange="{hi}" />')
            lines.append("    </TypeArray>")
            frag = "\n".join(lines)
        elif kind == "userdef":
            ud = self.model.user_types[tref[1]]
            # 先递归发射成员依赖类型（严格后序拓扑）
            elem_lines = []
            for m in ud.members:
                m_tname = self.ensure_type_emitted(m.type_ref)
                elem_lines.append(
                    f'      <UserDefElement name="{escape(m.name)}" iecname="{escape(m.name)}" '
                    f'type="{escape(m_tname)}" access="{escape(m.access)}" byteoffset="{m.byteoffset or 0}" />'
                )
            lines = [
                f'    <TypeUserDef name="{escape(tname)}" size="{sz}" iecname="{escape(ud.name.upper())}" '
                f'typeclass="Userdef" pouclass="{escape(ud.pouclass)}">'
            ]
            lines.extend(elem_lines)
            lines.append("    </TypeUserDef>")
            frag = "\n".join(lines)
        else:
            raise ValueError(f"未知 TypeRef: {tref!r}")

        self._emitted_types[tname] = frag
        self._type_order.append(tname)
        return tname

    def emit_xml(self) -> str:
        # 遍历 NodeList 触发拓扑后序 TypeList 注册（与 iFA 原厂顺序一致）
        node_lines: List[str] = []
        node_lines.append("  <NodeList>")
        node_lines.append(f'    <Node name="{escape(self.model.app_name)}">')
        for c in self.model.containers:
            node_lines.append(f'      <Node name="{escape(c.name)}">')
            for v in c.variables:
                tname = self.ensure_type_emitted(v.type_ref)
                node_lines.append(
                    f'        <Node name="{escape(v.name)}" type="{escape(tname)}" '
                    f'access="{escape(v.access)}" offset="{v.offset}" />'
                )
            node_lines.append("      </Node>")
        node_lines.append("    </Node>")
        node_lines.append("  </NodeList>")

        out: List[str] = [
            '<?xml version="1.0" encoding="utf-8"?>',
            "<Symbolconfiguration>",
            "  <Header>",
            (
                f'    <ProjectInfo name="{escape(self.model.project_name)}" '
                f'devicename="{escape(self.model.device_name)}" '
                f'appname="{escape(self.model.app_name)}" '
                f'codeId="{escape(self.model.code_id)}" '
                f'dataId="{escape(self.model.data_id)}" '
                f'identity="{escape(self.model.identity)}" '
                f'buildMode="{escape(self.model.build_mode)}" '
                f'version="{escape(self.model.version)}" />'
            ),
            "  </Header>",
            "  <TypeList>",
        ]
        for tname in self._type_order:
            out.append(self._emitted_types[tname])
        out.append("  </TypeList>")
        out.extend(node_lines)
        out.append("</Symbolconfiguration>")
        return "\n".join(out)

    def emit_manifest(self, device_prefix: str = DEFAULT_DEVICE_PREFIX) -> Dict[str, Any]:
        tags: List[Dict[str, Any]] = []
        warnings = list(self.model.warnings)

        def plc_tag_to_hmi_name(plc_tag: str) -> str:
            value = f"{device_prefix}_{plc_tag}" if device_prefix else plc_tag
            sanitized = re.sub(r"[^\w]", "_", value)
            return "PLC_" + sanitized if sanitized[0].isdigit() else sanitized

        def expand(prefix: str, tref: TypeRef, access: str, gvl: str, ckind: str) -> None:
            kind = tref[0]
            if kind == "simple":
                iec, tcls, sz, _, mkind = SIMPLE_TYPE_SPECS[tref[1]]
                tags.append(
                    {
                        "plc_tag": prefix,
                        "hmi_name": plc_tag_to_hmi_name(prefix),
                        "iec_type": iec,
                        "typeclass": tcls,
                        "mcgs_kind": mkind,
                        "access": access,
                        "gvl": gvl,
                        "container_kind": ckind,
                        "size": sz,
                    }
                )
            elif kind == "string":
                iec = self.type_iec_name(tref)
                sz, _ = self.size_and_align(tref)
                tcls = "WString" if tref[1] == "WSTRING" else "String"
                tags.append(
                    {
                        "plc_tag": prefix,
                        "hmi_name": plc_tag_to_hmi_name(prefix),
                        "iec_type": iec,
                        "typeclass": tcls,
                        "mcgs_kind": 3,
                        "access": access,
                        "gvl": gvl,
                        "container_kind": ckind,
                        "size": sz,
                    }
                )
            elif kind == "array":
                dims, base_ref = tref[1], tref[2]

                def _walk_dims(di: int, idxs: List[int]) -> None:
                    if di == len(dims):
                        idx_s = ",".join(str(x) for x in idxs)
                        expand(f"{prefix}[{idx_s}]", base_ref, access, gvl, ckind)
                    else:
                        lo, hi = dims[di]
                        for i in range(lo, hi + 1):
                            _walk_dims(di + 1, idxs + [i])

                _walk_dims(0, [])
            elif kind == "userdef":
                ud = self.model.user_types[tref[1]]
                for m in ud.members:
                    m_acc = m.access if m.access != "public" else access
                    expand(f"{prefix}.{m.name}", m.type_ref, m_acc, gvl, ckind)

        for c in self.model.containers:
            for v in c.variables:
                start = len(tags)
                expand(f"{self.model.app_name}.{c.name}.{v.name}", v.type_ref, v.access, c.name, c.kind)
                if len(tags) == start:
                    warnings.append(f"变量没有可导出的叶节点: {c.name}.{v.name}")
                if v.logical_address:
                    key = "logical_address" if v.type_ref[0] in ("simple", "string") else "root_logical_address"
                    for tag in tags[start:]:
                        tag[key] = v.logical_address

        return {
            "source": self.model.source,
            "program_instances": self.model.program_instances,
            "unresolved_program_instances": self.model.unresolved_program_instances,
            "program_instances_complete": self.model.program_scope_verified and bool(tags) and not warnings,
            **({"openapi": {"addr": self.model.live_endpoint, "device_id": self.model.live_device_id}}
               if self.model.live_endpoint else {}),
            "project": {
                "name": self.model.project_name,
                "device_name": self.model.device_name,
                **({"multi_controller": True} if self.model.multi_controller else {}),
                "app_name": self.model.app_name,
                "code_id": self.model.code_id,
                "data_id": self.model.data_id,
                "identity": self.model.identity,
            },
            "device_prefix": device_prefix,
            "summary": {
                "container_count": len(self.model.containers),
                "top_level_var_count": sum(len(c.variables) for c in self.model.containers),
                "user_type_count": len(self.model.user_types),
                "flat_tag_count": len(tags),
                "complete": bool(tags) and not warnings,
                "by_mcgs_kind": {
                    "1_bool": sum(1 for t in tags if t["mcgs_kind"] == 1),
                    "2_numeric": sum(1 for t in tags if t["mcgs_kind"] == 2),
                    "3_string": sum(1 for t in tags if t["mcgs_kind"] == 3),
                },
                "warnings": warnings,
            },
            "tags": tags,
        }


# ---------------------------------------------------------------------------
# CLI 入口
# ---------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    from plc_export_tia_tags import add_source_arguments

    p = argparse.ArgumentParser(
        description="从汇川 iFA 工程（实时 OpenApi / 离线 .inoapp / 离线 PLCopenXML）只读自动导出标准 <Symbolconfiguration> XML 与标签 JSON 清单。"
    )
    p.add_argument("--driver", choices=("inovance-freetag", "siemens-s7plus"), default="inovance-freetag",
                   help="符号归档驱动（默认汇川 Inovance FreeTag）")
    add_source_arguments(p)
    src = p.add_argument_group("数据源（实时模式需指定 --addr）")
    src.add_argument("--addr", default=DEFAULT_ADDR, help=f"运行中的 iFA OpenApi gRPC 地址（默认 {DEFAULT_ADDR}）")
    src.add_argument("--device-id", default=None, help="指定 OpenApi PLC 设备 GUID")
    src.add_argument("--device-name", help="按实际控制器名称选择 PLC。单独导出 .inoapp 时用作设备别名")
    src.add_argument("--expected-device-name", help="校验适配器所选 .inoapp 对应的工程控制器")
    src.add_argument("--app-name", help="覆盖导出应用名称与符号路径根")
    src.add_argument("--project-name", help="覆盖导出工程名称")
    src.add_argument("--ifa-tool", help="本机 iFA接口工具.exe 绝对路径，默认使用 MCGS_IFA_TOOL，另需 MCGS_IFA_TOOL_SHA256")
    src.add_argument("--inoapp", default=None, help="离线模式：直接指定 .inoapp 文件；或在实时模式下显式指定用于库类型/偏移补全")
    src.add_argument("--project", default=None, help="离线模式：指定 iFA 工程目录或 .fasln（自动只读查找最新 .inoapp）")
    src.add_argument("--plcopen", default=None, help="离线模式：指定已导出的 PLCopenXML 文件")
    src.add_argument("--no-inoapp", action="store_true", help="实时模式下禁用本地 .inoapp 辅助（纯 OpenApi + 内置系统库兜底）")

    out = p.add_argument_group("输出选项")
    out.add_argument("--out-dir", default=".", help="输出目录（默认当前目录）")
    out.add_argument("--xml-out", default=None, help="输出 XML 路径（默认 <out-dir>/generated_plc.<设备名>.<应用名>.xml）")
    out.add_argument("--manifest-out", default=None, help="输出 JSON 清单路径（默认 <out-dir>/plc_tags_manifest.json）")
    out.add_argument("--device-prefix", default=DEFAULT_DEVICE_PREFIX, help=f"昆仑通态对象名前缀（默认 {DEFAULT_DEVICE_PREFIX}）")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    argv_args = list(sys.argv[1:] if argv is None else argv)
    parser = build_arg_parser()
    args = parser.parse_args(argv_args)

    if args.driver == "siemens-s7plus":
        from plc_export_tia_tags import run_export

        iFA_flags = {"--addr", "--device-id", "--ifa-tool", "--inoapp", "--project", "--plcopen", "--expected-device-name",
                     "--no-inoapp", "--xml-out", "--device-prefix", "--app-name", "--project-name", "--device-name"}
        if iFA_flags.intersection(arg.split("=", 1)[0] for arg in argv_args):
            parser.error("Siemens S7Plus 使用 TIA 清单选项，不能混合 iFA 源或 XML 输出")
        try:
            return run_export(args)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))

    if any((args.tia_project, args.tia_plc, args.tia_tags_manifest, args.tia_raw,
            args.tia_snapshot_evidence)):
        parser.error("TIA 选项需要 --driver siemens-s7plus")

    live = any(flag.split("=", 1)[0] == "--addr" for flag in argv_args)
    if args.expected_device_name is not None and (not args.expected_device_name.strip() or not args.inoapp
            or args.device_name is not None or args.plcopen or args.project or live):
        parser.error("--expected-device-name 只能用来校验离线 .inoapp，不能与别名或其他来源混用")
    if args.plcopen:
        ino_m = load_model_from_inoapp(args.inoapp) if (args.inoapp and not args.no_inoapp) else None
        xml_text = Path(args.plcopen).read_text(encoding="utf-8-sig")
        model = load_model_from_plcopen_xml(xml_text, device_name=args.device_name, inoapp_model=ino_m,
                                            source_label=f"plcopen:{args.plcopen}")
    elif args.project:
        ino_path, expected = _project_build(args.project, args.device_name)
        if not ino_path:
            raise FileNotFoundError(f"在工程目录下未找到 .inoapp 文件: {args.project}")
        model = load_model_from_inoapp(ino_path, device_name=expected)
    elif args.inoapp and not live:
        if args.expected_device_name:
            model = load_model_from_inoapp(args.inoapp, device_name=args.expected_device_name)
        else:
            model = load_model_from_inoapp(args.inoapp)
            if args.device_name:
                model.device_name = args.device_name
    elif live:
        model = load_model_from_live_ifa(
            addr=args.addr,
            ifa_tool=args.ifa_tool,
            device_id=args.device_id,
            device_name=args.device_name,
            explicit_inoapp=args.inoapp,
            use_inoapp_enrichment=not args.no_inoapp,
        )

    else:
        parser.error("请选择 --project、--inoapp、--plcopen 或实时 --addr")
    if args.app_name:
        model.app_name = args.app_name
    if args.project_name:
        model.project_name = args.project_name
    emitter = SymbolEmitter(model)
    xml_content = emitter.emit_xml()
    manifest = emitter.emit_manifest(device_prefix=args.device_prefix)
    if not manifest["summary"]["complete"]:
        # A detached XML replay must retain the omission verdict even if the
        # JSON sidecar is lost. Leave the vendor element schema unchanged.
        xml_content = xml_content.replace("\n", '\n<!-- plc-export complete="false" -->\n', 1)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    # Names are XML metadata, not path components. Sanitize only the
    # generated filename and preserve the original names inside both outputs.
    def component(name):
        return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(". ")
    generated = f"generated_plc.{component(model.device_name)}.{component(model.app_name)}.xml"
    xml_path = Path(args.xml_out) if args.xml_out else out_dir / generated
    manifest_path = Path(args.manifest_out) if args.manifest_out else (out_dir / "plc_tags_manifest.json")

    inputs = [Path(p).resolve() for p in (args.plcopen, args.inoapp, args.project) if p]
    if args.project and not args.plcopen:
        inputs.append(Path(ino_path).resolve())
    for path, explicit in ((xml_path, args.xml_out), (manifest_path, args.manifest_out)):
        resolved = path.resolve()
        if not explicit and resolved.parent != out_dir.resolve():
            raise ValueError("自动导出路径超出指定目录")
        if any(resolved == p or (resolved.exists() and p.exists() and resolved.samefile(p)) for p in inputs):
            raise ValueError("导出目标不能覆盖工程原件")
    if xml_path.resolve() == manifest_path.resolve():
        raise ValueError("XML 与 JSON 导出目标不能相同")
    xml_path.write_text(xml_content, encoding="utf-8")
    with xml_path.open("rb") as stream:
        manifest["xml_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    s = manifest["summary"]
    print(f"[OK] 来源: {manifest['source']}")
    print(f"[OK] XML : {xml_path} ({xml_path.stat().st_size} bytes)")
    print(f"[OK] 清单: {manifest_path} ({manifest_path.stat().st_size} bytes)")
    print(
        f"[统计] 容器={s['container_count']}, 顶层符号变量={s['top_level_var_count']}, "
        f"自定义类型={s['user_type_count']}, 平铺标签={s['flat_tag_count']} "
        f"(BOOL={s['by_mcgs_kind']['1_bool']}, 数值={s['by_mcgs_kind']['2_numeric']}, 字符={s['by_mcgs_kind']['3_string']})"
    )
    if s["warnings"]:
        print(f"[警告] 共 {len(s['warnings'])} 条:")
        for w in s["warnings"]:
            print(f"  - {w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
