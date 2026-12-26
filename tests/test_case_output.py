import tempfile
import unittest
from skillut.core.case_output import read_reply, save_reply


class CaseOutputTest(unittest.TestCase):
    def test_full_response_only_for_matching_run(self):
        case = dict(case_id='C-13#2', runIds=['one'], content_excerpt='摘要')
        answer = '正文' * 800 + '<file>附件</file>'
        with tempfile.TemporaryDirectory() as root:
            save_reply(root, 24, case, '<think>过程</think><tool>调用</tool>' + answer)
            self.assertEqual(read_reply(root, 24, case), (answer, True))
            self.assertEqual(read_reply(root, 25, case), ('摘要', False))
            case['runIds'] = ['two']
            self.assertEqual(read_reply(root, 24, case), ('摘要', False))
            case['content_excerpt'] = '<think>未结束'
            self.assertEqual(read_reply(root, 24, case), ('', False))
