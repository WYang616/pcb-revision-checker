import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from easyeda import make_snapshot, parse_bom, parse_netlist
from pcb_audit import audit, decode_snapshot


GROUND = [['J2', '3'], ['R12', '2']]
SUPPLY = [['J2', '1'], ['R12', '1']]
PLAN = {('value', 'R12'): ('10 kΩ', '4.7 kΩ')}


def board(value='10kΩ', nets=None, issues=None):
    normal = [{'name': 'GND', 'pins': GROUND}, {'name': '3V3', 'pins': SUPPLY}]
    return decode_snapshot({'schema': 1, 'components': [{'ref': 'R12', 'value': value}],
                            'nets': normal if nets is None else nets, 'issues': issues or {}}, 'sample')


class AuditTests(unittest.TestCase):
    def test_target_equivalent_units(self):
        result = audit(board(), board('4700Ω'), PLAN)
        self.assertEqual([(row.key, row.status) for row in result], [(('value', 'R12'), '按计划完成')])

    def test_unexpected_pin_on_planned_component_is_not_suppressed(self):
        revised = [{'name': 'GND', 'pins': [['J2', '3']]},
                   {'name': '3V3', 'pins': SUPPLY + [['R12', '2']]}]
        result = {row.key: row for row in audit(board(), board('4K7', revised), PLAN)}
        self.assertEqual(result[('value', 'R12')].status, '按计划完成')
        self.assertEqual(result[('net', 'R12', '2')].status, '计划外改动')
        self.assertEqual(set(result), {('value', 'R12'), ('net', 'R12', '2')})
        self.assertIn('J2.3', result[('net', 'R12', '2')].reason)

    def test_identical_and_wrong_target(self):
        for value in ('10kΩ', '47kΩ', '4.7Ω'):
            with self.subTest(value=value):
                result = audit(board(), board(value), PLAN)
                self.assertEqual([(row.status, row.actual) for row in result], [('计划内未完成', value)])

    def test_baseline_precondition(self):
        row, = audit(board('12k'), board('4.7k'), PLAN)
        self.assertEqual(row.status, '计划内未完成')
        self.assertIn('基准值', row.reason)

    def test_partial_result_when_either_netlist_is_empty(self):
        for old, new in ((board(nets=[]), board('4.7k')), (board(), board('4.7k', []))):
            rows = audit(old, new, PLAN)
            statuses = {row.key[0]: row.status for row in rows}
            self.assertEqual(statuses, {'value': '按计划完成', 'scope': '未核对'})
            scope = next(row for row in rows if row.key[0] == 'scope')
            self.assertEqual(scope.key[-1], '引脚连接')
            self.assertIn('J2.3', scope.reason)

    def test_pure_rename_and_same_name_split(self):
        renamed = [{'name': 'GND_D', 'pins': GROUND}, {'name': '3V3', 'pins': SUPPLY}]
        rows = audit(board(), board(nets=renamed), None)
        self.assertEqual([(r.key[0], r.old, r.actual) for r in rows], [('rename', 'GND', 'GND_D')])
        split = [{'name': 'GND_D', 'pins': [GROUND[0]]}, {'name': 'GND', 'pins': [GROUND[1]]},
                 {'name': '3V3', 'pins': SUPPLY}]
        row, = audit(board(), board(nets=split), None)
        self.assertEqual(row.key, ('net', 'J2', '3'))
        self.assertIn('断开 R12.2', row.reason)

    def test_named_plan_does_not_hide_changed_peers(self):
        split = [{'name': 'GND', 'pins': [GROUND[0]]}, {'name': 'GND_D', 'pins': [GROUND[1]]},
                 {'name': '3V3', 'pins': SUPPLY}]
        plan = {('net', 'J2', '3'): ('GND', 'GND')}
        rows = audit(board(), board(nets=split), plan)
        self.assertEqual(rows[0].status, '计划内未完成')
        self.assertIn('端点发生变化', rows[0].reason)

    def test_planned_rename_is_not_reported_twice(self):
        renamed = [{'name': 'GND_D', 'pins': GROUND}, {'name': '3V3', 'pins': SUPPLY}]
        plan = {('net', 'R12', '2'): ('GND', 'GND_D')}
        row, = audit(board(), board(nets=renamed), plan)
        self.assertEqual(row.status, '按计划完成')
        self.assertIn('网络改名', row.reason)

    def test_reported_error_overrides_present_data(self):
        rows = audit(board(), board('4.7k', issues={'value': 'BOM 不完整'}), PLAN)
        self.assertEqual({r.status for r in rows}, {'未核对'})

    def test_duplicate_pin_is_not_arbitrarily_matched(self):
        rows = audit(board(), board(nets=[{'name': 'GND', 'pins': GROUND},
                                         {'name': '3V3', 'pins': GROUND}]), None)
        self.assertEqual({r.status for r in rows}, {'未核对'})

    def test_cli_report_for_unreadable_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / 'out.md'
            command = [sys.executable, str(Path(__file__).with_name('pcb_audit.py')),
                       str(root / 'base' / 'Board.eprj3'), str(root / 'target' / 'Board.eprj3'),
                       '--report', str(output)]
            process = subprocess.run(command, capture_output=True)
            self.assertEqual(process.returncode, 2)
            self.assertIn('工程读取失败', output.read_text(encoding='utf-8'))


class AdapterTests(unittest.TestCase):
    def test_grouped_bom_and_netlist(self):
        bom = 'Quantity\tDesignator\tValue\n2\tR12,R13\t10kΩ\n'
        self.assertEqual([row['ref'] for row in parse_bom(bom)], ['R12', 'R13'])
        net = {'version': '2.0.0', 'components': {'id': {'props': {'Designator': 'J2'},
               'pinInfoMap': {'3': {'number': '3', 'net': 'GND'}}}}}
        self.assertEqual(parse_netlist(json.dumps(net)), [{'name': 'GND', 'pins': [['J2', '3']]}])
        result = make_snapshot({'version': '4.1.126', 'bom': {'text': bom}, 'net': {'text': ''}})
        self.assertEqual(len(result['components']), 2)
        self.assertIn('网表为空', result['issues']['net'])

    def test_unverified_client_version(self):
        result = make_snapshot({'version': '0.0.0'})
        self.assertEqual(set(result['issues']), {'net', 'value'})

    def test_captured_fixture_exports_match_their_snapshots(self):
        exports = Path(__file__).parent / 'examples' / 'exports'
        for label in ('base', 'normal', 'rewire', 'rename'):
            with self.subTest(label=label):
                bom = (exports / f'{label}.tsv').read_text(encoding='utf-8')
                nets = (exports / f'{label}.enet').read_text(encoding='utf-8')
                snapshot = make_snapshot({'version': '4.1.126', 'bom': {'text': bom}, 'net': {'text': nets}})
                expected = json.loads((exports / f'{label}.snapshot.json').read_text(encoding='utf-8'))
                self.assertEqual(snapshot, expected)


if __name__ == '__main__':
    unittest.main()
