import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from easyeda import make_snapshot, parse_bom, parse_netlist
from pcb_audit import audit, decode_snapshot, diff, review_changes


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
        self.assertEqual(parse_netlist(json.dumps(net)), {'nets': [{'name': 'GND', 'pins': [['J2', '3']]}]})
        result = make_snapshot({'version': '4.1.126', 'bom': {'text': bom}, 'net': {'text': ''}})
        self.assertEqual(len(result['components']), 2)
        self.assertIn('网表为空', result['issues']['net'])

    def test_netlist_with_explicit_unassigned_pins_is_readable(self):
        net = {'version': '2.0.0', 'components': {'id': {'props': {'Designator': 'J2'},
               'pinInfoMap': {'3': {'number': '3', 'net': ''}}}}}
        parsed = parse_netlist(json.dumps(net))
        snapshot = decode_snapshot({'schema': 1, 'components': [{'ref': 'J2'}], **parsed}, 'target')
        self.assertEqual(snapshot.connections, {})
        self.assertEqual(snapshot.unconnected, {('J2', '3')})
        self.assertNotIn('net', snapshot.issues)

    def test_unverified_client_version(self):
        result = make_snapshot({'version': '0.0.0'})
        self.assertEqual(set(result['issues']), {'net', 'value'})

    def test_captured_fixture_exports_match_their_snapshots(self):
        exports = Path(__file__).parent / 'examples' / 'exports'
        for label in ('base', 'normal', 'rewire', 'rename', 'remove'):
            with self.subTest(label=label):
                bom = (exports / f'{label}.tsv').read_text(encoding='utf-8')
                nets = (exports / f'{label}.enet').read_text(encoding='utf-8')
                snapshot = make_snapshot({'version': '4.1.126', 'bom': {'text': bom}, 'net': {'text': nets}})
                expected = json.loads((exports / f'{label}.snapshot.json').read_text(encoding='utf-8'))
                self.assertEqual(snapshot, expected)


class ReviewTests(unittest.TestCase):
    @staticmethod
    def reviews(base, target):
        return review_changes(base, target, diff(base, target))

    def test_removed_component_lists_surviving_pins_and_old_networks(self):
        target = decode_snapshot({'schema': 1, 'components': [{'ref': 'J2'}],
                                  'nets': [{'name': 'GND', 'pins': [['J2', '3']]}],
                                  'unconnected': [['J2', '1']]}, 'target')
        reviews = self.reviews(board(), target)
        removal = next(row for row in reviews if row.title == 'R12 疑似删除')
        self.assertTrue(removal.priority)
        self.assertIn('GND 同网 J2.3', removal.evidence)
        self.assertIn('3V3 同网 J2.1', removal.evidence)
        self.assertIn('新版未分配网络 J2.1', removal.evidence)
        self.assertIn('新版未见该网名', removal.evidence)
        self.assertIn('3V3 与 GND 之间的电阻通路', removal.action)
        self.assertFalse(any(row.title.startswith('R12.') for row in reviews))

    def test_authoritative_schematic_can_confirm_deletion_with_two_missing_exports(self):
        base = decode_snapshot({'schema': 1, 'schematic_refs': ['R12']}, 'base')
        target = decode_snapshot({'schema': 1, 'schematic_refs': []}, 'target')
        row, = self.reviews(base, target)
        self.assertEqual(row.title, 'R12 已删除')
        self.assertIn('原有连接影响待确认', row.evidence)

    def test_bom_removal_is_not_schematic_deletion_when_netlist_has_part(self):
        target = decode_snapshot({'schema': 1, 'components': [{'ref': 'J2'}],
                                  'nets': [{'name': 'GND', 'pins': GROUND},
                                           {'name': '3V3', 'pins': SUPPLY}]}, 'target')
        row, = self.reviews(board(), target)
        self.assertIn('仍包含', row.evidence)
        self.assertIn('BOM', row.action)

    def test_missing_netlist_advice_does_not_claim_pin_damage(self):
        target = decode_snapshot({'schema': 1, 'components': [{'ref': 'J2'}],
                                  'issues': {'net': '网表为空'}}, 'target')
        row, = self.reviews(board(), target)
        self.assertEqual(row.title, 'R12 从 BOM 消失')
        self.assertIn('重新导出', row.action)

    def test_pure_rename_gets_label_advice_only(self):
        renamed = board(nets=[{'name': 'GND_ALT', 'pins': GROUND}, {'name': '3V3', 'pins': SUPPLY}])
        row, = self.reviews(board(), renamed)
        self.assertIn('改名', row.title)
        self.assertIn('端点一致', row.evidence)
        self.assertIn('网标', row.action)
        self.assertFalse(row.priority)

    def test_moved_power_pin_is_priority_and_includes_peer_changes(self):
        revised = board(nets=[{'name': 'GND', 'pins': [GROUND[1]]},
                              {'name': '3V3', 'pins': SUPPLY + [GROUND[0]]}])
        row, = self.reviews(board(), revised)
        self.assertTrue(row.priority)
        self.assertIn('J2.3', row.title)
        self.assertIn('GND → 3V3', row.evidence)
        self.assertIn('R12.2 不再与其同网', row.evidence)
        self.assertIn('引脚定义', row.action)

    def test_known_no_net_fails_connection_plan(self):
        target = decode_snapshot({'schema': 1, 'components': [{'ref': 'R12', 'value': '10kΩ'}],
                                  'nets': [{'name': '3V3', 'pins': SUPPLY}],
                                  'unconnected': [['J2', '3'], ['R12', '2']]}, 'target')
        plan = {('net', 'J2', '3'): ('GND', '3V3')}
        self.assertEqual(audit(board(), target, plan)[0].status, '计划内未完成')
        self.assertTrue(any('新版网表未分配网络' in row.evidence for row in self.reviews(board(), target)))


if __name__ == '__main__':
    unittest.main()
