#!/usr/bin/env python3
"""Self-contained unit and round-trip tests for mcstructure_optimizer.py."""

from __future__ import annotations

import json
import pathlib
import random
import tempfile
import unittest

import mcstructure_optimizer as opt


def _make_block_entry(name: str, states: dict[str, opt.NbtNode] | None = None) -> opt.NbtNode:
    return opt.NbtNode(
        opt.TAG_COMPOUND,
        {
            "name": opt.NbtNode(opt.TAG_STRING, name.encode("utf-8")),
            "states": opt.NbtNode(opt.TAG_COMPOUND, states or {}),
            "version": opt.NbtNode(opt.TAG_INT, 18153475),
        },
    )


def _build_vanilla_mcstructure(
    size: tuple[int, int, int],
    palette_size: int,
    layer0: list[int],
    layer1: list[int],
    *,
    with_block_entity: bool = False,
) -> bytes:
    pal = [
        _make_block_entry(
            f"minecraft:block_{i}",
            {"weirdo_direction": opt.NbtNode(opt.TAG_INT, i % 4)},
        )
        for i in range(palette_size)
    ]
    bpd: dict[str, opt.NbtNode] = {}
    if with_block_entity:
        bpd["0"] = opt.NbtNode(
            opt.TAG_COMPOUND,
            {
                "block_entity_data": opt.NbtNode(
                    opt.TAG_COMPOUND,
                    {
                        "id": opt.NbtNode(opt.TAG_STRING, b"Chest"),
                        "CustomName": opt.NbtNode(opt.TAG_STRING, "测试箱子".encode("utf-8")),
                    },
                )
            },
        )
    root = opt.NbtNode(
        opt.TAG_COMPOUND,
        {
            "format_version": opt.NbtNode(opt.TAG_INT, 1),
            "size": opt.NbtNode(opt.TAG_LIST, list(size), list_elem_type=opt.TAG_INT),
            "structure_world_origin": opt.NbtNode(
                opt.TAG_LIST, [0, 0, 0], list_elem_type=opt.TAG_INT
            ),
            "structure": opt.NbtNode(
                opt.TAG_COMPOUND,
                {
                    "block_indices": opt.NbtNode(
                        opt.TAG_LIST,
                        [
                            opt.NbtNode(opt.TAG_LIST, layer0, list_elem_type=opt.TAG_INT),
                            opt.NbtNode(opt.TAG_LIST, layer1, list_elem_type=opt.TAG_INT),
                        ],
                        list_elem_type=opt.TAG_LIST,
                    ),
                    "entities": opt.NbtNode(opt.TAG_LIST, [], list_elem_type=opt.TAG_COMPOUND),
                    "palette": opt.NbtNode(
                        opt.TAG_COMPOUND,
                        {
                            "default": opt.NbtNode(
                                opt.TAG_COMPOUND,
                                {
                                    "block_palette": opt.NbtNode(
                                        opt.TAG_LIST, pal, list_elem_type=opt.TAG_COMPOUND
                                    ),
                                    "block_position_data": opt.NbtNode(opt.TAG_COMPOUND, bpd),
                                },
                            )
                        },
                    ),
                },
            ),
        },
    )
    return opt.write_bedrock_nbt(b"", root)


class TestMcStructureOptimizer(unittest.TestCase):
    def test_compute_bit_count(self) -> None:
        for p in [1, 2, 3, 4, 7, 8, 15, 16, 17, 255, 256, 413, 1024, 65535, 0x1FFFF]:
            expected = 1
            while (1 << expected) <= p:
                expected += 1
            self.assertEqual(opt.compute_netease_bit_count(p), expected)

        with self.assertRaises(ValueError):
            opt.compute_netease_bit_count(0)
        with self.assertRaises(ValueError):
            opt.compute_netease_bit_count(0x20000)

    def test_pack_unpack_matches_reference_decoder_all_bit_widths(self) -> None:
        rng = random.Random(20261201)
        for bit_count in range(1, 18):
            max_idx = (1 << bit_count) - 2
            for volume in [1, 2, 3, 7, 8, 9, 15, 16, 17, 63, 64, 65, 511, 512, 513, 1029]:
                indices = [rng.randint(-1, max_idx) for _ in range(volume)]
                indices[0] = -1
                indices[-1] = max_idx
                if volume > 2:
                    indices[volume // 2] = 0

                packed = opt.pack_netease_indices(indices, bit_count)
                self.assertEqual(len(packed), (volume * bit_count + 7) // 8)

                fast_dec = opt.unpack_netease_indices(packed, volume, bit_count)
                ref_dec = opt.unpack_netease_indices_reference(packed, volume, bit_count)
                self.assertEqual(fast_dec, indices)
                self.assertEqual(ref_dec, indices)

    def test_all_nbt_tag_types_round_trip(self) -> None:
        root = opt.NbtNode(
            opt.TAG_COMPOUND,
            {
                "b": opt.NbtNode(opt.TAG_BYTE, 0xFE),
                "s": opt.NbtNode(opt.TAG_SHORT, -12345),
                "i": opt.NbtNode(opt.TAG_INT, -123456789),
                "l": opt.NbtNode(opt.TAG_LONG, -987654321012345),
                "f": opt.NbtNode(opt.TAG_FLOAT, b"\x00\x00\x00\x80"),  # -0.0f
                "d": opt.NbtNode(opt.TAG_DOUBLE, b"\x00\x00\x00\x00\x00\x00\x00\x80"),  # -0.0
                "ba": opt.NbtNode(opt.TAG_BYTE_ARRAY, b"\x01\x02\xff"),
                "str": opt.NbtNode(opt.TAG_STRING, "结构测试".encode("utf-8")),
                "empty_list": opt.NbtNode(opt.TAG_LIST, [], list_elem_type=opt.TAG_COMPOUND),
                "ia": opt.NbtNode(opt.TAG_INT_ARRAY, b"\x01\x00\x00\x00\xff\xff\xff\xff"),
                "la": opt.NbtNode(
                    opt.TAG_LONG_ARRAY,
                    b"\x01\x00\x00\x00\x00\x00\x00\x00\xff\xff\xff\xff\xff\xff\xff\xff",
                ),
            },
        )
        raw = opt.write_bedrock_nbt(b"", root)
        name2, root2 = opt.read_bedrock_nbt(raw)
        self.assertEqual(name2, b"")
        self.assertEqual(opt.write_bedrock_nbt(name2, root2), raw)

    def test_mcstructure_byte_exact_round_trip_and_cli(self) -> None:
        rng = random.Random(42)
        cases = [
            ((4, 3, 4), 1),    # 1-bit
            ((8, 6, 8), 12),   # 4-bit + Layer 1 waterlogging + block entity
            ((16, 4, 9), 300), # 9-bit (>1 byte per block, >512 chunk boundary)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            in_dir = tmp_dir / "in"
            out_dir = tmp_dir / "out"
            in_dir.mkdir()

            for idx, (dims, pal_sz) in enumerate(cases):
                vol = dims[0] * dims[1] * dims[2]
                l0 = [rng.randint(-1, pal_sz - 1) for _ in range(vol)]
                l1 = [(-1 if i % 5 else rng.randint(0, pal_sz - 1)) for i in range(vol)]
                van = _build_vanilla_mcstructure(
                    dims, pal_sz, l0, l1, with_block_entity=(idx == 1)
                )
                (in_dir / f"case_{idx}.mcstructure").write_bytes(van)

                opt_bytes, status, _, _, bc, _ = opt.convert_mcstructure_bytes(van, verify=True)
                self.assertEqual(status, "converted")
                self.assertEqual(bc, pal_sz.bit_length())

                # Idempotency
                opt2, status2, *_ = opt.convert_mcstructure_bytes(opt_bytes, verify=True)
                self.assertEqual(status2, "already_target")
                self.assertEqual(opt2, opt_bytes)

                # Byte-exact reverse back to vanilla
                van2, status3, *_ = opt.convert_mcstructure_bytes(
                    opt_bytes, to_vanilla=True, verify=True
                )
                self.assertEqual(status3, "converted")
                self.assertEqual(van2, van)

            rc = opt.main([str(in_dir), "-o", str(out_dir), "--json"])
            self.assertEqual(rc, 0)
            for idx in range(len(cases)):
                orig = (in_dir / f"case_{idx}.mcstructure").read_bytes()
                converted = (out_dir / f"case_{idx}.mcstructure").read_bytes()
                restored, *_ = opt.convert_mcstructure_bytes(converted, to_vanilla=True)
                self.assertEqual(restored, orig)


if __name__ == "__main__":
    unittest.main()
