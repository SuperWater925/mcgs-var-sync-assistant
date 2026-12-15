"""Pure offline McgsStu 0x5027 standard-button archive reader and factory.

Sources: native original window 39, vendor demo windows, and static
CDrawButton serializers (88bf20/88c740), ButtonProperties (890240).
No vendor executable code is imported or invoked. Changed expressions and
scripts are source only; each edited output requires native compile/runtime verification.

``click_script`` is installed as the button's native *release script* so the
native enable/safety condition applies. It is not a generic Click event:
the vendor help explicitly says generic events bypass button safety.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import copy
import hashlib
import json
import re
import struct
import sys

ROOT = Path(__file__).resolve().parent
from mcs_window_archive import (ControlRecord, FormatError, Reader,
                                WindowArchive, write_count, write_cstring)

DATA_OBJECT_ACTION_SLOT = 7
UNBOUND_ACTION_ID = 0xffffffff
# Each pair is (nested down flags, legacy mode), observed on OEM-saved buttons.
DATA_OBJECT_ACTION_MODES = {
    "set_one": (0x80000000, 0),
    "set_zero": (0x80000001, 0),
    "toggle": (0x80000002, 0),
    "press_one_release_zero": (0, 0x80000003),
    "press_zero_release_one": (0, 0x80000004),
}
PAIRED_LEGACY_MODES = {legacy for _, legacy in DATA_OBJECT_ACTION_MODES.values() if legacy}
# Existing OEM sample files also use the legacy slot for release-only set/clear.
ACTION_PREIMAGE_MODES = {codes: mode for mode, codes in DATA_OBJECT_ACTION_MODES.items()}
ACTION_PREIMAGE_MODES.update({(0, 0): "none", (0, 0x80000000): "set_one", (0, 0x80000001): "set_zero"})


def _boolean_action_id(variables, name):
    target = variables.get(name) if variables is not None else None
    if (not isinstance(target, dict) or type(target.get("kind")) is not int
            or target["kind"] != 1 or type(target.get("id")) is not int
            or not 0 <= target["id"] <= 0x7fffffff):
        raise ValueError("Native button data object action requires an existing Boolean variable")
    return target["id"]


def unavailable_data_object_action(reason):
    return dict(mode="unknown", stage=None, variable=None, id=None,
                binding_status="unknown", reason=str(reason))


@dataclass
class CString:
    value: str
    original: str
    raw: bytes
    wide: bool

    @classmethod
    def parse(cls, r):
        value, raw, wide = r.cstring()
        return cls(value, value, raw, wide)

    def to_bytes(self):
        return self.raw if self.value == self.original else write_cstring(self.value, self.wide)


@dataclass
class ByteArray:
    value: bytes
    original: bytes
    prefix: bytes

    @classmethod
    def parse(cls, r):
        value, prefix = r.byte_array()
        return cls(value, value, prefix)

    def to_bytes(self):
        prefix = self.prefix if len(self.value) == len(self.original) else write_count(len(self.value))
        return prefix + self.value


@dataclass
class Array:
    items: list
    prefix: bytes
    strings: bool = False
    original_count: int = 0

    @classmethod
    def parse(cls, r, strings=False):
        start = r.pos
        n = r.count()
        r.count_extent(n,1 if strings else 4,"Button array")
        prefix = r.data[start:r.pos]
        return cls([CString.parse(r) if strings else r.u32() for _ in range(n)], prefix, strings, n)

    def to_bytes(self):
        prefix = self.prefix if len(self.items) == self.original_count else write_count(len(self.items))
        if self.strings:
            return prefix + b"".join(v.to_bytes() for v in self.items)
        return prefix + b"".join(struct.pack("<I", v) for v in self.items)

    def clear_values(self, integer=0):
        for i, item in enumerate(self.items):
            if self.strings:
                item.value = ""
            else:
                self.items[i] = integer


def _font(r):
    """Native font map: BYTE flags, DWORD count, language + LOGFONTW fields.

    The LOGFONT name is a CString; the preceding 28 bytes are preserved.
    We do not edit fonts, invent language records, or use screen font APIs.
    """
    start = r.pos
    r.u8()
    n = r.u32()
    r.count_extent(n,33,"Font language")
    for _ in range(n):
        r.u32()
        r.take(28)
        r.cstring()
    return r.data[start:r.pos]


def _picture(r):
    """Keep proven native reference-image encoding; reject other formats."""
    start = r.pos
    mode = r.u32()
    if mode == 0x80:
        r.cstring()
    elif mode == 2:
        # Native embedded image: width, height, bounded serialized payload.
        # The payload may be SVG/bitmap/metafile; do not rewrite its internals.
        width,height,size=r.u32(),r.u32(),r.u32()
        r.take(size)
    elif mode == 3:
        # Legacy zero-size image payload, NOT an image-disable marker.
        # Native loading may normalize this to mode0x80 plus an empty name.
        # Disabling requires the owner control's proven enable gate; if that
        # gate conditionally serializes the image, omit its entire span.
        # Nonempty embedded-image branches are not synthesized here.
        if r.u32() != 0 or r.u32() != 0:
            raise FormatError("Nonempty embedded picture requires its own parser")
    else:
        raise FormatError(f"Unsupported native picture encoding {mode:#x}")
    return r.data[start:r.pos]


def font_heights(data):
    r = Reader(data)
    r.u8()
    n = r.u32()
    heights = []
    r.count_extent(n,33,"Font language")
    for _ in range(n):
        r.u32()
        heights.append(r.unpack("<i"))
        r.take(24)
        r.cstring()
    if r.pos != len(data):
        raise FormatError("Unexpected native font tail")
    return heights


def _resize_font(data, pixel_height):
    if pixel_height is None:
        return data
    if type(pixel_height) is not int or not 1 <= pixel_height <= 0x7fffffff:
        raise ValueError("Button font height must fit the native signed LONG")
    font_heights(data)
    result = bytearray(data)
    r = Reader(data)
    r.u8()
    n = r.u32()
    for _ in range(n):
        r.u32()
        result[r.pos:r.pos + 4] = struct.pack("<i", -pixel_height)
        r.take(28)
        r.cstring()
    return bytes(result)


@dataclass
class ButtonProperties:
    words: list[int]
    caption: CString
    font: bytes
    picture: bytes
    action_words: list[int]
    action_text_down: CString
    action_text_up: CString
    action_parameters: list[int]
    flags_down: Array
    texts_down: Array
    flags_up: Array
    texts_up: Array
    ids_down: Array
    ids_up: Array
    press_script: CString
    preserved_text: CString
    press_compiled: ByteArray
    preserved_compiled: ByteArray
    reserved: ByteArray
    tail: bytes = b''

    @classmethod
    def parse(cls, data):
        r = Reader(data)
        words = list(struct.unpack("<18I", r.take(72)))
        caption = CString.parse(r)
        font = _font(r)
        picture = _picture(r) if words[16] else b""
        action_words = [r.u32(), r.u32()]
        down, up = CString.parse(r), CString.parse(r)
        parameters = list(struct.unpack("<5I", r.take(20)))
        arrays = [Array.parse(r), Array.parse(r, True), Array.parse(r),
                  Array.parse(r, True), Array.parse(r), Array.parse(r)]
        press, text = CString.parse(r), CString.parse(r)
        compiled = [ByteArray.parse(r) for _ in range(3)]
        return cls(words, caption, font, picture, action_words, down, up,
                   parameters, *arrays, press, text, *compiled, data[r.pos:])

    def to_bytes(self):
        return (struct.pack("<18I", *self.words) + self.caption.to_bytes() +
                self.font + self.picture + struct.pack("<2I", *self.action_words) +
                self.action_text_down.to_bytes() + self.action_text_up.to_bytes() +
                struct.pack("<5I", *self.action_parameters) +
                b"".join(a.to_bytes() for a in [self.flags_down, self.texts_down,
                    self.flags_up, self.texts_up, self.ids_down, self.ids_up]) +
                self.press_script.to_bytes() + self.preserved_text.to_bytes() +
                self.press_compiled.to_bytes() + self.preserved_compiled.to_bytes() +
                self.reserved.to_bytes() + self.tail)

    def clear_actions(self):
        # These defaults occur in the vendor's script-only XY buttons.
        self.action_words[:] = [0, 0]
        self.action_text_down.value = self.action_text_up.value = ""
        self.action_parameters[:] = [0, 0xffffffff, 0xffffffff, 0, 0]
        for a in [self.flags_down, self.flags_up]:
            a.clear_values(0)
        for a in [self.texts_down, self.texts_up]:
            a.clear_values()
        for a in [self.ids_down, self.ids_up]:
            a.clear_values(0xffffffff)
        self.press_script.value = self.preserved_text.value = ""
        self.press_compiled.value = self.preserved_compiled.value = self.reserved.value = b""


@dataclass
class ButtonMetadata:
    empty_events: bytes
    words: bytes
    extension: ByteArray
    properties_blob: ByteArray
    extension_tail: ByteArray
    tail: bytes
    properties: ButtonProperties
    extension_extra: bytes = b''

    @classmethod
    def parse(cls, data):
        from metadata_layout import split_metadata
        def validate(raw):
            value=ButtonProperties.parse(raw)
            if value.to_bytes()!=raw:raise FormatError('Button properties do not round-trip')
            return value
        events,words,extension,blob,extension_tail,tail,extra,properties=split_metadata(data,validate)
        return cls(events,words,extension,blob,extension_tail,tail,properties,extra)

    def to_bytes(self):
        self.properties_blob.value = self.properties.to_bytes()
        self.extension.value = self.properties_blob.to_bytes() + self.extension_tail.to_bytes() + self.extension_extra
        return self.empty_events + self.words + self.extension.to_bytes() + self.tail


@dataclass
class ButtonArchive:
    record: ControlRecord
    prefix: bytes
    rect_offset: int
    rect: tuple[int, int, int, int]
    name: CString
    metadata_array: ByteArray
    metadata: ButtonMetadata
    enable_compiled: ByteArray
    action_texts: Array
    action_ids: Array
    action_modes: Array
    caption_words: list[int]
    caption: CString
    alignment: list[int]
    picture: bytes
    font: bytes
    action_words: list[int]
    enabled_expression: CString
    enabled_invert: int
    release_script: CString
    release_compiled: ByteArray
    safety_mode: int
    hold_time: int
    confirmation_time: int
    disabled_appearance: int
    tail: bytes = b''

    @classmethod
    def parse(cls, record):
        if record.type_id != 0x5027:
            raise FormatError("Expected native standard button type 0x5027")
        r = Reader(record.payload)
        version = r.unpack("<f")
        style = [r.u32(), r.u32()]
        if style[0] & 0x100:
            r.take(8)
            r.cstring()
        rect_offset = r.pos
        rect = struct.unpack("<4i", r.take(16))
        r.take(18 + 14)  # Native pen and brush serialization.
        if r.count():
            raise FormatError("Nonempty button animation array requires its own parser")
        r.take(4)
        prefix = record.payload[:r.pos]
        name = CString.parse(r)
        metadata_array = ByteArray.parse(r)
        metadata = ButtonMetadata.parse(metadata_array.value)
        enable_compiled = ByteArray.parse(r)
        text, ids, modes = Array.parse(r, True), Array.parse(r), Array.parse(r)
        caption_words = [r.u32(), r.u32()]
        caption = CString.parse(r)
        align = [r.u32(), r.u32()]
        picture, font = _picture(r), _font(r)
        action_words = [r.u32(), r.u32()]
        enabled, invert = CString.parse(r), r.u32()
        script, compiled = CString.parse(r), ByteArray.parse(r)
        # 88c740 stores these final fields explicitly: +204, +206, +208, +228.
        safety, hold, confirm, appearance = r.u8(), r.u16(), r.u16(), r.u8()
        result=cls(copy.deepcopy(record), prefix, rect_offset, rect, name,
                   metadata_array, metadata, enable_compiled, text, ids, modes,
                   caption_words, caption, align, picture, font, action_words,
                   enabled, invert, script, compiled, safety, hold, confirm, appearance, record.payload[r.pos:])
        if result.to_bytes()!=record.payload:
            raise FormatError('Button actual structure does not round-trip exactly')
        return result

    def to_bytes(self):
        prefix = bytearray(self.prefix)
        prefix[self.rect_offset:self.rect_offset + 16] = struct.pack("<4i", *self.rect)
        self.metadata_array.value = self.metadata.to_bytes()
        return (bytes(prefix) + self.name.to_bytes() + self.metadata_array.to_bytes() +
                self.enable_compiled.to_bytes() + self.action_texts.to_bytes() +
                self.action_ids.to_bytes() + self.action_modes.to_bytes() +
                struct.pack("<2I", *self.caption_words) + self.caption.to_bytes() +
                struct.pack("<2I", *self.alignment) + self.picture + self.font +
                struct.pack("<2I", *self.action_words) + self.enabled_expression.to_bytes() +
                struct.pack("<I", self.enabled_invert) + self.release_script.to_bytes() +
                self.release_compiled.to_bytes() +
                struct.pack("<BHHB", self.safety_mode, self.hold_time,
                            self.confirmation_time, self.disabled_appearance) + self.tail)

    def to_record(self):
        result = copy.deepcopy(self.record)
        result.payload = self.to_bytes()
        return result

    def data_object_action_slot(self):
        """Report the archived slot fields without interpreting operation modes."""
        slot = DATA_OBJECT_ACTION_SLOT
        properties = self.metadata.properties
        arrays = (properties.flags_down, properties.texts_down, properties.ids_down,
                  properties.flags_up, properties.texts_up, properties.ids_up,
                  self.action_modes, self.action_texts, self.action_ids)
        if any(len(array.items) != slot + 1 for array in arrays):
            raise FormatError("Expected eight entries in each standard-button action array")
        return {
            "slot_index": slot,
            "down": {
                "flags_raw_uint32": properties.flags_down.items[slot],
                "text": properties.texts_down.items[slot].value,
                "id_raw_uint32": properties.ids_down.items[slot],
            },
            "up": {
                "flags_raw_uint32": properties.flags_up.items[slot],
                "text": properties.texts_up.items[slot].value,
                "id_raw_uint32": properties.ids_up.items[slot],
            },
            "legacy": {
                "mode_raw_uint32": self.action_modes.items[slot],
                "text": self.action_texts.items[slot].value,
                "id_raw_uint32": self.action_ids.items[slot],
            },
        }

    def _data_object_action_identity(self, raw):
        slot = raw["slot_index"]
        properties = self.metadata.properties
        down, up, legacy = (raw[field] for field in ("down", "up", "legacy"))
        down_flags, legacy_mode = down["flags_raw_uint32"], legacy["mode_raw_uint32"]
        mode = ACTION_PREIMAGE_MODES.get((down_flags, legacy_mode))
        if (mode is None
                or up["flags_raw_uint32"] or up["text"] or down["id_raw_uint32"] != UNBOUND_ACTION_ID
                or properties.action_parameters[0] != int(legacy_mode in PAIRED_LEGACY_MODES)
                or not all(texts.items[slot].wide for texts in
                           (properties.texts_down, properties.texts_up, self.action_texts))):
            raise FormatError("Unsupported native button data object action preimage")
        stage, variable, action_id = None, None, None
        for phase, flag, text, ident in (("press", down_flags, down["text"], up["id_raw_uint32"]),
                                         ("release", legacy_mode, legacy["text"], legacy["id_raw_uint32"])):
            if flag:
                if not text or "\0" in text or (ident > 0x7fffffff and ident != UNBOUND_ACTION_ID):
                    raise FormatError("Invalid native button action variable identity")
                stage, variable, action_id = phase, text, ident
            elif text or ident != UNBOUND_ACTION_ID:
                raise FormatError("Inactive native button action fields are not empty")
        return mode, stage, variable, action_id

    def data_object_action_semantics(self, variables=None, *, raw=None):
        """Decode a recognized slot and report its Boolean binding status."""
        try:
            mode, stage, variable, ident = self._data_object_action_identity(
                self.data_object_action_slot() if raw is None else raw)
        except FormatError as error:
            return unavailable_data_object_action(error)

        if mode == "none":
            binding_status = "none"
        elif ident == UNBOUND_ACTION_ID:
            ident, binding_status = None, "unresolved"
        elif variables is None:
            binding_status = "unverified"
        else:
            try:
                binding_status = "verified" if _boolean_action_id(variables, variable) == ident else "mismatch"
            except ValueError:
                binding_status = "mismatch"
        return dict(mode=mode, stage=stage, variable=variable, id=ident, binding_status=binding_status)

    def set_data_object_action(self, operation, variables):
        """Apply the proved single-action layout while retaining other fields."""
        if not isinstance(operation, dict) or operation.keys() != {"mode", "variable"}:
            raise ValueError("data_object_action requires mode and variable")
        mode, variable = operation["mode"], operation["variable"]
        if not isinstance(mode, str) or mode not in DATA_OBJECT_ACTION_MODES:
            raise ValueError("Unrecognized native button data object action mode")
        if not isinstance(variable, str) or not variable or "\0" in variable:
            raise ValueError("Native button data object action requires an exact variable name")
        variable_id = _boolean_action_id(variables, variable)

        _, _, previous_variable, previous_id = self._data_object_action_identity(self.data_object_action_slot())
        if previous_variable is not None and previous_id != _boolean_action_id(variables, previous_variable):
            raise ValueError("Existing native button action variable identity differs")

        slot = DATA_OBJECT_ACTION_SLOT
        properties = self.metadata.properties
        down_flags, legacy_mode = DATA_OBJECT_ACTION_MODES[mode]
        properties.flags_down.items[slot] = down_flags
        properties.texts_down.items[slot].value = variable if down_flags else ""
        properties.ids_up.items[slot] = variable_id if down_flags else UNBOUND_ACTION_ID
        self.action_modes.items[slot] = legacy_mode
        self.action_texts.items[slot].value = variable if legacy_mode else ""
        self.action_ids.items[slot] = variable_id if legacy_mode else UNBOUND_ACTION_ID
        properties.action_parameters[0] = int(bool(legacy_mode))

    def summary(self):
        return dict(name=self.name.value, rect=list(self.rect), caption=self.caption.value,
                    modern_caption=self.metadata.properties.caption.value,
                    enabled_expression=self.enabled_expression.value,
                    enabled_invert=self.enabled_invert,
                    disabled_appearance=self.disabled_appearance,
                    release_script=self.release_script.value,
                    press_script=self.metadata.properties.press_script.value,
                    expression_compiled_bytes=len(self.enable_compiled.value),
                    release_compiled_bytes=len(self.release_compiled.value),
                    press_compiled_bytes=len(self.metadata.properties.press_compiled.value),
                    native_generic_click_event=bool(Reader(self.metadata.empty_events).count()))






def bind_click(record, script, enabled_expression=None):
    """5027 only: bind the native release script; reject generic table events."""
    a = ButtonArchive.parse(record)
    a.release_script.value = str(script)
    a.release_compiled.value = b""
    if enabled_expression is not None:
        a.enabled_expression.value = str(enabled_expression)
        a.enabled_invert = 0
        a.enable_compiled.value = b""
        a.disabled_appearance = 1
    return a.to_record()
