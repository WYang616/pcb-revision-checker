# PCB 改版核对助手

比较同一块板的两份嘉立创 EDA 单页原理图工程，指出器件或网络改动影响了哪些端点，并给出复核建议。可选提供计划清单，用来检查漏改、改错目标值和计划外连接变化。输出中文摘要和 Markdown 报告。

## 从工程运行

在 Windows 上安装 Python 3.10 或更新版本，打开嘉立创 EDA 专业版 4.1.126。终端应能调用 `lceda-pro`，也可通过 `--eda` 指定可执行文件。每个 `.eprj3` 应连同 `sch` 等伴随文件保存在独立工程目录。程序复制完整工程后导出，报告须放在输入工程目录之外。

```powershell
python pcb_audit.py examples/base/Board.eprj3 examples/normal/Board.eprj3 --plan examples/plan.json --report audit-report.md
```

也可以直接比较已保存的快照。此模式只需 Python。

```powershell
python pcb_audit.py examples/exports/base.snapshot.json examples/exports/rewire.snapshot.json --plan examples/plan.json --report audit-report.md
```

## 影响提醒

无需准备计划清单。报告前部会优先提示删器件、原连接消失和疑似电源或地网络变动，并列出可在原理图中定位的位号和引脚。网络改名会报告不变的成员，并提示复核网标和 PCB 同步。程序会用两版原理图的器件位号确认删除。只有 BOM 和网表时，位号同时消失会标为疑似删除。仅从 BOM 消失、原理图或网表仍有位号的情况会单独提示检查 BOM 设置。

```powershell
python pcb_audit.py examples/base/Board.eprj3 examples/remove/Board.eprj3 --report audit-report.md
```

这个样例删除了原本跨在 `SENSE` 与 `GND` 间的 `R12`。报告定位 `J2.2` 和 `J2.3`，并提示复核这条电阻通路是否仍需要。建议根据 BOM、原理图网表及可识别的网名生成。引脚是否有意留空、可替换器件，以及电源连接是否符合设计意图，需看原理图和器件引脚定义。

## 清单格式

清单是 JSON 数组，字段 `value` 表示器件参数，`net` 表示引脚所连网络。连接项须填写 `pin`。`old` 可省略，填写后会作为基准值验收条件。位号和引脚号须与导出一致。省略 `--plan` 时报告客观差异及相应建议。显式传入空数组则表示本次没有计划改动。

```json
[
  {"ref": "R12", "field": "value", "old": "10 kΩ", "expected": "4.7 kΩ"},
  {"ref": "J2", "pin": "3", "field": "net", "old": "GND", "expected": "3V3"}
]
```

阻值常见等价写法会规范化，例如 `4K7` 和 `4700Ω`。连接差异列出改接的引脚，其说明列出受影响端点及断开或连上的关系。成员相同的网络改名按网络记录一次。项目读取失败或导出不完整时，报告列出受影响范围，BOM 和网表可分别成功或失败。

器件参数使用 BOM 的 `Value`，连接使用官方网表中的引脚成员。基准和待核对工程须为实测版本、单页、位号稳定。报告面向发板前复核，投板前仍需按项目流程执行 ERC、DRC 和人工审查。

| 退出码 | 含义 |
| --- | --- |
| `0` | 已核对且无计划内未完成或计划外改动，或无清单且客观差异报告已生成 |
| `1` | 有计划内未完成或计划外改动 |
| `2` | 有未核对项，或输入、输出无法处理 |

## 验收

```powershell
python -m unittest -v
```

以下命令在仓库根目录运行。`examples/exports` 保存由对应样例工程实测导出的 BOM、网表和归一化快照。`examples/reports` 保存实际验收报告。[查看 A–E 基础验收演示](examples/demo.mp4)

| 用例 | 待核对输入 | 清单 | 预期 |
| --- | --- | --- | --- |
| A 正常 | `examples/normal/Board.eprj3` | `examples/plan.json` | R12 完成，退出 `0` |
| B 误改 | `examples/rewire/Board.eprj3` | `examples/plan.json` | R12 完成，J2.3 从 GND 接到 3V3，计划外改动 1 项，退出 `1` |
| C 漏改 | `examples/base/Board.eprj3` | `examples/plan.json` | R12 仍是 10 kΩ，退出 `1` |
| D 空网表 | `examples/exports/empty-net.snapshot.json` | `examples/plan.json` | 模拟网表导出为空，R12 完成，连接未核对，退出 `2` |
| E 改名 | `examples/rename/Board.eprj3` | 省略 | `SENSE` 改名为 `SENSE_REV`，端点未变，退出 `0` |
| F 删器件 | `examples/remove/Board.eprj3` | 省略 | 提醒删除 R12 对 J2.2、J2.3 的影响，退出 `0` |

所有用例的基准均为 `examples/base/Board.eprj3`，D 也可用 `examples/exports/base.snapshot.json` 离线复现。将表中的待核对输入作为第二个位置参数，清单通过 `--plan` 指定。B 是有意接错的验收样例，当前 DRC 返回一条 `SHOWDANDLING` 警告（`$1N5`）。
