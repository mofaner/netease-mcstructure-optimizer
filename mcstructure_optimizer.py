#!/usr/bin/env python3
"""Convert Bedrock .mcstructure files between Vanilla and NetEase optimized formats.

NetEase's Bedrock engine supports an optimized bit-packed representation inside the
`structure` CompoundTag of `.mcstructure` files:
  - `netease_bit_count` (`TAG_Byte`): minimal bit width `b` such that `(1 << b) > P`,
    where `P` is the block palette size (`0 < P < 0x20000`), encoding indices `-1..P-1`
    as unsigned `(idx + 1)` in `0..P`.
  - `netease_block_indices` (`TAG_List` of 2 `TAG_List<TAG_Byte>`): MSB-first continuous
    bitstreams for Layer 0 (primary blocks) and Layer 1 (extra/waterlogged blocks),
    zero-padded in the low bits of the final byte.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import struct
import sys
from dataclasses import dataclass
from typing import Any, Sequence

# Bedrock Little-Endian NBT tag type IDs
TAG_END = 0
TAG_BYTE = 1
TAG_SHORT = 2
TAG_INT = 3
TAG_LONG = 4
TAG_FLOAT = 5
TAG_DOUBLE = 6
TAG_BYTE_ARRAY = 7
TAG_STRING = 8
TAG_LIST = 9
TAG_COMPOUND = 10
TAG_INT_ARRAY = 11
TAG_LONG_ARRAY = 12

MAX_NETEASE_PALETTE_SIZE = 0x20000 - 1  # Supported palette range: 1 .. 131071


@dataclass
class NbtNode:
    """Lossless Little-Endian Bedrock NBT value wrapper."""

    tag_type: int
    value: Any
    list_elem_type: int = TAG_END  # Used only when tag_type == TAG_LIST


@dataclass
class ConversionResult:
    source: str
    destination: str
    status: str  # "converted" | "already_target" | "skipped_unsupported"
    before_bytes: int
    after_bytes: int
    volume: int = 0
    palette_size: int = 0
    bit_count: int = 0
    reason: str = ""


class NbtFormatError(ValueError):
    """Raised when a .mcstructure file is not valid Little-Endian Bedrock NBT."""


def _read_string(buf: memoryview, offset: int) -> tuple[bytes, int]:
    if offset + 2 > len(buf):
        raise NbtFormatError("Unexpected EOF while reading NBT string length")
    (length,) = struct.unpack_from("<H", buf, offset)
    offset += 2
    end = offset + length
    if end > len(buf):
        raise NbtFormatError("Unexpected EOF while reading NBT string payload")
    return bytes(buf[offset:end]), end


def _parse_payload(tag_type: int, buf: memoryview, offset: int) -> tuple[NbtNode, int]:
    if tag_type == TAG_BYTE:
        if offset + 1 > len(buf):
            raise NbtFormatError("Unexpected EOF in TAG_Byte")
        return NbtNode(TAG_BYTE, buf[offset]), offset + 1

    if tag_type == TAG_SHORT:
        if offset + 2 > len(buf):
            raise NbtFormatError("Unexpected EOF in TAG_Short")
        (val,) = struct.unpack_from("<h", buf, offset)
        return NbtNode(TAG_SHORT, val), offset + 2

    if tag_type == TAG_INT:
        if offset + 4 > len(buf):
            raise NbtFormatError("Unexpected EOF in TAG_Int")
        (val,) = struct.unpack_from("<i", buf, offset)
        return NbtNode(TAG_INT, val), offset + 4

    if tag_type == TAG_LONG:
        if offset + 8 > len(buf):
            raise NbtFormatError("Unexpected EOF in TAG_Long")
        (val,) = struct.unpack_from("<q", buf, offset)
        return NbtNode(TAG_LONG, val), offset + 8

    if tag_type == TAG_FLOAT:
        # Keep exact 4 raw bytes so -0.0 / NaN bit patterns round-trip bit-identically.
        if offset + 4 > len(buf):
            raise NbtFormatError("Unexpected EOF in TAG_Float")
        return NbtNode(TAG_FLOAT, bytes(buf[offset : offset + 4])), offset + 4

    if tag_type == TAG_DOUBLE:
        if offset + 8 > len(buf):
            raise NbtFormatError("Unexpected EOF in TAG_Double")
        return NbtNode(TAG_DOUBLE, bytes(buf[offset : offset + 8])), offset + 8

    if tag_type == TAG_BYTE_ARRAY:
        if offset + 4 > len(buf):
            raise NbtFormatError("Unexpected EOF in TAG_Byte_Array length")
        (count,) = struct.unpack_from("<i", buf, offset)
        if count < 0:
            raise NbtFormatError(f"Negative TAG_Byte_Array length: {count}")
        offset += 4
        end = offset + count
        if end > len(buf):
            raise NbtFormatError("Unexpected EOF in TAG_Byte_Array payload")
        return NbtNode(TAG_BYTE_ARRAY, bytes(buf[offset:end])), end

    if tag_type == TAG_STRING:
        raw, end = _read_string(buf, offset)
        return NbtNode(TAG_STRING, raw), end

    if tag_type == TAG_LIST:
        if offset + 5 > len(buf):
            raise NbtFormatError("Unexpected EOF in TAG_List header")
        elem_type = buf[offset]
        (count,) = struct.unpack_from("<i", buf, offset + 1)
        offset += 5
        if count < 0:
            raise NbtFormatError(f"Negative TAG_List length: {count}")
        if count == 0:
            return NbtNode(TAG_LIST, [], list_elem_type=elem_type), offset
        if elem_type == TAG_BYTE:
            end = offset + count
            if end > len(buf):
                raise NbtFormatError("Unexpected EOF in TAG_List<TAG_Byte>")
            return NbtNode(TAG_LIST, bytes(buf[offset:end]), list_elem_type=TAG_BYTE), end
        if elem_type == TAG_INT:
            end = offset + 4 * count
            if end > len(buf):
                raise NbtFormatError("Unexpected EOF in TAG_List<TAG_Int>")
            vals = list(struct.unpack_from(f"<{count}i", buf, offset))
            return NbtNode(TAG_LIST, vals, list_elem_type=TAG_INT), end
        items: list[NbtNode] = []
        for _ in range(count):
            item, offset = _parse_payload(elem_type, buf, offset)
            items.append(item)
        return NbtNode(TAG_LIST, items, list_elem_type=elem_type), offset

    if tag_type == TAG_COMPOUND:
        entries: dict[str, NbtNode] = {}
        while True:
            if offset >= len(buf):
                raise NbtFormatError("Unexpected EOF in TAG_Compound (missing TAG_End)")
            child_type = buf[offset]
            offset += 1
            if child_type == TAG_END:
                break
            raw_key, offset = _read_string(buf, offset)
            key = raw_key.decode("utf-8", errors="surrogateescape")
            child_node, offset = _parse_payload(child_type, buf, offset)
            entries[key] = child_node
        return NbtNode(TAG_COMPOUND, entries), offset

    if tag_type == TAG_INT_ARRAY:
        if offset + 4 > len(buf):
            raise NbtFormatError("Unexpected EOF in TAG_Int_Array length")
        (count,) = struct.unpack_from("<i", buf, offset)
        if count < 0:
            raise NbtFormatError(f"Negative TAG_Int_Array length: {count}")
        offset += 4
        end = offset + 4 * count
        if end > len(buf):
            raise NbtFormatError("Unexpected EOF in TAG_Int_Array payload")
        return NbtNode(TAG_INT_ARRAY, bytes(buf[offset:end])), end

    if tag_type == TAG_LONG_ARRAY:
        if offset + 4 > len(buf):
            raise NbtFormatError("Unexpected EOF in TAG_Long_Array length")
        (count,) = struct.unpack_from("<i", buf, offset)
        if count < 0:
            raise NbtFormatError(f"Negative TAG_Long_Array length: {count}")
        offset += 4
        end = offset + 8 * count
        if end > len(buf):
            raise NbtFormatError("Unexpected EOF in TAG_Long_Array payload")
        return NbtNode(TAG_LONG_ARRAY, bytes(buf[offset:end])), end

    raise NbtFormatError(f"Unsupported NBT tag type: {tag_type}")


def read_bedrock_nbt(data: bytes) -> tuple[bytes, NbtNode]:
    """Parse a root Little-Endian Bedrock NBT CompoundTag."""
    if len(data) < 4:
        raise NbtFormatError("File too small to be valid Bedrock NBT")
    mv = memoryview(data)
    if mv[0] != TAG_COMPOUND:
        raise NbtFormatError(f"Expected root TAG_Compound (10), got tag {mv[0]}")
    root_name, offset = _read_string(mv, 1)
    root_node, end_offset = _parse_payload(TAG_COMPOUND, mv, offset)
    if end_offset != len(mv):
        raise NbtFormatError(
            f"Trailing bytes after root CompoundTag: parsed {end_offset} of {len(mv)} bytes"
        )
    return root_name, root_node


def _write_string(out: bytearray, raw: bytes) -> None:
    if len(raw) > 0xFFFF:
        raise NbtFormatError(f"NBT string exceeds 65535 bytes: {len(raw)}")
    out.extend(struct.pack("<H", len(raw)))
    out.extend(raw)


def _write_payload(out: bytearray, node: NbtNode) -> None:
    t = node.tag_type
    v = node.value

    if t == TAG_BYTE:
        out.append(v & 0xFF)
    elif t == TAG_SHORT:
        out.extend(struct.pack("<h", v))
    elif t == TAG_INT:
        out.extend(struct.pack("<i", v))
    elif t == TAG_LONG:
        out.extend(struct.pack("<q", v))
    elif t in (TAG_FLOAT, TAG_DOUBLE):
        out.extend(v)
    elif t == TAG_BYTE_ARRAY:
        out.extend(struct.pack("<i", len(v)))
        out.extend(v)
    elif t == TAG_STRING:
        _write_string(out, v)
    elif t == TAG_LIST:
        et = node.list_elem_type
        if len(v) == 0:
            out.append(et & 0xFF)
            out.extend(b"\x00\x00\x00\x00")
        elif et == TAG_BYTE and isinstance(v, (bytes, bytearray)):
            out.append(TAG_BYTE)
            out.extend(struct.pack("<i", len(v)))
            out.extend(v)
        elif et == TAG_INT and (not isinstance(v[0], NbtNode)):
            out.append(TAG_INT)
            out.extend(struct.pack(f"<i{len(v)}i", len(v), *v))
        else:
            out.append(et & 0xFF)
            out.extend(struct.pack("<i", len(v)))
            for child in v:
                _write_payload(out, child)
    elif t == TAG_COMPOUND:
        for key, child in v.items():
            out.append(child.tag_type & 0xFF)
            _write_string(out, key.encode("utf-8", errors="surrogateescape"))
            _write_payload(out, child)
        out.append(TAG_END)
    elif t == TAG_INT_ARRAY:
        out.extend(struct.pack("<i", len(v) // 4))
        out.extend(v)
    elif t == TAG_LONG_ARRAY:
        out.extend(struct.pack("<i", len(v) // 8))
        out.extend(v)
    else:
        raise NbtFormatError(f"Unsupported NBT tag type on write: {t}")


def write_bedrock_nbt(root_name: bytes, root_node: NbtNode) -> bytes:
    """Serialize a root Little-Endian Bedrock NBT CompoundTag."""
    if root_node.tag_type != TAG_COMPOUND:
        raise NbtFormatError("Root NBT node must be TAG_Compound")
    out = bytearray()
    out.append(TAG_COMPOUND)
    _write_string(out, root_name)
    _write_payload(out, root_node)
    return bytes(out)


def compute_netease_bit_count(palette_size: int) -> int:
    """Compute minimal bit width `b` such that `(1 << b) > palette_size`.

    Indices are stored as `(idx + 1)` so `-1` maps to `0` and `0..palette_size-1`
    map to `1..palette_size`, requiring values `0..palette_size` (`palette_size + 1` states).
    """
    if palette_size <= 0 or palette_size > MAX_NETEASE_PALETTE_SIZE:
        raise ValueError(
            f"Palette size {palette_size} outside NetEase supported range [1, {MAX_NETEASE_PALETTE_SIZE}]"
        )
    return palette_size.bit_length()


def pack_netease_indices(indices: Sequence[int], bit_count: int) -> bytes:
    """Pack block indices (`-1..P-1`) into NetEase MSB-first continuous bitstream bytes."""
    if bit_count < 1 or bit_count > 32:
        raise ValueError(f"Invalid bit_count: {bit_count}")
    n = len(indices)
    if n == 0:
        return b""

    max_unsigned = (1 << bit_count) - 1
    out = bytearray()

    # 512 blocks * bit_count bits = 64 * bit_count bytes (always byte-aligned).
    chunk_blocks = 512
    chunk_bytes = 64 * bit_count
    full_end = (n // chunk_blocks) * chunk_blocks

    for start in range(0, full_end, chunk_blocks):
        acc = 0
        for idx in indices[start : start + chunk_blocks]:
            u = idx + 1
            if u < 0 or u > max_unsigned:
                raise ValueError(
                    f"Block index {idx} out of range for bit_count={bit_count} (allowed -1..{max_unsigned - 1})"
                )
            acc = (acc << bit_count) | u
        out.extend(acc.to_bytes(chunk_bytes, "big"))

    rem = n - full_end
    if rem > 0:
        acc = 0
        for idx in indices[full_end:]:
            u = idx + 1
            if u < 0 or u > max_unsigned:
                raise ValueError(
                    f"Block index {idx} out of range for bit_count={bit_count} (allowed -1..{max_unsigned - 1})"
                )
            acc = (acc << bit_count) | u
        total_bits = rem * bit_count
        pad_bits = (-total_bits) & 7
        acc <<= pad_bits
        out.extend(acc.to_bytes((total_bits + pad_bits) >> 3, "big"))

    return bytes(out)


def unpack_netease_indices(packed: bytes, volume: int, bit_count: int) -> list[int]:
    """Unpack NetEase MSB-first continuous bitstream bytes into signed block indices."""
    if bit_count < 1 or bit_count > 32:
        raise ValueError(f"Invalid bit_count: {bit_count}")
    if volume == 0:
        return []
    expected_bytes = (volume * bit_count + 7) >> 3
    if len(packed) < expected_bytes:
        raise NbtFormatError(
            f"Packed netease_block_indices too short: got {len(packed)} bytes, need {expected_bytes}"
        )

    mask = (1 << bit_count) - 1
    result: list[int] = [0] * volume

    chunk_blocks = 512
    chunk_bytes = 64 * bit_count
    full_chunks = volume // chunk_blocks

    for c in range(full_chunks):
        byte_off = c * chunk_bytes
        acc = int.from_bytes(packed[byte_off : byte_off + chunk_bytes], "big")
        base = c * chunk_blocks
        for j in range(chunk_blocks - 1, -1, -1):
            result[base + j] = (acc & mask) - 1
            acc >>= bit_count

    rem = volume - full_chunks * chunk_blocks
    if rem > 0:
        byte_off = full_chunks * chunk_bytes
        rem_bits = rem * bit_count
        pad_bits = (-rem_bits) & 7
        rem_bytes = (rem_bits + pad_bits) >> 3
        acc = int.from_bytes(packed[byte_off : byte_off + rem_bytes], "big") >> pad_bits
        base = full_chunks * chunk_blocks
        for j in range(rem - 1, -1, -1):
            result[base + j] = (acc & mask) - 1
            acc >>= bit_count

    return result


def unpack_netease_indices_reference(packed: bytes, volume: int, bit_count: int) -> list[int]:
    """Byte-streaming reference decoder matching the NetEase runtime bit reader."""
    if volume == 0 or len(packed) == 0:
        return []
    bits_left = 8
    mask = (1 << bit_count) - 1
    byte_idx = 0
    bit_buf = packed[0]
    out: list[int] = []

    for _ in range(volume):
        bits_left -= bit_count
        if bits_left <= 0:
            if bits_left != 0:
                last_byte = 0
                while True:
                    byte_idx += 1
                    if byte_idx >= len(packed):
                        break
                    last_byte = packed[byte_idx]
                    bit_buf = last_byte | (bit_buf << 8)
                    bits_left += 8
                    if bits_left >= 0:
                        break
                out.append(((bit_buf >> bits_left) & mask) - 1)
                bit_buf = last_byte
            else:
                bits_left = 8
                out.append((bit_buf & mask) - 1)
                byte_idx += 1
                if byte_idx < len(packed):
                    bit_buf = packed[byte_idx]
        else:
            out.append(((bit_buf >> bits_left) & mask) - 1)
    return out


def _get_structure_volume(root_map: dict[str, NbtNode]) -> int:
    size_node = root_map.get("size")
    if size_node is None or size_node.tag_type != TAG_LIST or size_node.list_elem_type != TAG_INT:
        raise NbtFormatError("Missing or invalid `size` TAG_List<TAG_Int>")
    dims = size_node.value
    if len(dims) != 3 or any(d < 0 for d in dims):
        raise NbtFormatError(f"Invalid `size` dimensions: {dims}")
    return int(dims[0]) * int(dims[1]) * int(dims[2])


def _get_max_palette_size(structure_map: dict[str, NbtNode]) -> tuple[int, int]:
    """Return `(default_palette_size, max_palette_size_across_variants)`."""
    pal_node = structure_map.get("palette")
    if pal_node is None or pal_node.tag_type != TAG_COMPOUND:
        raise NbtFormatError("Missing or invalid `structure.palette` TAG_Compound")
    pal_map: dict[str, NbtNode] = pal_node.value

    default_size = 0
    max_size = 0
    for name, sub in pal_map.items():
        if sub.tag_type != TAG_COMPOUND:
            raise NbtFormatError(f"Palette entry `{name}` is not TAG_Compound")
        bp = sub.value.get("block_palette")
        if bp is None or bp.tag_type != TAG_LIST:
            raise NbtFormatError(f"Palette `{name}` missing `block_palette` TAG_List")
        sz = len(bp.value)
        if name == "default":
            default_size = sz
        if sz > max_size:
            max_size = sz
    return default_size, max_size


def _extract_vanilla_layers(bi_node: NbtNode, volume: int) -> tuple[list[int], list[int]]:
    if bi_node.tag_type != TAG_LIST or bi_node.list_elem_type != TAG_LIST or len(bi_node.value) != 2:
        raise NbtFormatError("`block_indices` must be a TAG_List of 2 TAG_Lists")
    layers: list[list[int]] = []
    for idx, sub in enumerate(bi_node.value):
        if sub.tag_type != TAG_LIST:
            raise NbtFormatError(f"`block_indices[{idx}]` is not TAG_List")
        if len(sub.value) == 0:
            layers.append([])
        elif sub.list_elem_type == TAG_INT:
            layers.append(list(sub.value))
        else:
            raise NbtFormatError(
                f"`block_indices[{idx}]` expected element type TAG_Int (3), got {sub.list_elem_type}"
            )
    if len(layers[0]) != len(layers[1]):
        raise NbtFormatError(
            f"`block_indices` layer lengths differ: {len(layers[0])} vs {len(layers[1])}"
        )
    if len(layers[0]) not in (0, volume):
        raise NbtFormatError(
            f"`block_indices` length {len(layers[0])} does not match volume {volume}"
        )
    return layers[0], layers[1]


def _extract_netease_layers(
    nbi_node: NbtNode, bit_count: int, volume: int
) -> tuple[list[int], list[int]]:
    if (
        nbi_node.tag_type != TAG_LIST
        or nbi_node.list_elem_type != TAG_LIST
        or len(nbi_node.value) != 2
    ):
        raise NbtFormatError("`netease_block_indices` must be a TAG_List of 2 TAG_Lists")
    layers: list[list[int]] = []
    for idx, sub in enumerate(nbi_node.value):
        if sub.tag_type != TAG_LIST:
            raise NbtFormatError(f"`netease_block_indices[{idx}]` is not TAG_List")
        if volume == 0 and len(sub.value) == 0:
            layers.append([])
            continue
        if sub.list_elem_type != TAG_BYTE:
            raise NbtFormatError(
                f"`netease_block_indices[{idx}]` expected element type TAG_Byte (1), got {sub.list_elem_type}"
            )
        raw_bytes = bytes(sub.value) if isinstance(sub.value, (bytes, bytearray)) else bytes(
            el.value for el in sub.value
        )
        layers.append(unpack_netease_indices(raw_bytes, volume, bit_count))
    return layers[0], layers[1]


def convert_mcstructure_bytes(
    data: bytes,
    *,
    to_vanilla: bool = False,
    verify: bool = True,
) -> tuple[bytes, str, int, int, int, str]:
    """Convert raw `.mcstructure` bytes.

    Returns `(out_bytes, status, volume, palette_size, bit_count, reason)`.
    """
    root_name, root_node = read_bedrock_nbt(data)
    root_map: dict[str, NbtNode] = root_node.value

    fmt_node = root_map.get("format_version")
    if fmt_node is None or fmt_node.tag_type != TAG_INT or fmt_node.value != 1:
        raise NbtFormatError(
            f"Unsupported `format_version`: {None if fmt_node is None else fmt_node.value}"
        )

    volume = _get_structure_volume(root_map)
    st_node = root_map.get("structure")
    if st_node is None or st_node.tag_type != TAG_COMPOUND:
        raise NbtFormatError("Missing or invalid `structure` TAG_Compound")
    st_map: dict[str, NbtNode] = st_node.value

    default_pal_size, max_pal_size = _get_max_palette_size(st_map)

    has_netease = (
        "netease_block_indices" in st_map
        and "netease_bit_count" in st_map
        and st_map["netease_bit_count"].tag_type == TAG_BYTE
        and st_map["netease_bit_count"].value != 0
    )

    if to_vanilla:
        if not has_netease:
            if "block_indices" not in st_map:
                raise NbtFormatError("Structure has neither `netease_block_indices` nor `block_indices`")
            return data, "already_target", volume, max_pal_size, 0, "Already in vanilla format"

        bc = st_map["netease_bit_count"].value
        layer0, layer1 = _extract_netease_layers(st_map["netease_block_indices"], bc, volume)

        new_st: dict[str, NbtNode] = {}
        inserted = False
        for k, v in st_map.items():
            if k in ("netease_block_indices", "netease_bit_count", "block_indices"):
                if not inserted:
                    new_st["block_indices"] = NbtNode(
                        TAG_LIST,
                        [
                            NbtNode(TAG_LIST, layer0, list_elem_type=TAG_INT),
                            NbtNode(TAG_LIST, layer1, list_elem_type=TAG_INT),
                        ],
                        list_elem_type=TAG_LIST,
                    )
                    inserted = True
            else:
                new_st[k] = v
        if not inserted:
            new_st["block_indices"] = NbtNode(
                TAG_LIST,
                [
                    NbtNode(TAG_LIST, layer0, list_elem_type=TAG_INT),
                    NbtNode(TAG_LIST, layer1, list_elem_type=TAG_INT),
                ],
                list_elem_type=TAG_LIST,
            )
        st_node.value = new_st
        out_bytes = write_bedrock_nbt(root_name, root_node)

        if verify:
            _, check_root = read_bedrock_nbt(out_bytes)
            c0, c1 = _extract_vanilla_layers(
                check_root.value["structure"].value["block_indices"], volume
            )
            if c0 != layer0 or c1 != layer1:
                raise AssertionError("Round-trip verification failed for vanilla conversion")
        return out_bytes, "converted", volume, max_pal_size, bc, ""

    # Target: NetEase optimized format (`netease_block_indices` + `netease_bit_count`)
    if has_netease and "block_indices" not in st_map:
        bc = st_map["netease_bit_count"].value
        if verify:
            _extract_netease_layers(st_map["netease_block_indices"], bc, volume)
        return data, "already_target", volume, max_pal_size, bc, "Already in NetEase optimized format"

    if has_netease:
        bc_src = st_map["netease_bit_count"].value
        layer0, layer1 = _extract_netease_layers(st_map["netease_block_indices"], bc_src, volume)
    elif "block_indices" in st_map:
        layer0, layer1 = _extract_vanilla_layers(st_map["block_indices"], volume)
    else:
        raise NbtFormatError("Structure has neither `block_indices` nor `netease_block_indices`")

    if volume == 0 or len(layer0) == 0:
        return data, "skipped_unsupported", volume, max_pal_size, 0, "Empty structure volume (0 blocks)"
    if default_pal_size <= 0 or max_pal_size > MAX_NETEASE_PALETTE_SIZE:
        return (
            data,
            "skipped_unsupported",
            volume,
            max_pal_size,
            0,
            f"Palette size (default={default_pal_size}, max={max_pal_size}) outside [1, {MAX_NETEASE_PALETTE_SIZE}]",
        )

    max_idx = max(max(layer0), max(layer1))
    min_idx = min(min(layer0), min(layer1))
    if min_idx < -1:
        raise NbtFormatError(f"Invalid negative block index {min_idx} (expected >= -1)")
    effective_pal_size = max(default_pal_size, max_pal_size, max_idx + 1)
    if effective_pal_size > MAX_NETEASE_PALETTE_SIZE:
        return (
            data,
            "skipped_unsupported",
            volume,
            effective_pal_size,
            0,
            f"Effective palette size {effective_pal_size} exceeds {MAX_NETEASE_PALETTE_SIZE}",
        )

    bit_count = compute_netease_bit_count(effective_pal_size)
    packed0 = pack_netease_indices(layer0, bit_count)
    packed1 = pack_netease_indices(layer1, bit_count)

    nbi_node = NbtNode(
        TAG_LIST,
        [
            NbtNode(TAG_LIST, packed0, list_elem_type=TAG_BYTE),
            NbtNode(TAG_LIST, packed1, list_elem_type=TAG_BYTE),
        ],
        list_elem_type=TAG_LIST,
    )
    nbc_node = NbtNode(TAG_BYTE, bit_count)

    new_st = {}
    inserted = False
    for k, v in st_map.items():
        if k in ("block_indices", "netease_block_indices", "netease_bit_count"):
            if not inserted:
                new_st["netease_bit_count"] = nbc_node
                new_st["netease_block_indices"] = nbi_node
                inserted = True
        else:
            new_st[k] = v
    if not inserted:
        new_st["netease_bit_count"] = nbc_node
        new_st["netease_block_indices"] = nbi_node

    st_node.value = new_st
    out_bytes = write_bedrock_nbt(root_name, root_node)

    if verify:
        _, check_root = read_bedrock_nbt(out_bytes)
        check_st = check_root.value["structure"].value
        check_bc = check_st["netease_bit_count"].value
        check_nbi = check_st["netease_block_indices"].value
        dec0 = unpack_netease_indices_reference(bytes(check_nbi[0].value), volume, check_bc)
        dec1 = unpack_netease_indices_reference(bytes(check_nbi[1].value), volume, check_bc)
        if dec0 != layer0 or dec1 != layer1:
            raise AssertionError("Reference decoder verification failed")

    return out_bytes, "converted", volume, effective_pal_size, bit_count, ""


def convert_file(
    src: pathlib.Path,
    dst: pathlib.Path,
    *,
    to_vanilla: bool = False,
    verify: bool = True,
    dry_run: bool = False,
) -> ConversionResult:
    raw = src.read_bytes()
    out_bytes, status, volume, pal_size, bit_count, reason = convert_mcstructure_bytes(
        raw, to_vanilla=to_vanilla, verify=verify
    )

    if not dry_run:
        if status == "converted" or src.resolve() != dst.resolve():
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")
            tmp_path.write_bytes(out_bytes)
            os.replace(tmp_path, dst)

    return ConversionResult(
        source=str(src),
        destination=str(dst),
        status=status,
        before_bytes=len(raw),
        after_bytes=len(out_bytes),
        volume=volume,
        palette_size=pal_size,
        bit_count=bit_count,
        reason=reason,
    )


def convert_path(
    input_path: pathlib.Path,
    output_path: pathlib.Path | None,
    *,
    in_place: bool = False,
    to_vanilla: bool = False,
    verify: bool = True,
    dry_run: bool = False,
) -> list[ConversionResult]:
    if not input_path.exists():
        raise FileNotFoundError(f"Input path does not exist: {input_path}")

    if in_place and output_path is not None:
        raise ValueError("Cannot specify both `--output` and `--in-place`")
    if not in_place and not dry_run and output_path is None:
        raise ValueError("Specify `-o/--output <path>`, `--in-place`, or `--dry-run`")

    results: list[ConversionResult] = []
    if input_path.is_file():
        dst = input_path if (in_place or output_path is None) else (
            output_path / input_path.name if output_path.is_dir() else output_path
        )
        results.append(
            convert_file(
                input_path,
                dst,
                to_vanilla=to_vanilla,
                verify=verify,
                dry_run=dry_run,
            )
        )
        return results

    files = sorted(input_path.rglob("*.mcstructure"))
    dst_root = input_path if (in_place or output_path is None) else output_path
    for f in files:
        rel = f.relative_to(input_path)
        results.append(
            convert_file(
                f,
                dst_root / rel,
                to_vanilla=to_vanilla,
                verify=verify,
                dry_run=dry_run,
            )
        )
    return results


def build_summary(results: list[ConversionResult]) -> dict[str, Any]:
    total_before = sum(r.before_bytes for r in results)
    total_after = sum(r.after_bytes for r in results)
    saved = total_before - total_after
    ratio_pct = (saved / total_before * 100.0) if total_before > 0 else 0.0
    return {
        "total_files": len(results),
        "converted": sum(1 for r in results if r.status == "converted"),
        "already_target": sum(1 for r in results if r.status == "already_target"),
        "skipped_unsupported": sum(1 for r in results if r.status == "skipped_unsupported"),
        "before_bytes": total_before,
        "after_bytes": total_after,
        "saved_bytes": saved,
        "saved_percent": round(ratio_pct, 2),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert Bedrock .mcstructure files to NetEase optimized bit-packed format."
    )
    parser.add_argument(
        "input",
        type=pathlib.Path,
        help="Source .mcstructure file or directory to scan recursively",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=pathlib.Path,
        default=None,
        help="Destination .mcstructure file or directory",
    )
    parser.add_argument(
        "-i",
        "--in-place",
        action="store_true",
        help="Overwrite .mcstructure files in place atomically",
    )
    parser.add_argument(
        "--to-vanilla",
        action="store_true",
        help="Reverse conversion: unpack NetEase format back to vanilla `block_indices`",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip post-conversion decode verification",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute conversion & compression stats without writing files",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON report to stdout",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="List per-file conversion details",
    )

    args = parser.parse_args(argv)
    results = convert_path(
        args.input,
        args.output,
        in_place=args.in_place,
        to_vanilla=args.to_vanilla,
        verify=not args.no_verify,
        dry_run=args.dry_run,
    )
    summary = build_summary(results)

    if args.json:
        payload: dict[str, Any] = {"summary": summary}
        if args.verbose:
            payload["files"] = [r.__dict__ for r in results]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.verbose:
        for r in results:
            diff = r.before_bytes - r.after_bytes
            pct = (diff / r.before_bytes * 100.0) if r.before_bytes else 0.0
            extra = f" ({r.reason})" if r.reason else ""
            print(
                f"[{r.status}] {r.source} -> {r.before_bytes:,}B -> {r.after_bytes:,}B "
                f"(-{pct:.1f}%, vol={r.volume}, pal={r.palette_size}, bits={r.bit_count}){extra}"
            )

    mode_label = "NetEase -> Vanilla" if args.to_vanilla else "Vanilla -> NetEase Optimized"
    dry_prefix = "[DRY-RUN] " if args.dry_run else ""
    print(
        f"{dry_prefix}{mode_label}: {summary['converted']}/{summary['total_files']} converted "
        f"(already={summary['already_target']}, skipped={summary['skipped_unsupported']}), "
        f"{summary['before_bytes']:,} B -> {summary['after_bytes']:,} B "
        f"(saved {summary['saved_bytes']:,} B, {summary['saved_percent']:.2f}%)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
