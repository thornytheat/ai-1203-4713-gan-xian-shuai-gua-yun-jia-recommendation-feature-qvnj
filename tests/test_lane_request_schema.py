from __future__ import annotations

import unittest

from freight_lane_features.lane_request_schema import (
    LaneRequestParser,
    compute_utc_bucket,
    normalize_distance_to_km,
    normalize_weight_to_kg,
    parse_utc_timestamp,
)


class TestLaneRequestSchema(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = LaneRequestParser(default_bucket_minutes=30)

    def test_trap11_mixed_utc_and_plus08_fall_in_same_bucket(self) -> None:
        """TRAP-11: 混用 Z 与 +08:00 时区先统一 UTC 再分桶，同一时刻落同一时间桶。"""
        req_z = self.parser.parse_single(
            {
                "request_id": "REQ-UTC-Z",
                "lane_code": "SH-GZ-TRUNK-01",
                "origin_hub": "上海嘉定分拨中心",
                "destination_hub": "广州白云甩挂站",
                "dispatch_time": "2026-12-03T02:14:00Z",
                "cargo_weight": 18.0,
                "weight_unit": "吨",
                "line_distance": 1460,
                "distance_unit": "km",
                "candidate_carrier_ids": ["CAR-HUADONG-01"],
            }
        )
        req_cn = self.parser.parse_single(
            {
                "request_id": "REQ-UTC-08",
                "lane_code": "SH-GZ-TRUNK-01",
                "origin_hub": "上海嘉定分拨中心",
                "destination_hub": "广州白云甩挂站",
                "dispatch_time": "2026-12-03T10:14:00+08:00",
                "cargo_weight": 18000,
                "weight_unit": "kg",
                "line_distance": 1460000,
                "distance_unit": "m",
                "candidate_carrier_ids": ["CAR-HUADONG-01"],
            }
        )
        self.assertEqual(req_z.dispatch_utc, req_cn.dispatch_utc)
        self.assertEqual(req_z.utc_bucket, "2026-12-03T02:00Z")
        self.assertEqual(req_z.utc_bucket, req_cn.utc_bucket)

    def test_trap15_mixed_weight_and_distance_units_sum_accurately(self) -> None:
        """TRAP-15: 吨/公斤 与 km/m 混用先归一基准单位再合计，并随数字展示单位。"""
        batch = self.parser.parse_batch(
            [
                {
                    "request_id": "REQ-UNIT-1",
                    "lane_code": "SH-GZ-TRUNK-01",
                    "origin_hub": "上海",
                    "destination_hub": "广州",
                    "dispatch_time": "2026-12-03T02:00:00Z",
                    "cargo_weight": 12.5,
                    "weight_unit": "吨",
                    "line_distance": 1200,
                    "distance_unit": "公里",
                    "candidate_carrier_ids": ["CAR-1"],
                },
                {
                    "request_id": "REQ-UNIT-2",
                    "lane_code": "SH-GZ-TRUNK-01",
                    "origin_hub": "上海",
                    "destination_hub": "广州",
                    "dispatch_time": "2026-12-03T10:00:00+08:00",
                    "cargo_weight": 7500,
                    "weight_unit": "公斤",
                    "line_distance": 800000,
                    "distance_unit": "米",
                    "candidate_carrier_ids": ["CAR-1"],
                },
            ]
        )
        self.assertEqual(len(batch.valid_requests), 2)
        self.assertAlmostEqual(batch.summary.total_weight_kg, 20000.0, places=4)
        self.assertAlmostEqual(batch.summary.total_weight_tons, 20.0, places=4)
        self.assertAlmostEqual(batch.summary.total_distance_km, 2000.0, places=4)
        self.assertIn("kg", batch.summary.weight_display)
        self.assertIn("km", batch.summary.distance_display)
        self.assertEqual(batch.summary.bucket_counts, {"2026-12-03T02:00Z": 2})

    def test_reject_naive_timestamp_without_timezone(self) -> None:
        with self.assertRaises(ValueError):
            parse_utc_timestamp("2026-12-03T10:00:00")

    def test_weight_and_distance_normalization_display_format(self) -> None:
        weight = normalize_weight_to_kg(15.25, "t")
        dist = normalize_distance_to_km(780000, "m")
        self.assertAlmostEqual(weight.canonical_value, 15250.0)
        self.assertIn("t", weight.display_text)
        self.assertIn("kg", weight.display_text)
        self.assertAlmostEqual(dist.canonical_value, 780.0)
        self.assertIn("m", dist.display_text)
        self.assertIn("km", dist.display_text)

    def test_dirty_records_are_quarantined_without_blocking_valid_records(self) -> None:
        batch = self.parser.parse_batch(
            [
                {
                    "request_id": "REQ-OK-1",
                    "lane_code": "SZ-WH-TRUNK-02",
                    "origin_hub": "苏州",
                    "destination_hub": "武汉",
                    "dispatch_time": "2026-12-03T03:00:00Z",
                    "cargo_weight": 14,
                    "weight_unit": "t",
                    "line_distance": 780,
                    "distance_unit": "km",
                    "candidate_carrier_ids": ["CAR-A", "CAR-A", "CAR-B"],
                },
                {
                    "request_id": "REQ-BAD-NEG",
                    "lane_code": "SZ-WH-TRUNK-02",
                    "origin_hub": "苏州",
                    "destination_hub": "武汉",
                    "dispatch_time": "2026-12-03T03:00:00Z",
                    "cargo_weight": -2.0,
                    "weight_unit": "吨",
                    "line_distance": 780,
                    "distance_unit": "km",
                    "candidate_carrier_ids": ["CAR-A"],
                },
                {
                    "request_id": "REQ-BAD-UNIT",
                    "lane_code": "SZ-WH-TRUNK-02",
                    "origin_hub": "苏州",
                    "destination_hub": "武汉",
                    "dispatch_time": "2026-12-03T03:00:00Z",
                    "cargo_weight": 10.0,
                    "weight_unit": "pallets",
                    "line_distance": 780,
                    "distance_unit": "km",
                    "candidate_carrier_ids": ["CAR-A"],
                },
            ]
        )
        self.assertEqual(len(batch.valid_requests), 1)
        self.assertEqual(batch.valid_requests[0].candidate_carrier_ids, ("CAR-A", "CAR-B"))
        self.assertEqual(len(batch.quarantined), 2)
        codes = {item.error_code for item in batch.quarantined}
        self.assertIn("INVALID_CARGO_WEIGHT", codes)
        self.assertIn("UNSUPPORTED_WEIGHT_UNIT", codes)

    def test_duplicate_request_id_is_quarantined(self) -> None:
        sample = {
            "request_id": "REQ-DUP-1",
            "lane_code": "SH-GZ-TRUNK-01",
            "origin_hub": "上海",
            "destination_hub": "广州",
            "dispatch_time": "2026-12-03T04:00:00Z",
            "cargo_weight": 10.0,
            "weight_unit": "吨",
            "line_distance": 1460,
            "distance_unit": "km",
            "candidate_carrier_ids": ["CAR-1"],
        }
        batch = self.parser.parse_batch([sample, dict(sample)])
        self.assertEqual(len(batch.valid_requests), 1)
        self.assertEqual(len(batch.quarantined), 1)
        self.assertEqual(batch.quarantined[0].error_code, "DUPLICATE_REQUEST_ID")

    def test_custom_bucket_granularity_and_negative_offset(self) -> None:
        dt_utc = parse_utc_timestamp("2026-12-02T21:47:00-05:00")
        self.assertEqual(compute_utc_bucket(dt_utc, 15), "2026-12-03T02:45Z")
        self.assertEqual(compute_utc_bucket(dt_utc, 60), "2026-12-03T02:00Z")
