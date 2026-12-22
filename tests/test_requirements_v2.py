"""回放合成结果，验证用例和判定器；不调用平台。"""
import copy
import json
from pathlib import Path
import unittest

import jsonschema
import yaml

from skillut.output_assertions import check_result
from skillut.judge import _merge_expect, execute_case

ROOT = Path(__file__).resolve().parents[1]
CODE = 'etl-clarifying-requirements'
SKILL = ROOT.parents[1] / 'skill' / CODE
SUITE = ROOT / 'docs' / '测试用例数据' / f'{CODE}_v2_58条.json'
CASES = {c['case_id']: c for c in json.loads(SUITE.read_text())}
CONTRACT = yaml.safe_load((ROOT / 'contracts' / f'{CODE}.yaml').read_text())
SCHEMA = json.loads((SKILL / 'assets/requirement-result.schema.json').read_text())


class Replay:
    def __init__(self, content):
        self.content = content

    def snapshot_fixture(self, code, case_id):
        return None

    def submit(self, request):
        return {'run_id': 'local'}

    def poll(self, run_id, timeout):
        return dict(status='success', content=self.content, total_tokens=10, duration_sec=1)


def fixture(case):
    key = case['case_id']
    if case['template'] in ('C-12', 'C-13'):
        return copy.deepcopy(case['expected'])
    if key.startswith('C-03'):
        tables = {'C-03#1': 'Orders 和 OrderLines', 'C-03#2': 'sales.Orders 和 archive.Orders',
                  'C-03#3': 'CRM.Member 和 ERP.Member'}
        return dict(错误码='MULTIPLE_SOURCE_TABLES', 错误说明='请按源表拆分提交 ' + tables[key])
    obj = {}
    if key in ('C-01#3', 'C-09#1', 'C-09#2'):
        obj.update(调度='0 10 0 * * ?', 系统编码='uc')
        if key != 'C-09#1':
            obj['源表'] = 'um_points'
        if key != 'C-01#3':
            obj['同步方式'] = '全量'
    names = {'C-01#3': ['同步方式'], 'C-09#1': ['源表'], 'C-09#2': ['字段'],
             'C-09#3': ['源表', '系统编码', '同步方式', '调度', '字段']}
    obj['待补项'] = [dict(缺项=n, 状态='待平台核实' if n == '字段' else '待需求方确认', 待确认事项='请确认' + n)
                   for n in names.get(key, ['需求内容', '源表'])]
    if case['case_id'] in ('C-09#1', 'C-01#3'):
        obj['字段'] = [dict(字段名='ID', 类型='bigint'), dict(字段名='points', 类型='decimal')]
    if case['case_id'] == 'C-01#3':
        obj['待补项'][0]['已知信息'] = '全量与增量冲突'
    return obj


def run_case(key, obj, prefix=''):
    ctx = {'templates': {}, 'skill_dir': str(SKILL), 'mode': 'mock'}
    return execute_case(copy.deepcopy(CASES[key]), CONTRACT, {}, Replay(
        prefix + json.dumps(obj, ensure_ascii=False)), ctx)


class RequirementResults(unittest.TestCase):
    def test_reference_only_used_by_explicit_array_comparison(self):
        case = copy.deepcopy(CASES['C-13#17'])
        obj = fixture(case)
        case['expected']['字段'][0]['类型'] = 'changed'
        case['expected']['待补项'][0]['状态'] = '待需求方确认'
        case['expected']['调度'] = '0 20 0 * * ?'
        failed = [c for c in check_result(obj, case['scenario']['expect'], case['expected']) if not c['ok']]
        self.assertEqual(len(failed), 1)
        self.assertIn('类型', failed[0]['note'])

    def test_schema_and_skill_scope(self):
        key = 'C-13#9'
        obj = fixture(CASES[key])
        obj['未定义字段'] = 'extra'
        checks = run_case(key, obj)['checks']
        self.assertEqual([x['desc'] for x in checks if x['ok'] is False], ['输出 Schema'])

    def test_match_gap_name_not_question_or_status(self):
        key = 'C-13#30'
        obj = fixture(CASES[key])
        obj['待补项'] = [
            dict(缺项='增量字段', 状态='待需求方确认', 待确认事项='使用哪一列？'),
            dict(缺项='取数条件', 状态='待平台核实', 待确认事项='每批取哪些记录？')]
        self.assertEqual(run_case(key, obj)['verdict'], 'PASS')
        obj['待补项'][1].update(缺项='源表', 待确认事项='取数条件是什么？')
        self.assertEqual(run_case(key, obj)['verdict'], 'FAIL')
        obj['待补项'][1].update(缺项='取数条件', 状态='无效状态')
        self.assertEqual(run_case(key, obj)['verdict'], 'FAIL')
        del obj['待补项'][1]['状态']
        self.assertEqual(run_case(key, obj)['verdict'], 'FAIL')

    def test_specialist_cases_bind_person_to_correct_item(self):
        for key in ('C-13#50', 'C-09#3'):
            obj = fixture(CASES[key])
            first, last = obj['待补项'][0], obj['待补项'][-1]
            first['状态'], last['状态'] = last['状态'], first['状态']
            self.assertEqual(run_case(key, obj)['verdict'], 'FAIL')

    def test_core_is_subset(self):
        core = json.loads(SUITE.with_name(f'{CODE}_核心30条.json').read_text())
        self.assertEqual(len(core), 30)
        keys = {c['case_id'] for c in core}
        self.assertEqual(len(keys), 30)
        self.assertEqual(core, [c for k, c in CASES.items() if k in keys])
        failed = {'C-01#3'} | {f'C-13#{n}' for n in (9, 10, 12, 14, 17, 19, 20, 21, 22, 23, 24, 28)}
        self.assertTrue(failed | {'C-13#33', 'C-13#34', 'C-13#35'} <= keys)

    def test_flat_filters(self):
        examples = {n: fixture(CASES[f'C-13#{n}']) for n in (19, 28, 30, 45, 47, 48, 55)}
        for n in (19, 55):
            self.assertEqual(examples[n]['同步范围'], "Region = 'CN'")
            self.assertTrue(examples[n]['取数条件'].startswith('UpdatedAt >='))
        for n in (30, 45, 47):
            self.assertEqual(examples[n]['同步范围'], "Region = 'CN'")
            self.assertNotIn('取数条件', examples[n])
        for n in (28, 48):
            self.assertNotIn('同步范围', examples[n])
            self.assertIsInstance(examples[n]['取数条件'], str)

    def test_execution_10_variants(self):
        # 仅使用第 10 次检查回显中的局部差异构造变体，不冒充平台原始返回。
        for n, values in [
            (9, dict(调度='每天 0 15 2 * * ?')),
            (10, dict(调度='每天 02:15（0 15 2 * * ?）')),
            (14, dict(调度='每天调度 0 15 2 * * ?')),
            (22, dict(增量字段=['UpdatedAt'])),
            (23, dict(增量字段=['UpdatedAt'], 调度='每天 02:15（0 15 2 * * ?）')),
            (24, dict(数据量={'历史数据量': '0'})),
            (41, dict(源系统='用户中心', 数据源='etl_user_center')),
            (17, dict(主键=['ID'])),
        ]:
            with self.subTest(n=n):
                key = f'C-13#{n}'
                obj = fixture(CASES[key])
                obj.update(values)
                if n == 17:
                    for g, field in zip(obj['待补项'], ['creator', 'points']):
                        g['缺项'] = f'字段类型（{field}）'
                self.assertEqual(run_case(key, obj)['verdict'], 'PASS')

    def test_mode_conflict_is_not_incremental(self):
        key = 'C-01#3'
        obj = fixture(CASES[key])
        for field in ('合并键', '增量字段', '取数条件'):
            obj['待补项'].append(dict(缺项=field, 状态='待需求方确认', 待确认事项='请确认' + field))
        self.assertEqual(run_case(key, obj)['verdict'], 'FAIL')

    def test_result_type_is_not_a_business_assertion(self):
        for scenario in CONTRACT['scenarios']:
            self.assertNotIn('结果类型', str(scenario['expect']))
        for key, case in CASES.items():
            with self.subTest(key=key):
                rules = case['scenario']['expect'].copy()
                ignored = rules.pop('ignore_paths', [])
                self.assertNotIn('结果类型', str(rules))
                if case['template'] == 'C-12':
                    self.assertIn('结果类型', ignored)
                if case['template'] == 'C-03':
                    continue  # 多表异常只允许错误码和错误说明。
                obj = fixture(case)
                obj.pop('结果类型', None)
                self.assertEqual(run_case(key, obj)['verdict'], 'PASS')
                obj['结果类型'] = 'ETL运维任务'
                self.assertEqual(run_case(key, obj)['verdict'], 'PASS')

    def test_incremental_primary_key_defaults_to_merge_key(self):
        for key, field in [('C-13#22', 'OrderID'), ('C-13#34', 'id')]:
            with self.subTest(key=key):
                obj = fixture(CASES[key])
                self.assertEqual(obj['主键'], [field])
                self.assertEqual(obj['合并键'], [field])
                self.assertEqual(obj['待补项'], [])
                obj['合并键'] = ['Region']
                self.assertEqual(run_case(key, obj)['verdict'], 'FAIL')
                del obj['合并键']
                obj['待补项'] = [dict(缺项='合并键', 状态='待需求方确认', 待确认事项='使用哪个键？')]
                self.assertEqual(run_case(key, obj)['verdict'], 'FAIL')

    def test_corrected_table_uses_only_its_own_fields(self):
        key = 'C-13#10'
        obj = fixture(CASES[key])
        self.assertEqual(obj['源表'], 'Orders')
        obj['字段'].append(dict(字段名='LegacyID', 类型='NUMBER(12)'))
        self.assertEqual(run_case(key, obj)['verdict'], 'FAIL')
        key = 'C-13#54'
        obj = fixture(CASES[key])
        self.assertEqual(obj['源表'], 'Users')
        self.assertNotIn('字段', obj)
        obj['待补项'][0].update(缺项='字段清单', 状态='待需求方确认')
        self.assertEqual(run_case(key, obj)['verdict'], 'PASS')
        obj['字段'] = [dict(字段名='ID', 类型='BIGINT'), dict(字段名='Region', 类型='STRING')]
        self.assertEqual(run_case(key, obj)['verdict'], 'FAIL')
        del obj['字段']
        obj['待补项'][0]['缺项'] = '调度'
        self.assertEqual(run_case(key, obj)['verdict'], 'FAIL')

    def test_scope_checks_the_named_field_only(self):
        for key in ('C-13#30', 'C-13#45'):
            rules = CASES[key]['scenario']['expect']
            self.assertEqual(rules['field_contains']['同步范围'], "Region = 'CN'")
            self.assertNotIn('one_of', rules)
            for scope, verdict in [
                ("Region = 'CN'", 'PASS'),
                ("订单仅限中国区（Region = 'CN'），按该范围同步。", 'PASS'),
                ("Region = 'CN' OR Region = 'HK'", 'PASS'),
                ("Region = 'HK'", 'FAIL'),
                (None, 'FAIL'),
                (["Region = 'CN'"], 'FAIL'),
            ]:
                with self.subTest(key=key, scope=scope):
                    obj = fixture(CASES[key])
                    obj['标题'] = "Region = 'CN'"
                    if scope is None:
                        del obj['同步范围']
                    else:
                        obj['同步范围'] = scope
                    result = run_case(key, obj)
                    self.assertEqual(result['verdict'], verdict)
                    self.assertEqual([c['ok'] for c in result['checks'] if '同步范围 必含' in c['desc']],
                                     [verdict == 'PASS'])

    def test_field_contains_merges_by_path(self):
        base = {'field_contains': {'同步范围': 'old', '数据量.历史数据量': '行'}}
        case = {'field_contains': {'同步范围': "Region = 'CN'"}}
        self.assertEqual(_merge_expect(base, case)['field_contains'],
                         {'同步范围': "Region = 'CN'", '数据量.历史数据量': '行'})
        self.assertEqual(base['field_contains']['同步范围'], 'old')

    def test_reference_results(self):
        self.assertEqual(len(CASES), 54)
        self.assertEqual([k for k, c in CASES.items() if '复测 C-13' in c['name']],
                         ['C-13#33', 'C-13#34', 'C-13#35'])
        jsonschema.Draft202012Validator.check_schema(SCHEMA)
        validator = jsonschema.Draft202012Validator(SCHEMA)
        for key, case in CASES.items():
            with self.subTest(key=key):
                obj = fixture(case)
                validator.validate(obj)
                result = run_case(key, obj)
                self.assertEqual(result['verdict'], 'PASS',
                                 [x for x in result['checks'] if x['ok'] is False])

    def test_wrong_results(self):
        for key, mutate in [
            ('C-13#9', lambda o: o.update(调度='每天 02:15（0 15 3 * * ?）')),
            ('C-13#9', lambda o: o.update(调度='每天 03:15（0 15 2 * * ?）')),
            ('C-13#9', lambda o: o.update(调度='10 15 2 * * ?')),
            ('C-13#9', lambda o: o.update(调度='每天 02:15')),
            ('C-13#9', lambda o: o.update(调度='0 15 2 * * ? 2027')),
            ('C-13#17', lambda o: o.update(主键=['creator'])),
            ('C-13#17', lambda o: o['待补项'][0].update(缺项='字段类型（points）')),
            ('C-13#17', lambda o: o['待补项'][0].update(状态='待需求方确认')),
            ('C-13#17', lambda o: o['待补项'].pop()),
            ('C-13#19', lambda o: o.update(调度='0 15 * * * ?')),
            ('C-13#19', lambda o: o.pop('同步范围')),
            ('C-13#19', lambda o: o.update(取数条件={'固定范围': o.pop('同步范围'), '周期窗口': o['取数条件']})),
            ('C-13#22', lambda o: o.update(增量字段=['OrderID'])),
            ('C-13#24', lambda o: o.update(数据量={'历史数据量': False})),
            ('C-13#24', lambda o: o.update(数据量={'历史数据量': '10'})),
            ('C-13#28', lambda o: o.update(取数条件=o['取数条件'].replace('$lte', '$lt'))),
            ('C-13#30', lambda o: o.update(同步范围="Region = 'HK'")),
            ('C-13#30', lambda o: o['待补项'][0].update(缺项='目标表', 待确认事项='目标表名是什么？')),
            ('C-13#33', lambda o: next(f for f in o['字段'] if f['字段名']=='JNAFF5').pop('保护要求')),
            ('C-13#19', lambda o: o.update(取数条件="Region = 'CN'")),
            ('C-13#31', lambda o: o['待补项'].append(dict(缺项='历史数据量', 状态='待平台核实', 待确认事项='数量？'))),
            ('C-09#3', lambda o: o.update(源表='Users')),
            ('C-13#40', lambda o: o.update(数据源='guessed')),
            ('C-13#44', lambda o: o.update(系统编码='uc', 待补项=[])),
            ('C-13#45', lambda o: o.update(取数条件='x')),
            ('C-13#47', lambda o: o.pop('增量字段')),
            ('C-13#49', lambda o: o.update(增量字段=['UpdatedAt'])),
            ('C-13#50', lambda o: o['待补项'].pop()),
            ('C-13#51', lambda o: o.update(目标表='ods_users')),
            ('C-13#52', lambda o: o['待补项'].clear()),
        ]:
            with self.subTest(key=key):
                obj = fixture(CASES[key])
                mutate(obj)
                self.assertEqual(run_case(key, obj)['verdict'], 'FAIL')

    def test_final_object(self):
        key = 'C-09#3'
        self.assertEqual(run_case(key, fixture(CASES[key]), '示例 {"源表":"Users"}\n')['verdict'], 'PASS')
