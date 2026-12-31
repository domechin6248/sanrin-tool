import math
import unittest
from pathlib import Path


def _load_quote_functions() -> dict:
    """画面を起動せず、見積の計算関数だけを読み込む。"""
    source = Path(__file__).resolve().parents[1].joinpath("app.py").read_text()
    namespace = {"math": math}
    blocks = [
        ("def _fmt_m2", "def _google_maps_url"),
        ("# 引き取り費用", "def _quote_doc_url"),
    ]
    for start_marker, end_marker in blocks:
        start = source.index(start_marker)
        end = source.index(end_marker)
        exec(source[start:end], namespace)
    return namespace


QUOTE = _load_quote_functions()


def _homepage_extra_fee(tax: int) -> int:
    """ホームページの4筆目以降。0円は免税点未満。"""
    if tax <= 0:
        return 100_000
    if tax <= 1_500:
        return 50_000
    steps = (tax - 1) // 1_500 + 1
    return steps * 50_000


def _homepage_base_cost(taxes: list[int]) -> int:
    """ホームページ sanrin-hikitori.html の baseGroupCost と同じ。"""
    exempt_count = sum(1 for tax in taxes if tax <= 0)
    tax_sum = sum(tax for tax in taxes if tax > 0)
    if exempt_count == 0:
        return 300_000 + max(0, tax_sum - 10_000) * 30
    frame = 300_000 - exempt_count * 100_000
    scaled = tax_sum * 30
    if scaled <= frame:
        return 300_000
    return 300_000 + (scaled - frame)


def _homepage_normal_fee(taxes: list[int]) -> int:
    """区域外の概算。ハザード加算は含まない。"""
    if not taxes:
        return 0
    base_size = min(3, len(taxes))
    best = None
    indexes = list(range(len(taxes)))

    def walk(start: int, chosen: list[int]):
        nonlocal best
        if len(chosen) == base_size:
            inside = set(chosen)
            total = _homepage_base_cost([taxes[i] for i in chosen])
            total += sum(_homepage_extra_fee(taxes[i]) for i in indexes if i not in inside)
            if best is None or total < best:
                best = total
            return
        for index in range(start, len(taxes)):
            chosen.append(index)
            walk(index + 1, chosen)
            chosen.pop()

    walk(0, [])
    return int(best)


def _plan(taxes: list[int], zones: list[str] | None = None, areas: list[float] | None = None) -> dict:
    zones = zones or ["通常"] * len(taxes)
    areas = areas or [100.0] * len(taxes)
    rows = [
        {
            "地番": f"{index}筆目",
            "固定資産税額": tax,
            "ハザード判定": zone,
            "面積_m2": area,
        }
        for index, (tax, zone, area) in enumerate(zip(taxes, zones, areas), start=1)
    ]
    return QUOTE["_quote_plan"](QUOTE["_quote_rows"](rows))


class QuotePricingTests(unittest.TestCase):
    def test_tax_over_the_basic_limit_matches_the_homepage(self):
        plan = _plan([3000, 5000, 2500])
        self.assertEqual(plan["frame_count"], 3)
        self.assertEqual(plan["frame_tax"], 10_500)
        self.assertEqual(plan["base_surcharge"], 15_000)
        self.assertEqual(plan["extra_subtotal"], 0)
        self.assertEqual(plan["risk_subtotal"], 0)
        self.assertEqual(plan["total"], 315_000)
        self.assertEqual(plan["total"], _homepage_normal_fee([3000, 5000, 2500]))

    def test_four_parcels_choose_the_cheapest_homepage_group(self):
        taxes = [1500, 1700, 1700, 11000]
        plan = _plan(taxes)
        self.assertEqual(plan["frame_tax"], 14_400)
        self.assertEqual(plan["frame_subtotal"], 432_000)
        self.assertEqual(plan["extra_subtotal"], 50_000)
        self.assertEqual(plan["total"], 482_000)
        self.assertEqual(plan["total"], _homepage_normal_fee(taxes))

    def test_hazard_is_added_on_top_of_the_homepage_fee(self):
        plan = _plan([3000, 5000, 2500], zones=["通常", "イエロー", "通常"], areas=[100, 1500, 100])
        homepage = _homepage_normal_fee([3000, 5000, 2500])
        self.assertEqual(homepage, 315_000)
        self.assertEqual(plan["risk_subtotal"], 200_000)
        self.assertEqual(plan["total"], homepage + 200_000)

    def test_exempt_parcel_inside_the_basic_frame_matches_the_homepage(self):
        taxes = [0, 8000, 8000]
        plan = _plan(taxes)
        self.assertEqual(plan["total"], 580_000)
        self.assertEqual(plan["total"], _homepage_normal_fee(taxes))

    def test_fourth_exempt_parcel_can_stay_outside_the_frame(self):
        taxes = [1000, 1000, 1000, 0]
        plan = _plan(taxes)
        self.assertEqual(plan["total"], 350_000)
        self.assertEqual(plan["total"], _homepage_normal_fee(taxes))

    def test_tax_within_the_basic_limit_has_no_extra(self):
        plan = _plan([3000, 5000, 2000])
        self.assertEqual(plan["frame_count"], 3)
        self.assertEqual(plan["base_surcharge"], 0)
        self.assertEqual(plan["extra_subtotal"], 0)
        self.assertEqual(plan["total"], 300_000)

    def test_fourth_parcel_is_extra(self):
        plan = _plan([1000, 1000, 1000, 1000])
        self.assertEqual(plan["frame_count"], 3)
        self.assertEqual(plan["frame_subtotal"], 300_000)
        self.assertEqual(plan["extra_subtotal"], 50_000)
        self.assertEqual(plan["total"], 350_000)

    def test_yellow_and_red_units_are_unchanged(self):
        yellow, note = QUOTE["_quote_risk_amount"]("イエロー", 1500)
        self.assertEqual(yellow, 200_000)
        self.assertIn("100,000円", note)
        red, _note = QUOTE["_quote_risk_amount"]("レッド", 0)
        self.assertEqual(red, 200_000)
        plan = _plan([3000], zones=["イエロー"], areas=[1500])
        self.assertEqual(plan["frame_subtotal"], 300_000)
        self.assertEqual(plan["risk_subtotal"], 200_000)
        self.assertEqual(plan["total"], 500_000)


if __name__ == "__main__":
    unittest.main()
