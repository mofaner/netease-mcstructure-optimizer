# netease-mcstructure-optimizer

将《我的世界》基岩版（Minecraft Bedrock）原版 `.mcstructure` 结构文件无损转换为**网易中国版（3.10+）位压缩优化格式**（`netease_bit_count` + `netease_block_indices`）的零依赖 Python 工具，同时支持逆向还原回原版格式。

## 特性

- **零第三方依赖**：纯 Python 标准库（`>= 3.9`）实现完整的小端未压缩 Bedrock NBT 读写器与高速位流打包器，单文件脚本可直接拷贝使用或通过 `pip` 安装。
- **100% 无损双向转换**：完整保留 `size`、`structure_world_origin`、`palette`（含自定义状态与多变体调色板）、`block_position_data`（箱子、拼图方块等方块实体 NBT）、`entities`、主方块层（Layer 0）与含水附加层（Layer 1），还原回原版格式可达字节级一致。
- **内置逐格解码校验**：每次转换默认通过与引擎一致的流式位解码器回读核验双层方块索引，杜绝静默损坏。
- **支持批量与原地原子更新**：支持单文件、目录递归转换、`--in-place` 临时文件原子替换、`--dry-run` 压缩率预览与 `--json` 结构化统计输出。

---

## 格式说明

原版 `.mcstructure` 在 `structure.block_indices` 中使用两个 `TAG_List<TAG_Int>` 数组（主层与含水附加层），无论调色板大小如何，每个方块固定占用 `4 × 2 = 8` 字节。

网易基岩版引擎在保持小端未压缩 NBT 其余字段不变的前提下，支持将 `block_indices` 替换为以下两个字段：

- **`netease_bit_count`（`TAG_Byte`）**  
  当调色板大小 `P` 满足 `1 <= P <= 131071`（`< 0x20000`）时，取满足 `(1 << b) > P` 的最小位宽 `b`（即 `P.bit_length()`），用于编码 `0..P` 共 `P + 1` 种无符号状态值。
- **`netease_block_indices`（`TAG_List<TAG_List<TAG_Byte>>`，固定 2 个子列表）**  
  - `[0]` 为主方块层（Layer 0），`[1]` 为附加/含水层（Layer 1），长度均为 `ceil(volume * bit_count / 8)` 字节。
  - 每个有符号方块索引 `idx`（`-1` 为 `structure_void` 结构空位，`0..P-1` 为 `block_palette` 下标）映射为无符号整数 `u = idx + 1`，按 **MSB-first（高位在前）** 连续写入比特流，末字节不足 8 位时低位补 `0`。

---

## 实测压缩率数据

基于某大型基岩版模组真实结构库（共 **939** 个 `.mcstructure` 文件，包含大量多旋转拼图建筑、箱子/拼图方块实体及双层含水结构）实测结果：

### 整包汇总

| 指标 | 数值 |
| --- | ---: |
| 结构文件总数 | **939** 个 |
| 原版格式总大小 | **42,482,039 B**（40.51 MB） |
| 网易优化格式总大小 | **14,102,116 B**（13.45 MB） |
| 净节省体积 | **28,379,923 B**（27.07 MB） |
| **整包平均压缩率** | **-66.80%**（体积约为原版的 **1/3**） |

### 不同规模单文件实测对比

| 结构类型 | 尺寸 (`X×Y×Z`) | 总格数 | 调色板数 (`P`) | 位宽 (`bits`) | 原版大小 | 优化后大小 | 压缩率 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 大型神殿主体 | `47×48×47` | 106,032 | 73 | 7 | 856,513 B | 193,842 B | **-77.37%** |
| 大型风暴密室 | `47×35×47` | 77,315 | 88 | 7 | 629,728 B | 146,539 B | **-76.73%** |
| 中型竞技场片段 | `41×22×41` | 36,982 | 91 | 7 | 305,705 B | 74,598 B | **-75.60%** |
| 含水走廊片段（含 Layer 1） | `11×11×38` | 4,598 | 42 | 6 | 41,479 B | 11,622 B | **-71.98%** |
| 双层塔楼底座 | `28×18×28` | 14,112 | 117 | 7 | 132,126 B | 43,955 B | **-66.73%** |
| 多方块实体小屋 | `32×26×32` | 26,624 | 224 | 8 | 243,395 B | 83,680 B | **-65.62%** |
| 跨字节大调色板庄园 | `40×38×47` | 71,440 | 344 | 9 | 628,346 B | 217,595 B | **-65.37%** |
| 小型祭坛结构 | `11×6×11` | 726 | 25 | 5 | 8,437 B | 3,566 B | **-57.73%** |

> 注：由于 `palette` 与 `block_position_data` 本身保持标准 NBT 不变，结构体积越大、调色板种类越精简，整体文件缩减比例越高（单文件最高可达 **75% ~ 80%+**）。

---

## 安装与使用

### 安装

可直接运行单文件 `mcstructure_optimizer.py`，也可通过 `pip` 安装命令行入口：

```bash
pip install .
```

### 命令行用法

```bash
# 1. 转换单个文件（默认自动执行解码一致性校验）
python mcstructure_optimizer.py input.mcstructure -o output.mcstructure

# 2. 递归转换整个行为包 structures 目录到新目录
python mcstructure_optimizer.py ./behavior_pack/structures -o ./behavior_pack/structures_opt

# 3. 预览目录转换前后的体积收益（不修改任何文件）
python mcstructure_optimizer.py ./behavior_pack/structures --dry-run

# 4. 原地原子替换整个目录中的所有 .mcstructure（幂等：已优化文件自动跳过）
python mcstructure_optimizer.py ./behavior_pack/structures --in-place

# 5. 将网易优化格式逆向还原回原版 block_indices 格式（便于导入第三方编辑器）
python mcstructure_optimizer.py optimized.mcstructure -o vanilla.mcstructure --to-vanilla

# 6. 输出 JSON 格式统计报告（适合接入打包流水线）
python mcstructure_optimizer.py ./behavior_pack/structures --in-place --json
```

### 作为 Python 库调用

```python
import pathlib
from mcstructure_optimizer import convert_mcstructure_bytes

raw = pathlib.Path("house.mcstructure").read_bytes()

# 原版 -> 网易优化版
opt_bytes, status, volume, palette_size, bit_count, reason = convert_mcstructure_bytes(raw)
if status == "converted":
    pathlib.Path("house_opt.mcstructure").write_bytes(opt_bytes)

# 网易优化版 -> 原版
vanilla_bytes, *_ = convert_mcstructure_bytes(opt_bytes, to_vanilla=True)
```

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
