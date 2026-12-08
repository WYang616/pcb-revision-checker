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
    unconnected: frozenset[Pin] = frozenset()
    schematic_refs: frozenset[str] | None = None


@dataclass(frozen=True)
class Finding:
    key: Key
    status: str
    old: str | None = None
    actual: str | None = None
    expected: str | None = None
    reason: str = ''


@dataclass(frozen=True)
class Review:
    title: str
    evidence: str
    action: str
    priority: bool = False


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def pin_key(value):
    if not isinstance(value, list) or len(value) != 2 or not all(map(nonempty, value)):
        raise ValueError('端点必须包含位号和引脚号')
    return tuple(value)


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
    unconnected = frozenset()
    rows = data.get('nets')
    open_pins = data.get('unconnected', [])
    if 'net' not in issues and isinstance(rows, list) and (rows or open_pins):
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
                    endpoint = pin_key(pin)
                    if endpoint in pins or endpoint in connections:
                        raise ValueError(f'端点重复（{".".join(endpoint)}）')
                    pins.add(endpoint)
                network = Network(row['name'], frozenset(pins))
                connections.update(dict.fromkeys(pins, network))
            if not isinstance(open_pins, list):
                raise ValueError('未分配网络的端点必须是列表')
            unconnected = frozenset(map(pin_key, open_pins))
            if len(unconnected) != len(open_pins) or unconnected.intersection(connections):
                raise ValueError('未分配网络的端点重复或同时出现在网络内')
        except (TypeError, AttributeError, KeyError, ValueError) as exc:
            connections = None
            unconnected = frozenset()
            issues['net'] = f'网表无法可靠读取（{exc}）'
    else:
        issues.setdefault('net', '网表为空或不可读取')
    refs = data.get('schematic_refs')
    schematic_refs = frozenset(refs) if isinstance(refs, list) and all(map(nonempty, refs)) else None
    return Snapshot(source, data.get('version') or '未提供', components, connections, issues, unconnected, schematic_refs)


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
    target_net_refs = {pin[0] for pin in target.connections or {}} | {pin[0] for pin in target.unconnected}
    if base.schematic_refs is not None and target.schematic_refs is not None:
        removed = base.schematic_refs - target.schematic_refs - target_net_refs - set(target.components or {})
        for ref in sorted(removed):
            key = ('value', ref)
            differences[key] = (appearance(base, key), None, '器件删除')
    if base.components is not None and target.components is not None:
        target_known = target_net_refs | (target.schematic_refs or frozenset())
        for ref in sorted(base.components.keys() | target.components.keys()):
            key = ('value', ref)
            if key in differences:
                continue
            old, new = appearance(base, key), appearance(target, key)
            if ref not in base.components or ref not in target.components:
                if ref not in base.components:
                    reason = '器件新增'
                elif ref in target_known:
                    reason = '移出 BOM（原理图或网表仍可见）'
                else:
                    reason = '疑似删除' if target.connections is not None else '位号从 BOM 消失'
                differences[key] = (old, new, reason)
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


def audit(base, target, plan, differences=None):
    if differences is None:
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
        elif field == 'net' and key[1:] in target.unconnected:
            status, reason = '计划内未完成', '新版网表确认该引脚未分配网络'
        elif old is None or new is None:
            status, reason = '未核对', '位号、引脚归属或参数无法确认'
            if field == 'value' and key in differences:
                change = differences[key][2]
                if change == '器件删除':
                    status, reason = '计划内未完成', '待核对版的器件已删除'
                elif change == '疑似删除':
                    status, reason = '计划内未完成', '新版 BOM 无该位号，原理图中是否删除待确认'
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


def pin_list(pins, limit=6):
    names = ['.'.join(pin) for pin in sorted(pins)]
    return '、'.join(names[:limit]) + (f'等 {len(names)} 个端点' if len(names) > limit else '')


def removal_review(base, target, ref, reason):
    if reason == '器件删除':
        title, description = f'{ref} 已删除', '新版原理图中未找到该位号'
    elif reason == '疑似删除':
        title, description = f'{ref} 疑似删除', '新版 BOM 和网表中均未见该位号'
    else:
        title, description = f'{ref} 从 BOM 消失', '新版 BOM 中未见该位号'
    if base.connections is None or target.connections is None:
        return Review(title, f'{description}。两版网表未能完整读取，原有连接影响待确认。',
                      f'先重新导出异常版本的网表，再围绕 {ref} 的原引脚核对替代器件和连接。', True)

    old_nets = {net for pin, net in base.connections.items() if pin[0] == ref}
    if not old_nets:
        return Review(title, f'{description}，基准网表中也没有该位号的网络成员记录。',
                      '回看基准原理图的器件位置，确认删除范围及其预留用途。')

    impact = []
    new_names = {net.name for net in target.connections.values()}
    for net in sorted(old_nets, key=lambda item: item.name):
        peers = {pin for pin in net.pins if pin[0] != ref}
        context = f'原 {net.name}'
        if peers:
            context += f' 同网 {pin_list(peers)}'
            open_pins = peers.intersection(target.unconnected)
            if open_pins:
                context += f'，新版未分配网络 {pin_list(open_pins)}'
            single_pins = {pin for pin in peers if pin in target.connections and len(target.connections[pin].pins) == 1}
            if single_pins:
                context += f'，新版中这些引脚没有其他同网器件端点（{pin_list(single_pins)}）'
        if net.name not in new_names:
            context += '，新版未见该网名'
        impact.append(context)
    action = f'逐个复核上述端点是否仍需要 {ref} 的原连接。'
    if len(old_nets) == 2 and re.fullmatch(r'R\d+', ref, re.IGNORECASE):
        first, second = sorted(net.name for net in old_nets)
        action = f'确认 {first} 与 {second} 之间的电阻通路是否仍需要。'
    action += '若由新器件接替，核对它的引脚映射和网络，再运行 ERC。'
    return Review(title, f'{description}。' + '。'.join(impact) + '。', action, True)


def connection_review(base, target, pin, old, new):
    name = '.'.join(pin)
    source = old or ('原网表未分配网络' if pin in base.unconnected else '原网表未见连接')
    destination = new or ('新版网表未分配网络' if pin in target.unconnected else '新版网表未见连接')
    original = base.connections.get(pin)
    current = target.connections.get(pin)
    old_peers = original.pins - {pin} if original else set()
    new_peers = current.pins - {pin} if current else set()
    details = [f'{source} → {destination}']
    if old_peers - new_peers:
        details.append(f'原同网端点 {pin_list(old_peers - new_peers)} 不再与其同网')
    if new_peers - old_peers:
        details.append(f'新同网端点 {pin_list(new_peers - old_peers)}')
    evidence = '。'.join(details) + '。'

    if new is None:
        return Review(f'{name} 原连接不再出现', evidence,
                      f'在新版原理图定位 {name}，确认是否有意设为不连接、换了引脚编号或遗漏了导线。', True)
    rail = r'(?:[ADP]?GND|VSS|VCC|VDD|[+-]?\d+(?:[Vv]\d+|[Vv]))'
    if any(re.fullmatch(rail, net, re.IGNORECASE) for net in (old, new) if net):
        return Review(f'{name} 涉及疑似电源或地网络', evidence,
                      f'按 {name} 的引脚定义核对电源方向、电压和地参考，确认旧网断开及新网连接符合设计意图。', True)
    return Review(f'{name} 连接变化', evidence,
                  '回到原理图检查端点列出的新旧同网关系，确认网标与导线没有漏改。')


def review_changes(base, target, differences):
    removed = {key[1]: reason for key, (_, _, reason) in differences.items()
               if key[0] == 'value' and reason in ('器件删除', '疑似删除', '位号从 BOM 消失')}
    reviews = [removal_review(base, target, ref, reason) for ref, reason in sorted(removed.items())]
    for key, (old, new, reason) in sorted(differences.items()):
        field, ref = key[:2]
        if field == 'net' and not (ref in removed and new is None):
            reviews.append(connection_review(base, target, key[1:], old, new))
        elif field == 'rename':
            members = target.connections[key[1:]].pins
            reviews.append(Review(f'网络 {old} 改名为 {new}', f'两版端点一致，涉及 {pin_list(members)}。',
                                  '确认相关网标和接口文档已同步。有 PCB 时，检查原理图更新到 PCB 后的网络名称。'))
        elif reason == '移出 BOM（原理图或网表仍可见）':
            reviews.append(Review(f'{ref} 从 BOM 消失', '新版原理图或网表仍包含该位号。',
                                  '检查 BOM 纳入设置和导出配置，确认是有意排除还是物料清单遗漏。', True))
        elif reason == '参数变化':
            peers = {pin for own, net in (target.connections or {}).items() if own[0] == ref
                     for pin in net.pins if pin[0] != ref}
            evidence = f'参数 {old} → {new}' + (f'，新版同网端点有 {pin_list(peers)}。' if peers else '。')
            reviews.append(Review(f'{ref} 参数变化', evidence,
                                  '在原理图确认它所在的电路，再按实际用途复核目标参数和受影响端点。'))
    return sorted(reviews, key=lambda item: not item.priority)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def cell(value):
    return str(value if value is not None else '—').replace('\\', '\\\\').replace('|', '\\|').replace('\r', ' ').replace('\n', ' ')


def summarize(findings, has_plan):
    counts = Counter(item.status for item in findings)
    statuses = STATUSES[:4] if has_plan else STATUSES[3:]
    summary = '，'.join(f'{status} {counts[status]}' for status in statuses)
    return summary + '（计数仅涵盖已判定项；另有检查未完成）' if counts['未核对'] else summary


def report(base, target, findings, has_plan, reviews=()):
    labels = {'value': '器件参数', 'net': '引脚连接', 'rename': '网络改名', 'scope': '检查范围'}
    lines = [
        '# PCB 改版核对报告', '',
        f'- 基准版 {cell(base.source)}（{cell(base.version)}）',
        f'- 待核对版 {cell(target.source)}（{cell(target.version)}）',
        '- 核对范围 单页原理图的器件位号、参数及引脚连接',
        f'- 清单 {"已提供" if has_plan else "未提供，按实际改动提示"}',
        f'- 结果 {summarize(findings, has_plan)}', '',
    ]
    if reviews:
        lines.extend(['## 影响提醒与复核建议', ''])
        for review in reviews:
            priority = '优先复核 · ' if review.priority else ''
            lines.append(f'- **{priority}{cell(review.title)}**　{cell(review.evidence)} '
                         f'建议{cell(review.action)}')
        lines.append('')
    lines.extend([
        '## 差异明细', '',
        '| 对象 | 检查项 | 结论 | 旧值 | 实际值 | 期望值 | 说明 |',
        '| --- | --- | --- | --- | --- | --- | --- |',
    ])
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
        differences = diff(base, target)
        findings = audit(base, target, plan, differences)
        reviews = review_changes(base, target, differences)
        write_report(output, report(base, target, findings, plan is not None, reviews))
    except (OSError, ValueError) as exc:
        print(f'错误：{exc}', file=sys.stderr)
        return 2
    print(summarize(findings, plan is not None))
    if reviews:
        titles = '、'.join(review.title for review in reviews[:3])
        print(f'复核提醒 {len(reviews)} 项 · {titles}' + (' 等' if len(reviews) > 3 else ''))
    print(f'报告：{options.report}')
    if any(item.status == '未核对' for item in findings):
        return 2
    return int(any(item.status in ('计划内未完成', '计划外改动') for item in findings))


if __name__ == '__main__':
    sys.exit(main())
