"""原单用例回归。设置 ETL_SKILL_DIR 指向 etl-clarifying-requirements 可同时验收上下游 Schema。"""
import copy
import json
import os
import unittest
from pathlib import Path

import jsonschema
import yaml

from skillut.judge import _merge_expect, execute_case
from skillut.output_assertions import check_result
from skillut.parser import skill_sources

ROOT = Path(__file__).resolve().parents[1]
CODE = 'etl-clarifying-requirements'
SUITE = ROOT / 'docs' / '测试用例数据' / f'{CODE}_v2_58条.json'
ROWS = json.loads(SUITE.read_text(encoding='utf-8'))
CASES = {row['case_id']: row for row in ROWS}
CONTRACT = yaml.safe_load((ROOT / 'contracts' / f'{CODE}.yaml').read_text(encoding='utf-8'))
SKILL = os.environ.get('ETL_SKILL_DIR') or next(
    (d for d in skill_sources(CODE) if (Path(d) / 'assets/requirement-input.schema.json').is_file()), None)


def reference(key):
    return copy.deepcopy(CASES[key]['expected'])


def accepts(key, obj):
    case = CASES[key]
    checks = check_result(obj, case['scenario']['expect'], case['expected'])
    return bool(checks) and all(item['ok'] for item in checks)


class RequirementCases(unittest.TestCase):
    def test_unique_cases_and_payloads(self):
        self.assertEqual(len(ROWS), len(CASES))
        self.assertEqual(len(ROWS), len({json.dumps(c['payload']['arguments'], sort_keys=True) for c in ROWS}))
        self.assertEqual([k for k, c in CASES.items() if '复测 C-13' in c['name']],
                         ['C-13#33', 'C-13#34', 'C-13#35'])
        for key, c in CASES.items():
            with self.subTest(key=key):
                self.assertEqual(key.split('#')[0], c['template'])
                self.assertEqual(c['name'], c['scenario']['name'])
                args = c['payload']['arguments']
                self.assertEqual(args, c['scenario']['input'])
                self.assertFalse({'基本信息', '需求内容', 'issue', 'description'} & args.keys())
                body = args['正文']
                if not body.strip():
                    self.assertEqual(c['expected']['错误码'], 'INVALID_INPUT')
                    self.assertIn('## 字段', args['附件'])
                    continue
                self.assertTrue(body.startswith('*需求背景*\n'))
                for part in ('*需求内容*\n# ', '## 字段\n', '| 字段名 | 类型 | 注释 |'):
                    self.assertIn(part, body)

    def test_one_and_two_missing_inputs(self):
        required = {'工单类型', '状态', '创建日期', '正文'}
        omissions = [required - c['payload']['arguments'].keys() for c in ROWS if c['template'] == 'C-01']
        self.assertCountEqual(omissions, [{'工单类型'}, {'状态', '创建日期'}])
        self.assertEqual(set(CASES['C-13#40']['payload']['arguments']), required)
        for key, c in CASES.items():
            if c['template'] not in ('C-01', 'C-02'):
                continue
            with self.subTest(key=key):
                obj = reference(key)
                self.assertEqual(obj['错误码'], 'INVALID_INPUT')
                self.assertFalse(accepts(key, dict(obj, 错误码='MULTIPLE_SOURCE_TABLES')))
                self.assertFalse(accepts(key, dict(obj, 待补项=[])))
                self.assertFalse(accepts(key, dict(obj, 错误说明='请检查输入')))
        self.assertFalse(accepts('C-01#6', dict(错误码='INVALID_INPUT', 错误说明='缺少状态')))

    def test_reference_and_result_type(self):
        for key, c in CASES.items():
            with self.subTest(key=key):
                rules = c['scenario']['expect']
                self.assertTrue(rules['validate_schema'])
                self.assertNotIn('结果类型', str({k: v for k, v in rules.items() if k != 'ignore_paths'}))
                obj = reference(key)
                self.assertTrue(accepts(key, obj))
                if '待补项' in obj:
                    self.assertEqual(obj.pop('结果类型'), c['payload']['arguments']['工单类型'])
                    self.assertTrue(accepts(key, obj))
                    self.assertTrue(accepts(key, dict(obj, 结果类型='ETL运维任务')))
        self.assertIn('结果类型', CASES['C-12#1']['scenario']['expect']['ignore_paths'])

    def test_business_gaps_do_not_fabricate_values(self):
        single = reference('C-13#17')
        self.assertEqual(len(single['待补项']), 1)
        self.assertEqual(len(single['字段']), 7)
        next(f for f in single['字段'] if f['字段名'] == 'updated_at')['类型'] = 'timestamp'
        self.assertFalse(accepts('C-13#17', single))
        double = reference('C-13#50')
        self.assertCountEqual([g['缺项'] for g in double['待补项']], ['调度', '同步方式'])
        double['待补项'].reverse()
        self.assertTrue(accepts('C-13#50', double))
        for k in ('调度', '合并键', '取数条件', '增量字段'):
            self.assertFalse(accepts('C-13#50', {**double, k: '猜测值'}))
        double['待补项'].pop()
        self.assertFalse(accepts('C-13#50', double))

    def test_replaced_table_and_new_fields(self):
        old = dict(字段名='legacy_id', 类型='BIGINT', 注释='原用户编号')
        good = reference('C-13#10')
        good['字段'].append(old)
        self.assertFalse(accepts('C-13#10', good))
        incomplete = reference('C-13#54')
        self.assertNotIn('字段', incomplete)
        incomplete['待补项'][0].update(缺项='字段清单', 状态='待需求方确认')
        self.assertTrue(accepts('C-13#54', incomplete))
        self.assertFalse(accepts('C-13#54', dict(incomplete, 字段=[old])))
        self.assertFalse(accepts('C-13#54', dict(incomplete, 待补项=[])))

    def test_cron_and_range_match_only_their_own_paths(self):
        key = 'C-13#56'
        obj = reference(key)
        for value, ok in [('每天 05:25（0 25 5 * * ?）', True), ('0 25 5 * * ? 2027', False),
                          ('每天 05:25', False), ('每天 05:26（0 25 5 * * ?）', False),
                          ('0 25 * * * ?', False), ('0 25 4 * * ?', False)]:
            self.assertEqual(accepts(key, dict(obj, 调度=value)), ok)
        key = 'C-13#19'
        obj = reference(key)
        obj['标题'] = "Region = 'CN'"
        self.assertTrue(accepts(key, dict(obj, 同步范围="仅限 Region = 'CN'")))
        self.assertFalse(accepts(key, dict(obj, 同步范围="Region = 'HK'")))
        self.assertFalse(accepts(key, dict(obj, 取数条件=obj['取数条件'].replace(' OR ', ' AND '))))

    def test_wrong_results(self):
        for key, mutate in [
            ('C-03#1', lambda o: o.update(错误说明='请拆分 chat_feedback')),
            ('C-13#40', lambda o: o.update(数据源='guessed')),
            ('C-13#17', lambda o: o['待补项'][0].update(缺项='字段 created_at 的类型')),
            ('C-13#56', lambda o: o['字段'].pop()),
            ('C-13#56', lambda o: o['字段'][0].update(类型='int')),
            ('C-13#20', lambda o: o.update(取数条件='updated_at > :start')),
            ('C-13#24', lambda o: o.update(数据量={'历史数据量': False})),
            ('C-13#24', lambda o: o.update(数据量={'历史数据量': '10'})),
            ('C-13#28', lambda o: o.update(取数条件=o['取数条件'].replace('$lte', '$lt'))),
            ('C-13#33', lambda o: next(f for f in o['字段'] if f['字段名'] == 'JNAFF5').pop('保护要求')),
            ('C-13#34', lambda o: o.pop('合并键')),
            ('C-13#34', lambda o: o.update(合并键=['updated_at'])),
            ('C-13#35', lambda o: o['字段'][0].pop('目标字段')),
            ('C-13#44', lambda o: o.update(系统编码='uc')),
            ('C-13#44', lambda o: o.update(待补项=[])),
            ('C-13#44', lambda o: o['待补项'][0].update(已知信息='用户中心与 msgc 不符')),
            ('C-13#47', lambda o: o.pop('增量字段')),
            ('C-13#49', lambda o: o.update(增量字段=['UpdatedAt'])),
            ('C-13#49', lambda o: o.update(同步范围="Region = 'CN'")),
            ('C-13#52', lambda o: o['字段'][1]['保护要求'].update(处理方式='猜测方式')),
            ('C-13#57', lambda o: o.update(同步方式='增量')),
        ]:
            with self.subTest(key=key):
                obj = reference(key)
                mutate(obj)
                self.assertFalse(accepts(key, obj))

    def test_flexible_protection_question(self):
        obj = reference('C-13#52')
        obj['待补项'][0].update(缺项='Region 的加密方式', 待确认事项='请确认采用哪种方式。')
        self.assertTrue(accepts('C-13#52', obj))

    def test_field_contains_merges_by_path(self):
        base = {'field_contains': {'同步范围': 'old', '数据量.历史数据量': '行'}}
        case = {'field_contains': {'同步范围': "Region = 'CN'"}}
        self.assertEqual(_merge_expect(base, case)['field_contains'],
                         {'同步范围': "Region = 'CN'", '数据量.历史数据量': '行'})
        self.assertEqual(base['field_contains']['同步范围'], 'old')


class Replay:
    def __init__(self, case):
        self.case = case
        self.sent = []

    def snapshot_fixture(self, code, case_id):
        return None

    def submit(self, request):
        self.sent.append(request['arguments'])
        return {'run_id': 'local'}

    def poll(self, run_id, timeout):
        obj = copy.deepcopy(self.case['expected'])
        if self.case['template'] == 'C-12' and len(self.sent) % 2 == 0:
            obj.pop('结果类型')
        text = '示例 {"源表":"不应参与判定"}\n' + json.dumps(obj, ensure_ascii=False)
        return dict(status='success', content=text, total_tokens=10, duration_sec=1)


@unittest.skipUnless(SKILL, '用 ETL_SKILL_DIR 指定独立仓库中的技能目录，校验实际 Schema 和执行器')
class RequirementIntegration(unittest.TestCase):
    def test_reference_and_live_schemas(self):
        assets = Path(SKILL) / 'assets'
        example = json.loads((assets / '原单输入示例.json').read_text(encoding='utf-8'))
        self.assertEqual(CASES['C-13#56']['payload']['arguments'], example)
        validators = []
        for name in ('input', 'result'):
            schema = json.loads((assets / f'requirement-{name}.schema.json').read_text(encoding='utf-8'))
            jsonschema.Draft202012Validator.check_schema(schema)
            validators.append(jsonschema.Draft202012Validator(schema))
        inputs, outputs = validators
        for key, case in CASES.items():
            with self.subTest(key=key):
                obj = reference(key)
                args = case['payload']['arguments']
                self.assertEqual(inputs.is_valid(args), obj.get('错误码') != 'INVALID_INPUT')
                outputs.validate(obj)
                runner = Replay(case)
                result = execute_case(copy.deepcopy(case), CONTRACT, {}, runner,
                                      {'templates': {}, 'mode': 'mock', 'skill_dir': SKILL})
                self.assertEqual(runner.sent, [args] * (5 if case['template'] == 'C-12' else 1))
                self.assertEqual(result['verdict'], 'PASS', [c for c in result['checks'] if c['ok'] is False])
