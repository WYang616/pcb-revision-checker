"""Read EasyEDA 4.1.126 exports from a temporary project copy."""

import csv
import io
import json
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory


TESTED_VERSION = '4.1.126'


def call(eda, *args):
    try:
        process = subprocess.run([eda, *args], capture_output=True, encoding='utf-8', timeout=75)
    except subprocess.TimeoutExpired as exc:
        raise ValueError('嘉立创 EDA 命令超时') from exc
    try:
        result = json.loads(process.stdout)
    except ValueError as exc:
        raise ValueError('嘉立创 EDA 未返回 JSON，请确认桌面客户端已启动') from exc
    if process.returncode or not result.get('ok'):
        message = result.get('error', {}).get('message') or '未知错误'
        raise ValueError(message)
    return result.get('value')


def wait_for_project(eda, session):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        ready = call(eda, 'invoke', '--session', session, '--code',
                     'return await eda.dmt_Project.waitForReady();')
        if ready is True:
            return
        time.sleep(0.3)
    raise ValueError('嘉立创 EDA 工程树未就绪')


def export_project(project, eda):
    if not project.is_file():
        raise ValueError(f'工程文件不存在（{project}）')
    with TemporaryDirectory(prefix='pcb-audit-') as temp:
        copy = Path(temp) / 'project'
        shutil.copytree(project.parent, copy)
        opened = call(eda, 'open', '--headless', 'true', '--path', str(copy / project.name))
        session = opened['sessionId']
        try:
            wait_for_project(eda, session)
            script = str(Path(__file__).with_name('export_schematic.js').resolve())
            command = ('invoke', '--session', session, '--code-file', script, '--timeout', '15000')
            raw = call(eda, *command, '--args', '{"operation":"open"}')
            if raw['version'] != TESTED_VERSION:
                return raw
            for operation in ('bom', 'net', 'refs'):
                try:
                    raw[operation] = call(eda, *command, '--args', json.dumps({'operation': operation}))
                except (OSError, ValueError) as exc:
                    raw[operation] = {'error': str(exc)}
            return raw
        finally:
            call(eda, 'session', 'close', '--session', session, '--destroy', 'true')


def parse_bom(text):
    if not text or not text.strip():
        raise ValueError('BOM 为空')
    rows = csv.DictReader(io.StringIO(text.lstrip('\ufeff')), dialect='excel-tab')
    fields = set(rows.fieldnames or ())
    if not {'Designator', 'Value', 'Quantity'} <= fields:
        raise ValueError('BOM 缺少 Designator、Value 或 Quantity 列')
    result = []
    for row in rows:
        if not row.get('Designator') or row.get('Value') is None or None in row:
            raise ValueError('BOM 行缺少位号或列不完整')
        refs = [ref.strip() for ref in row['Designator'].split(',')]
        if row.get('Quantity') != str(len(refs)) or not all(refs):
            raise ValueError(f'BOM 数量与位号不一致（{row["Designator"]}）')
        result.extend({'ref': ref, 'value': row['Value'].strip() or None} for ref in refs)
    if not result:
        raise ValueError('BOM 无器件条目')
    return result


def parse_netlist(text):
    if not text or not text.strip():
        raise ValueError('网表为空')
    data = json.loads(text)
    if data['version'] != '2.0.0':
        raise ValueError('未知网表版本')
    nets = {}
    unconnected = []
    refs = set()
    for component in data['components'].values():
        ref = component['props']['Designator']
        if not isinstance(ref, str) or not ref.strip() or '?' in ref or ref in refs:
            raise ValueError(f'位号缺失或重复（{ref!r}）')
        refs.add(ref)
        pins = component['pinInfoMap']
        if not pins:
            raise ValueError(f'{ref} 的引脚表为空')
        for pin, info in pins.items():
            if not pin.strip() or info['number'] != pin or not isinstance(info['net'], str):
                raise ValueError(f'{ref}.{pin} 的引脚号或网名无法确认')
            if info['net']:
                nets.setdefault(info['net'], []).append([ref, pin])
            else:
                unconnected.append([ref, pin])
    if not nets and not unconnected:
        raise ValueError('网表无器件引脚记录')
    result = {'nets': [{'name': name, 'pins': sorted(pins)} for name, pins in sorted(nets.items())]}
    if unconnected:
        result['unconnected'] = sorted(unconnected)
    return result


def make_snapshot(raw):
    snapshot = {'schema': 1, 'version': raw['version'], 'issues': {}}
    if raw['version'] != TESTED_VERSION:
        snapshot['issues'] = dict.fromkeys(('value', 'net'), f'客户端版本超出实测范围（{raw["version"]}）')
        return snapshot
    refs = (raw.get('refs') or {}).get('items')
    if isinstance(refs, list):
        snapshot['schematic_refs'] = sorted(set(refs))
    for field, key in (('value', 'bom'), ('net', 'net')):
        try:
            data = raw[key]
            if data.get('error'):
                raise ValueError(data['error'])
            if field == 'value':
                snapshot['components'] = parse_bom(data.get('text'))
            else:
                snapshot.update(parse_netlist(data.get('text')))
        except (AttributeError, TypeError, KeyError, ValueError, csv.Error) as exc:
            snapshot['issues'][field] = str(exc)
    return snapshot


def load_snapshot(path, eda):
    if path.suffix.lower() == '.json':
        return json.loads(path.read_text(encoding='utf-8-sig'))
    if path.suffix.lower() != '.eprj3':
        raise ValueError(f'输入必须是 .eprj3 或 JSON 快照（{path}）')
    try:
        return make_snapshot(export_project(path.resolve(), eda))
    except (OSError, KeyError, TypeError, ValueError) as exc:
        reason = f'工程读取失败（{exc}）'
        return {'schema': 1, 'issues': dict.fromkeys(('value', 'net'), reason)}
