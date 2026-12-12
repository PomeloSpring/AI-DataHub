"""取数结果落缓存 / 回响应前的类型归一（Decimal→float、时间→字符串）。

线上缺陷形态：比率类指标（MySQL `SUM/SUM`、`AVG` → DECIMAL）落进 `adh_charts.data_cache`
时变成了字符串 `"0.0080"`，前端按**首行取值类型**识别数值列，认不出 Y 轴 → KPI 卡渲染失败
（`big_number_trend` 的 line mark 拿到 `encode: {x: undefined, y: undefined}`）。

这里锁三件事：
1. `_chart_cache_json`（data_cache 唯一写入实现）写进去的必须是 JSON 数字，不是字符串；
2. `query_dataset`（SQL / 语义 / ES 三条通道的收口）回的行必须已归一 —— 响应与缓存同口径；
3. 归一无损且幂等：已是数字/字符串的原样不动，Decimal 只改类型不改取值。
"""

import datetime as dt
import decimal
import importlib
import json
import unittest
from unittest import mock

dash = importlib.import_module("backend.modules.viz.services.dashboard_service")
ds_svc = importlib.import_module("backend.modules.viz.services.dataset_service")
rds = importlib.import_module("backend.modules.viz.services.report_document_service")


class TestChartCacheNormalization(unittest.TestCase):
    """data_cache 单一写入实现：序列化前必须归一。"""

    def _cache(self, columns, rows, extra=None):
        chart = {"chart_type": "big_number_trend", "config": "{}", "name": "订单完成率", "id": 1}
        return json.loads(dash._chart_cache_json(chart, columns, rows, extra))

    def test_decimal_lands_as_json_number(self):
        cache = self._cache(["订单完成率"], [{"订单完成率": decimal.Decimal("0.0080")}])
        value = cache["rows"][0]["订单完成率"]
        self.assertIsInstance(value, float)
        self.assertAlmostEqual(value, 0.008)

    def test_datetime_lands_as_iso_string(self):
        cache = self._cache(["日期", "数量"],
                            [{"日期": dt.datetime(2026, 12, 12, 8, 30), "数量": 3}])
        self.assertEqual(cache["rows"][0]["日期"], "2026-12-12 08:30:00")
        self.assertEqual(cache["rows"][0]["数量"], 3)

    def test_already_normalized_rows_untouched(self):
        rows = [{"订单完成率": 0.008, "名称": "甲"}]
        cache = self._cache(["订单完成率", "名称"], rows)
        self.assertEqual(cache["rows"], rows)

    def test_completeness_facts_survive_normalization(self):
        cache = self._cache(["订单完成率"], [{"订单完成率": decimal.Decimal("1.0000")}],
                            {"unpaged": True})
        self.assertTrue(cache.get("unpaged"))


class TestQueryDatasetNormalization(unittest.TestCase):
    """数据集统一取数入口：三条通道在这里收口归一。"""

    def _run(self, rows, columns, *, channel="sql"):
        ds = {"id": 7, "name": "订单完成率", "status": "active",
              "sql_query": "SELECT 1" if channel == "sql" else "",
              "object_key": "" if channel == "sql" else "order",
              "datasource_id": 0}
        raw = {"columns": list(columns), "rows": list(rows),
               "row_count": len(rows), "unpaged": True}
        with mock.patch.object(ds_svc, "get_dataset", return_value=ds), \
                mock.patch.object(ds_svc, "_assert_dataset_visible"), \
                mock.patch.object(ds_svc, "_scope_filters", return_value=[]), \
                mock.patch.object(ds_svc, "resolve_effective_source", return_value=0), \
                mock.patch.object(ds_svc, "effective_source_name", return_value="prd-cn"), \
                mock.patch.object(ds_svc, "field_formats_for", return_value={}), \
                mock.patch.object(ds_svc, "_query_sql", return_value=raw), \
                mock.patch.object(ds_svc, "_query_semantic", return_value=raw):
            return ds_svc.query_dataset(7, {}, {"user_id": 1, "username": "u", "workspace_id": 1})

    def test_sql_channel_rows_are_normalized(self):
        result = self._run([{"订单完成率": decimal.Decimal("0.0080")}], ["订单完成率"])
        value = result["rows"][0]["订单完成率"]
        self.assertIsInstance(value, float)
        self.assertAlmostEqual(value, 0.008)

    def test_semantic_channel_rows_are_normalized(self):
        result = self._run([{"订单完成率": decimal.Decimal("93.6301")}],
                           ["订单完成率"], channel="semantic")
        self.assertIsInstance(result["rows"][0]["订单完成率"], float)

    def test_normalization_does_not_change_values_or_row_count(self):
        rows = [{"日期": dt.date(2026, 12, 12), "数量": 7, "名称": "甲"}]
        result = self._run(rows, ["日期", "数量", "名称"])
        self.assertEqual(result["row_count"], 1)
        self.assertEqual(result["rows"][0]["日期"], "2026-12-12")
        self.assertEqual(result["rows"][0]["数量"], 7)
        self.assertEqual(result["rows"][0]["名称"], "甲")

    def test_idempotent_on_already_normalized_payload(self):
        rows = [{"订单完成率": 0.008}]
        result = self._run(rows, ["订单完成率"])
        self.assertEqual(result["rows"], rows)


class TestNumpyScalarNormalization(unittest.TestCase):
    """numpy 标量不能被兜底 `str()` 写成字符串（与 Decimal 同一类缺陷）。

    `df_to_columns_rows` 走 `to_json` + `json.loads` 本就 JSON 安全，但不经 DataFrame 的通道
    （语义执行、原生游标 fetchall）可能直接带出 numpy 标量：`np.int64` / `np.bool_` **不是**
    `int` / `bool` 的子类，会落到兜底 `str()` → 整数指标写成 `"5"`，前端按首行取值类型
    认不出数值列（KPI 卡渲染失败）。
    """

    def setUp(self):
        try:
            import numpy as np
        except ImportError:  # 环境无 numpy 时本组前提不成立
            self.skipTest("numpy 不可用")
        self.np = np

    def _cache(self, columns, rows):
        chart = {"chart_type": "big_number_trend", "config": "{}", "name": "t", "id": 1}
        return json.loads(dash._chart_cache_json(chart, columns, rows))

    def test_numpy_scalars_land_as_native_json_types(self):
        np = self.np
        row = self._cache(
            ["数量", "比率", "是否"],
            [{"数量": np.int64(5), "比率": np.float64(0.008), "是否": np.bool_(True)}],
        )["rows"][0]
        self.assertIsInstance(row["数量"], int)
        self.assertEqual(row["数量"], 5)
        self.assertIsInstance(row["比率"], float)
        self.assertAlmostEqual(row["比率"], 0.008)
        self.assertIs(row["是否"], True)

    def test_normalize_returns_native_types_not_numpy_objects(self):
        np = self.np
        _, rows = rds.normalize_chart_rows(["数量"], [{"数量": np.int64(5)}])
        self.assertIs(type(rows[0]["数量"]), int)


if __name__ == "__main__":
    unittest.main()
