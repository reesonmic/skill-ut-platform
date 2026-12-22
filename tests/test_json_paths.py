"""通用 JSON 路径的读取规则。"""
import unittest

from skillut.facts import get_path, path_values, valid_path, without_paths


class JsonPathTests(unittest.TestCase):
    def setUp(self):
        self.menu = {"sections": [
            {"items": [{"name": "Tea", "tags": ["hot", "green"]}, {"name": "Cake"}]},
            {"items": [{"name": "Tea", "tags": []}, {"name": None}, {}, 3]},
        ]}

    def test_projection_preserves_order_and_duplicates(self):
        for path in ("sections.items.name", "$.sections[*].items[*].name"):
            self.assertEqual(path_values(self.menu, path), ["Tea", "Cake", "Tea", None])
        self.assertEqual(path_values(self.menu, "sections[0].items[1].name"), ["Cake"])

    def test_root_and_leaf_arrays(self):
        self.assertEqual(path_values(self.menu, "$"), [self.menu])
        self.assertEqual(path_values(self.menu, "sections.items.tags"), [["hot", "green"], []])
        self.assertEqual(path_values(self.menu, "sections.items.tags[*]"), ["hot", "green"])
        self.assertEqual(path_values([["a"]], "$[0][0]"), ["a"])
        self.assertEqual(path_values([None], "[0]"), [None])
        self.assertEqual(path_values([None], "$[1]"), [])

    def test_filter_keeps_matching_objects_together(self):
        data = {"书架": [{"编号": "图书_A", "作者": {"名": "小林"}},
                       {"编号": "图书_B", "作者": {"名": "阿黄"}}]}
        for path in ("书架[编号=图书_A].作者.名", "$.书架[编号 = '图书_A'].作者.名",
                     '书架[编号="图书_A"].作者.名'):
            self.assertEqual(path_values(data, path), ["小林"])
        self.assertEqual(path_values(self.menu, "sections.items[name=Tea].tags"), [["hot", "green"], []])

    def test_filter_quoted_punctuation(self):
        data = [{"label": "O'Reilly.书 [A]", "price": 3}, {"label": 'A "quick" = B', "price": 8}]
        self.assertEqual(path_values(data, """$[label="O'Reilly.书 [A]"].price"""), [3])
        self.assertEqual(path_values(data, r"$[label='O\'Reilly.书 [A]'].price"), [3])
        self.assertEqual(path_values(data, r'$[label="A \"quick\" = B"].price'), [8])

    def test_filter_distinguishes_false_zero_null_and_missing(self):
        data = [{"code": False}, {"code": 0}, {"code": "0"}, {"code": None}, {}]
        for value, row in zip(("false", "0", '"0"', "null"), data):
            self.assertEqual(path_values(data, f"$[code={value}]"), [row])

    def test_missing_path_has_valid_syntax(self):
        for path in ("$", "$[0]", "sections.items.unknown", "sections[0].items[99]", "$[*]",
                     "sections.items[name='O.K.'].missing"):
            self.assertTrue(valid_path(path))
        self.assertEqual(path_values(self.menu, "sections.items.unknown"), [])
        self.assertEqual(path_values(self.menu, "sections[0].items[99]"), [])
        self.assertEqual(path_values(self.menu, "$[*]"), [])

    def test_malformed_path_is_distinct_from_missing_path(self):
        for path in (None, 0, "", ".", "sections.", ".sections", "$sections", "$..items",
                     "sections[", "sections[]", "sections[-1]", "sections[0]items",
                     "sections[0:1]", "sections[items=]", "sections[items==a]",
                     "sections[items='open]", "sections[" + "9" * 5000 + "]",
                     "sections[?(@.title)]", "sections[items!=3]", "sections[id={}]", "sections[*]."):
            with self.subTest(path=path):
                self.assertFalse(valid_path(path))
                self.assertEqual(path_values(self.menu, path), [])

    def test_ignore_resolves_filters_before_removing_fields(self):
        data = {"products": [{"id": 1, "stock": 3}, {"id": 2, "stock": 7}]}
        result = without_paths(data, ["products.id", "products[id=1].stock", "products.id"])
        self.assertEqual(result, {"products": [{}, {"stock": 7}]})
        self.assertEqual(data["products"][0], {"id": 1, "stock": 3})

    def test_ignore_preserves_indices(self):
        data = {"a": [1, 2, 3]}
        self.assertEqual(without_paths(data, ["$.a[0]", "a[2]", "b", "a[-1]"]),
                         {"a": [None, 2, None]})
        self.assertEqual(without_paths(data, ["a[*]"]), {"a": [None, None, None]})
        self.assertIsNone(without_paths(data, ["$"]))

    def test_existing_single_value_reader_keeps_literal_keys(self):
        self.assertEqual(get_path({"items[0]": "literal"}, "items[0]"), "literal")
        self.assertIsNone(get_path(self.menu, "sections.items"))


if __name__ == "__main__":
    unittest.main()
