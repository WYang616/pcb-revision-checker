# PCB 改版核对助手

比较同一块板的两份嘉立创 EDA 单页原理图工程。可选提供计划清单，用来检查漏改、改错目标值和计划外连接变化。输出中文摘要和 Markdown 报告。

## 从工程运行

在 Windows 上安装 Python 3.10 或更新版本，打开嘉立创 EDA 专业版 4.1.126。终端应能调用 `lceda-pro`，也可通过 `--eda` 指定可执行文件。每个 `.eprj3` 应连同 `sch` 等伴随文件保存在独立工程目录。程序复制完整工程后导出，报告须放在输入工程目录之外。

```powershell
python pcb_audit.py examples/base/Board.eprj3 examples/normal/Board.eprj3 --plan examples/plan.json --report audit-report.md
```

也可以直接比较已保存的快照。此模式只需 Python。

```powershell
python pcb_audit.py examples/exports/base.snapshot.json examples/exports/rewire.snapshot.json --plan examples/plan.json --report audit-report.md
```

## 清单格式

清单是 JSON 数组，字段 `value` 表示器件参数，`net` 表示引脚所连网络。连接项须填写 `pin`。`old` 可省略，填写后会作为基准值验收条件。位号和引脚号须与导出一致。省略 `--plan` 时只报告客观差异。显式传入空数组则表示本次没有计划改动。

```json
[
  {"ref": "R12", "field": "value", "old": "10 kΩ", "expected": "4.7 kΩ"},
  {"ref": "J2", "pin": "3", "field": "net", "old": "GND", "expected": "3V3"}
]
```

阻值常见等价写法会规范化，例如 `4K7` 和 `4700Ω`。连接差异列出改接的引脚，其说明列出受影响端点及断开或连上的关系。成员相同的网络改名按网络记录一次。项目读取失败或导出不完整时，报告列出受影响范围，BOM 和网表可分别成功或失败。

首版的器件增删以导出 BOM 可见的位号为范围，参数使用 `Value`，连接使用官方网表中的引脚成员。基准和待核对工程须为实测版本、单页、位号稳定。报告面向发板前复核，投板前仍需按项目流程执行 ERC、DRC 和人工审查。

| 退出码 | 含义 |
| --- | --- |
| `0` | 已核对且无计划内未完成或计划外改动，或无清单且客观差异报告已生成 |
| `1` | 有计划内未完成或计划外改动 |
| `2` | 有未核对项，或输入、输出无法处理 |

## 验收

```powershell
python -m unittest -v
```

以下命令在仓库根目录运行。`examples/exports` 保存由对应样例工程实测导出的 BOM、网表和归一化快照。`examples/reports` 保存实际验收报告。[查看演示视频](examples/demo.mp4)

| 用例 | 待核对输入 | 清单 | 预期 |
| --- | --- | --- | --- |
| A 正常 | `examples/normal/Board.eprj3` | `examples/plan.json` | R12 完成，退出 `0` |
| B 误改 | `examples/rewire/Board.eprj3` | `examples/plan.json` | R12 完成，J2.3 从 GND 接到 3V3，计划外改动 1 项，退出 `1` |
| C 漏改 | `examples/base/Board.eprj3` | `examples/plan.json` | R12 仍是 10 kΩ，退出 `1` |
| D 空网表 | `examples/exports/empty-net.snapshot.json` | `examples/plan.json` | 模拟网表导出为空，R12 完成，连接未核对，退出 `2` |
| E 改名 | `examples/rename/Board.eprj3` | 省略 | `SENSE` 改名为 `SENSE_REV`，端点未变，退出 `0` |

所有用例的基准均为 `examples/base/Board.eprj3`，D 也可用 `examples/exports/base.snapshot.json` 离线复现。将表中的待核对输入作为第二个位置参数，清单通过 `--plan` 指定。B 是有意接错的验收样例，当前 DRC 返回一条 `SHOWDANDLING` 警告（`$1N5`）。
