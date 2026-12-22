"""用商品、标签和工单验证与业务无关的数组断言。"""
import unittest

from skillut.array_checks import check_arrays, json_equal


class ArrayChecks(unittest.TestCase):
    def assertResult(self, ok, output, rules, reference=None):
        checks = check_arrays(output, rules, reference)
        self.assertEqual(len(checks), 1, checks)
        check = checks[0]
        self.assertIs(check['ok'], ok, check)
        self.assertTrue(check['desc'])
        if not ok:
            self.assertTrue(check['note'])

    def test_opt_in_and_independent_paths(self):
        self.assertEqual(check_arrays({}, {'equals': {'id': 2}}, {'items': [2]}), [])
        checks = check_arrays({'cart': {'items': []}, 'tags': ['new']},
                              {'array_match': {'cart.items': [], 'missing': []},
                               'match_by': {'tags': 'name'}}, {'tags': ['new']})
        self.assertEqual([c['ok'] for c in checks], [True, False, False])

    def test_partial_patterns_use_the_same_row(self):
        rules = {'array_match': {'products': [
            {'seller.id': 10, 'in_stock': True},
            {'seller.id': {'one_of': [18, 19]}, 'in_stock': False},
        ]}}
        goods = [{'seller': {'id': 19}, 'in_stock': False, 'price': 4},
                 {'seller': {'id': 10}, 'in_stock': True}]
        self.assertResult(True, {'products': goods}, rules)
        goods[0]['in_stock'], goods[1]['in_stock'] = True, False
        self.assertResult(False, {'products': goods}, rules)

    def test_overlapping_candidates_must_be_reassigned(self):
        rules = {'array_match': {'tags': [{'one_of': ['a', 'b']},
                                          {'one_of': ['b', 'c']}, 'a']}}
        self.assertResult(True, {'tags': ['a', 'b', 'c']}, rules)
        for tags in (['a', 'x', 'c'], ['a', 'b'], ['a', 'b', 'c', 'd']):
            self.assertResult(False, {'tags': tags}, rules)

    def test_same_row_cannot_be_used_twice(self):
        rules = {'array_match': {'items': [{'name': 'abc'}, {'name': 'abc'}]}}
        self.assertResult(False, {'items': [{'name': 'abc'}, {'name': 'x'}]}, rules)
        self.assertResult(True, {'items': [{'name': 'abc'}, {'name': 'abc'}]}, rules)

    def test_literals_distinguish_types_and_missing_from_null(self):
        self.assertTrue(json_equal({'b': None, 'a': 2}, {'a': 2, 'b': None}))
        self.assertFalse(json_equal([{'active': True}], [{'active': 1}]))
        rules = {'array_match': {'items': [None, {'one_of': [0, '0']}, {'x': None}]}}
        self.assertResult(True, {'items': [{'x': None}, 0, None]}, rules)
        self.assertResult(False, {'items': [{'x': None}, False, None]}, rules)
        self.assertResult(False, {'items': [{}, 0, None]}, rules)

    def test_match_by_key_comparison_is_complete(self):
        reference = {'tickets': [{'id': 'T1', 'status': {'closed': False}, 'note': 'x'},
                                 {'id': 'T2', 'labels': ['A']}]}
        output = {'tickets': [{'id': 'T2', 'labels': ['A'], 'note': 'y'},
                              {'id': 'T1', 'status': {'closed': False}}]}
        rules = {'match_by': {'tickets': {'key': 'id', 'ignore': ['note']}}}
        self.assertResult(True, output, rules, reference)
        self.assertResult(False, output, {'match_by': {'tickets': 'id'}}, reference)
        for change in ({'extra': None}, {'status': {}}, {'status': {'closed': 0}},
                       {'status': {'closed': False, 'note': 'nested'}}):
            edited = [output['tickets'][0], {**output['tickets'][1], **change}]
            self.assertResult(False, {'tickets': edited}, rules, reference)
        self.assertResult(False, {'tickets': [output['tickets'][0], {'id': 'T1'}]},
                          rules, reference)

    def test_match_by_requires_unique_keys_on_both_sides(self):
        rules = {'match_by': {'rows': 'id'}}
        valid = {'rows': [{'id': 1}, {'id': '1'}]}
        self.assertResult(True, {'rows': list(reversed(valid['rows']))}, rules, valid)
        for bad in (None, {}, {'rows': {}}, {'rows': []},
                    *({'rows': [{'id': 1}, row]} for row in (
                        None, {}, {'id': 1}, {'id': True}, {'id': 2}, {'id': []}, {'id': None}))):
            self.assertResult(False, valid, rules, bad)
            self.assertResult(False, bad, rules, valid)

    def test_bad_rules_fail_without_raising(self):
        data = {'rows': [{'id': 'x'}]}
        for rule in (None, 'x', {}, {'': 'x'}, {'rows': 'x'},
                     {'rows': [{'one_of': 'x'}]}, {'rows': [{'id': {'one_of': []}}]}):
            with self.subTest(rule=rule):
                self.assertResult(False, data, {'array_match': rule}, data)
        for spec in (None, [], '', {}, {'key': 'id', 'ignore': 'x'},
                     {'key': 'id', 'ignore': [None]}, {'key': 'id', 'ignore': ['id']},
                     {'key': 'id', 'ignore': ['status.note']}, {'key': 'id', 'ignored': []}):
            with self.subTest(spec=spec):
                self.assertResult(False, data, {'match_by': {'rows': spec}}, data)
