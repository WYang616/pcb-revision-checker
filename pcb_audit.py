"""Compare two EasyEDA schematic snapshots and check a revision plan."""

import argparse
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile


Pin = tuple[str, str]
Key = tuple[str, ...]
STATUSES = ('按计划完成', '计划内未完成', '计划外改动', '未核对', '客观差异')


@dataclass(frozen=True)
class Network:
    name: str
    pins: frozenset[Pin]


@dataclass
class Snapshot:
    source: str
    version: str
    components: dict[str, str | None] | None
    connections: dict[Pin, Network] | None
    issues: dict[str, str]


@dataclass(frozen=True)
class Finding:
    key: Key
    status: str
    old: str | None = None
    actual: str | None = None
    expected: str | None = None
    reason: str = ''


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def decode_snapshot(data, source):
    if not isinstance(data, dict) or data.get('schema') != 1:
        raise ValueError('不支持的工程快照格式')
    issues = data.get('issues', {})
    if not isinstance(issues, dict) or any(key not in ('value', 'net') or not nonempty(reason)
                                          for key, reason in issues.items()):
        raise ValueError('快照的 issues 必须是按检查项记录的说明')
    issues = issues.copy()
    components = None
    rows = data.get('components')
    if 'value' not in issues and isinstance(rows, list) and rows:
        try:
            components = {}
            for row in rows:
                ref, value = row['ref'], row.get('value')
                if not nonempty(ref) or ref in components:
                    raise ValueError(f'位号缺失或重复（{ref!r}）')
                components[ref] = value.strip() if nonempty(value) else None
        except (TypeError, AttributeError, KeyError, ValueError) as exc:
            components = None
            issues['value'] = f'器件清单无法可靠读取（{exc}）'
    else:
        issues.setdefault('value', '器件清单为空或不可读取')

    connections = None
    rows = data.get('nets')
    if 'net' not in issues and isinstance(rows, list) and rows:
        try:
            connections = {}
            names = set()
            for row in rows:
                if not nonempty(row['name']) or not row['pins']:
                    raise ValueError('网名或端点缺失')
                if row['name'] in names:
                    raise ValueError(f'网名重复（{row["name"]}）')
                names.add(row['name'])
                pins = set()
                for pin in row['pins']:
                    if not isinstance(pin, list) or len(pin) != 2 or not all(map(nonempty, pin)):
                        raise ValueError('端点必须包含位号和引脚号')
                    endpoint = tuple(pin)
                    if endpoint in pins or endpoint in connections:
                        raise ValueError(f'端点重复（{".".join(endpoint)}）')
                    pins.add(endpoint)
                network = Network(row['name'], frozenset(pins))
                connections.update(dict.fromkeys(pins, network))
        except (TypeError, AttributeError, KeyError, ValueError) as exc:
            connections = None
            issues['net'] = f'网表无法可靠读取（{exc}）'
    else:
        issues.setdefault('net', '网表为空或不可读取')
    return Snapshot(source, data.get('version') or '未提供', components, connections, issues)


def resistance(value):
    value = re.sub(r'\s+', '', value)
    embedded = re.fullmatch(r'(\d+)([RkKMm])(\d+)(?:[ΩΩ])?', value)
    if embedded:
        whole, prefix, fraction = embedded.groups()
        number = f'{whole}.{fraction}'
    else:
        match = re.fullmatch(r'(\d+(?:\.\d+)?)([RkKMm]?)(?:[ΩΩ]|[Oo][Hh][Mm][Ss]?)?', value)
        if not match:
            return None
        number, prefix = match.groups()
    powers = {'': 0, 'R': 0, 'k': 3, 'K': 3, 'M': 6, 'm': -3}
    return Decimal(number) * (Decimal(10) ** powers[prefix])


def equal_value(key, left, right):
    if left == right:
        return True
    if key[0] == 'value' and key[1].upper().startswith('R') and left is not None and right is not None:
        normalized = resistance(left)
        return normalized is not None and normalized == resistance(right)
    return False


def load_plan(path):
    if path is None:
        return None
    rows = read_json(path)
    if not isinstance(rows, list):
        raise ValueError('计划清单必须是 JSON 数组')
    plan = {}
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict) or row.get('field') not in ('value', 'net'):
            raise ValueError(f'第 {index} 条计划的 field 必须为 value 或 net')
        field = row['field']
        required = ('ref', 'expected') if field == 'value' else ('ref', 'pin', 'expected')
        if not all(nonempty(row.get(name)) for name in required) or (
            'old' in row and not nonempty(row['old'])
        ):
            raise ValueError(f'第 {index} 条计划缺少位号、目标值、引脚号或有效原值')
        key = (field, row['ref']) if field == 'value' else (field, row['ref'], row['pin'])
        if key in plan:
            raise ValueError(f'第 {index} 条计划重复定义 {".".join(key[1:])}')
        plan[key] = (row.get('old'), row['expected'])
    return plan


def appearance(snapshot, key):
    if key[0] == 'value':
        return snapshot.components.get(key[1]) if snapshot.components is not None else None
    network = snapshot.connections.get(key[1:]) if snapshot.connections is not None else None
    return network.name if network else None


def diff(base, target):
    differences = {}
    if base.components is not None and target.components is not None:
        for ref in sorted(base.components.keys() | target.components.keys()):
            key = ('value', ref)
            old, new = appearance(base, key), appearance(target, key)
            if ref not in base.components or ref not in target.components:
                differences[key] = (old, new, '器件新增' if ref not in base.components else '器件删除')
            elif None not in (old, new) and not equal_value(key, old, new):
                differences[key] = (old, new, '参数变化')

    if base.connections is not None and target.connections is not None:
        renames = set()
        for pin in sorted(base.connections.keys() | target.connections.keys()):
            old, new = base.connections.get(pin), target.connections.get(pin)
            if old == new:
                continue
            if old and new and old.pins == new.pins:
                if old.pins not in renames:
                    renames.add(old.pins)
                    members = '、'.join('.'.join(member) for member in sorted(old.pins))
                    differences[('rename', *pin)] = (old.name, new.name, f'网络改名，端点 {members}')
                continue
            if old and new and old.name == new.name:
                # Peers on the original named network are listed on the moved pins.
                continue
            old_peers = old.pins - {pin} if old else set()
            new_peers = new.pins - {pin} if new else set()
            removed = '、'.join('.'.join(peer) for peer in sorted(old_peers - new_peers))
            added = '、'.join('.'.join(peer) for peer in sorted(new_peers - old_peers))
            reason = '引脚连接变化'
            if removed:
                reason += f'，断开 {removed}'
            if added:
                reason += f'，连至 {added}'
            differences[('net', *pin)] = (
                old.name if old else None,
                new.name if new else None,
                reason,
            )
    return differences


def audit(base, target, plan):
    differences = diff(base, target)
    findings = []
    planned_renames = set()
    fields = {'value': '器件参数', 'net': '引脚连接'}
    for snapshot, counterpart, label in ((base, target, '基准版'), (target, base, '待核对版')):
        for field, reason in sorted(snapshot.issues.items()):
            if field == 'net' and counterpart.connections:
                pins = sorted(counterpart.connections)
                examples = '、'.join('.'.join(pin) for pin in pins[:8])
                reason += f'；另一版有 {len(pins)} 个已知连接端点（{examples}{" 等" if len(pins) > 8 else ""}）'
            findings.append(Finding(('scope', label, fields[field]), '未核对', reason=reason))

    for key, (old_expected, expected) in (plan or {}).items():
        field = key[0]
        old, new = appearance(base, key), appearance(target, key)
        if field in base.issues or field in target.issues:
            status, reason = '未核对', '基准版或待核对版的对应数据不可用'
        elif old is None or new is None:
            status, reason = '未核对', '位号、引脚归属或参数无法确认'
            if field == 'value' and key in differences and differences[key][2] == '器件删除':
                status, reason = '计划内未完成', '待核对版的器件已删除'
        elif old_expected is not None and not equal_value(key, old, old_expected):
            status, reason = '计划内未完成', f'基准值不符合清单原值 {old_expected}'
        elif equal_value(key, new, expected):
            status, reason = '按计划完成', ''
            if field == 'net':
                old_pins = base.connections[key[1:]].pins
                new_pins = target.connections[key[1:]].pins
                if old == new and old_pins != new_pins:
                    status, reason = '计划内未完成', '网名符合期望，但连接端点发生变化'
                elif old != new and old_pins == new_pins:
                    rename_key = ('rename', *min(old_pins))
                    planned_renames.add(rename_key)
                    reason = differences[rename_key][2]
        else:
            status, reason = '计划内未完成', '实际值与期望值不同'
        if field == 'net' and key in differences and status != '未核对':
            evidence = differences[key][2]
            reason = f'{reason}；{evidence}' if reason else evidence
        findings.append(Finding(key, status, old, new, expected, reason))

    if base.components is not None and target.components is not None:
        for ref in sorted(base.components.keys() & target.components.keys()):
            key = ('value', ref)
            old, new = appearance(base, key), appearance(target, key)
            comparable = old is not None or new is not None or re.fullmatch(r'R\d+', ref, re.IGNORECASE)
            if comparable and None in (old, new) and key not in (plan or {}):
                findings.append(Finding(key, '未核对', old, new, reason='基准版或待核对版的参数缺失'))

    for key, (old, new, reason) in sorted(differences.items()):
        if key not in (plan or {}) and key not in planned_renames:
            status = '客观差异' if plan is None else '计划外改动'
            findings.append(Finding(key, status, old, new, reason=reason))
    return findings


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def cell(value):
    return str(value if value is not None else '—').replace('\\', '\\\\').replace('|', '\\|').replace('\r', ' ').replace('\n', ' ')


def summarize(findings, has_plan):
    counts = Counter(item.status for item in findings)
    statuses = STATUSES[:4] if has_plan else STATUSES[3:]
    summary = '，'.join(f'{status} {counts[status]}' for status in statuses)
    return summary + '（计数仅涵盖已判定项；另有检查未完成）' if counts['未核对'] else summary


def report(base, target, findings, has_plan):
    labels = {'value': '器件参数', 'net': '引脚连接', 'rename': '网络改名', 'scope': '检查范围'}
    lines = [
        '# PCB 改版核对报告', '',
        f'- 基准版 {cell(base.source)}（{cell(base.version)}）',
        f'- 待核对版 {cell(target.source)}（{cell(target.version)}）',
        '- 核对范围 单页原理图的器件位号、参数及引脚连接',
        f'- 清单 {"已提供" if has_plan else "未提供，仅列出客观差异"}',
        f'- 结果 {summarize(findings, has_plan)}', '',
        '| 对象 | 检查项 | 结论 | 旧值 | 实际值 | 期望值 | 说明 |',
        '| --- | --- | --- | --- | --- | --- | --- |',
    ]
    for item in findings:
        kind, *identity = item.key
        values = ['.'.join(identity), labels[kind], item.status, item.old, item.actual, item.expected, item.reason]
        lines.append('| ' + ' | '.join(map(cell, values)) + ' |')
    return '\n'.join(lines) + '\n'


def write_report(path, content):
    temporary = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n', dir=path.parent,
                                prefix='.pcb-audit-', delete=False) as file:
            temporary = Path(file.name)
            file.write(content)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description='核对两份嘉立创 EDA 单页原理图工程或工程快照')
    parser.add_argument('base', type=Path, help='基准工程或 JSON 快照')
    parser.add_argument('target', type=Path, help='待核对工程或 JSON 快照')
    parser.add_argument('--plan', type=Path, help='计划清单 JSON')
    parser.add_argument('--report', type=Path, default=Path('audit-report.md'), help='报告路径')
    parser.add_argument('--eda', default='lceda-pro', help='嘉立创 EDA CLI 路径')
    options = parser.parse_args(argv)
    from easyeda import load_snapshot

    try:
        sources = (options.base, options.target, options.plan)
        output = options.report.resolve()
        if any(path and output == path.resolve() for path in sources):
            raise ValueError('报告路径与输入文件相同')
        if any(path.suffix.lower() == '.eprj3' and output.is_relative_to(path.resolve().parent)
               for path in (options.base, options.target)):
            raise ValueError('报告应保存到输入工程目录之外')
        plan = load_plan(options.plan)
        base = decode_snapshot(load_snapshot(options.base, options.eda), str(options.base))
        target = decode_snapshot(load_snapshot(options.target, options.eda), str(options.target))
        findings = audit(base, target, plan)
        write_report(output, report(base, target, findings, plan is not None))
    except (OSError, ValueError) as exc:
        print(f'错误：{exc}', file=sys.stderr)
        return 2
    print(summarize(findings, plan is not None))
    print(f'报告：{options.report}')
    if any(item.status == '未核对' for item in findings):
        return 2
    return int(any(item.status in ('计划内未完成', '计划外改动') for item in findings))


if __name__ == '__main__':
    sys.exit(main())
