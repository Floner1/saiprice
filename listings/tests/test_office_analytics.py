from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from listings.models import OfficeBuilding, OfficeRentHistory, OfficeSighting
from listings.tests.test_views import compare_sentence
from listings.office_analytics import (
    MIN_SUMMARY_N,
    axis_top,
    coverage,
    dashboard,
    group_rows,
    place,
    rent_by_quarter,
)


def _b(rent=None, district="Quận 1", grade="C", floor=None, fee=None):
    """One building as dashboard() reads it from .values()."""
    rent = None if rent is None else Decimal(str(rent))
    return {
        "district": district,
        "grade": grade,
        "rent_min_usd": rent,
        "rent_max_usd": rent,
        "typical_floor_sqm": None if floor is None else Decimal(str(floor)),
        "service_fee_usd": None if fee is None else Decimal(str(fee)),
    }


def _row(rows, key):
    return next(row for row in rows if row["key"] == key)


class GroupRowsTests(SimpleTestCase):
    def test_unpriced_building_counts_toward_total_only(self):
        row = _row(group_rows([_b(12), _b(None)], "district"), "Quận 1")
        self.assertEqual((row["total"], row["priced"]), (2, 1))

    def test_group_with_no_rent_still_gets_a_row(self):
        # Quận Bình Tân today: 1 building, no published rent. Dropping the row
        # would hide that the district exists at all.
        rows = group_rows([_b(None, district="Quận Bình Tân")], "district")
        row = _row(rows, "Quận Bình Tân")
        self.assertEqual(
            (row["total"], row["priced"], row["median"], row["low"]), (1, 0, None, None)
        )

    def test_null_key_is_its_own_row(self):
        rows = group_rows([_b(12, grade="A"), _b(13, grade=None)], "grade")
        self.assertEqual({row["key"] for row in rows}, {"A", None})

    def test_rent_is_the_midpoint_of_the_quoted_range(self):
        building = _b()
        building["rent_min_usd"], building["rent_max_usd"] = Decimal("27"), Decimal("28")
        self.assertEqual(_row(group_rows([building], "district"), "Quận 1")["low"], 27.5)

    def test_under_min_summary_n_has_a_range_but_no_quartiles(self):
        row = _row(group_rows([_b(10), _b(30), _b(20)], "district"), "Quận 1")
        self.assertEqual((row["low"], row["high"]), (10.0, 30.0))
        self.assertIsNone(row["median"])

    def test_ten_rents_get_quartiles(self):
        # Exclusive-method quartiles of 10..19. If MIN_SUMMARY_N is retuned
        # above 10 this fails on purpose: update the case with it.
        self.assertEqual(MIN_SUMMARY_N, 10)
        row = _row(group_rows([_b(r) for r in range(10, 20)], "district"), "Quận 1")
        self.assertEqual((row["p25"], row["median"], row["p75"]), (11.75, 14.5, 17.25))

    def test_bundled_fee_is_counted_not_averaged(self):
        buildings = [_b(fee=0), _b(fee=0), _b(fee=3), _b(fee=5), _b(fee=None)]
        row = _row(group_rows(buildings, "grade"), "C")
        self.assertEqual((row["fee_median"], row["fee_bundled"]), (4.0, 2))

    def test_null_floor_is_excluded_from_the_median(self):
        buildings = [_b(floor=200), _b(floor=None), _b(floor=500)]
        self.assertEqual(_row(group_rows(buildings, "grade"), "C")["floor_median"], 350.0)


def _summary(p25, median, p75):
    return {"p25": p25, "median": median, "p75": p75}


class AxisAndPlaceTests(SimpleTestCase):
    def test_axis_rounds_the_highest_p75_up_to_the_step(self):
        # Grade A's live p75 is 52.6
        rows = [_summary(12, 14, 17), _summary(37.8, 44.5, 52.6)]
        self.assertEqual(axis_top(rows), 60)

    def test_axis_is_none_without_a_summarized_row(self):
        self.assertIsNone(axis_top([{"p75": None}]))
        self.assertIsNone(axis_top([]))

    def test_place_widths_are_differences_of_rounded_edges(self):
        # Edges round to 11, 20, 31. Rounding each width on its own would give
        # 11, 10, 10 and move the median notch one point right.
        row = _summary(10.6, 20.2, 30.6)
        place([row], 100)
        self.assertEqual(row["bar"], {"lead": 11, "low": 9, "high": 11, "span": 20, "median": 20})

    def test_place_skips_rows_without_quartiles(self):
        row = _summary(None, None, None)
        place([row], 60)
        self.assertNotIn("bar", row)


class CoverageTests(SimpleTestCase):
    def test_counts_published_fields_and_bundled_fees(self):
        rows = coverage(
            [
                _b(12, grade=None, floor=200, fee=0),
                _b(None, grade="B", fee=None),
                _b(None, grade="B", fee=3),
            ]
        )
        self.assertEqual(
            {row["label"]: row["count"] for row in rows},
            {"Rent": 1, "Grade": 2, "Typical floor area": 1, "Service fee": 2},
        )
        # Only the 0 is bundled: 3 is a charged fee, None is unpublished.
        self.assertEqual(rows[-1]["bundled"], 1)


def _utc(*parts):
    return datetime(*parts, tzinfo=dt_timezone.utc)


OCT, NOV, FEB = _utc(2026, 10, 5), _utc(2026, 11, 5), _utc(2027, 2, 5)
MAY = _utc(2027, 5, 5)
Q1 = date(2027, 1, 1)


def _h(building, rent, observed_at, grade="C", district="Quận 1", last_seen=FEB):
    """One history row as OfficeDashboardView reads it from .values()."""
    rent = None if rent is None else Decimal(str(rent))
    return {
        "building_id": building,
        "building__grade": grade,
        "building__district": district,
        "building__last_seen_at": last_seen,
        "rent_min_usd": rent,
        "rent_max_usd": rent,
        "observed_at": observed_at,
    }


def _grade(quarter, label="Grade C"):
    return next(row for row in quarter["grades"] if row["label"] == label)


class RentByQuarterTests(SimpleTestCase):
    def _quarters(self, history, last_crawl=FEB, today=date(2027, 4, 1), sightings=()):
        return rent_by_quarter(history, last_crawl, today, sightings)

    def test_no_history_gives_an_empty_result(self):
        self.assertEqual(self._quarters([]), [])

    def test_quarters_turn_over_at_midnight_in_ho_chi_minh_city(self):
        # 16:59 UTC is still 31 December there, 18:00 UTC is 1 January.
        rows = [_h(1, 10, _utc(2026, 12, 31, 16, 59)), _h(2, 10, _utc(2026, 12, 31, 18))]
        quarters = self._quarters(rows, _utc(2026, 12, 31, 18))
        self.assertEqual([q["label"] for q in quarters], ["Q4 2026", "Q1 2027"])
        self.assertEqual([_grade(q)["priced"] for q in quarters], [1, 2])

    def test_no_quarter_after_the_last_crawl(self):
        quarters = self._quarters([_h(1, 10, OCT)], NOV, today=date(2027, 2, 5))
        self.assertEqual([q["label"] for q in quarters], ["Q4 2026"])

    def test_a_quarter_without_a_change_still_appears_with_the_rents_it_inherits(self):
        q4, q1 = self._quarters([_h(n, 10 + n, OCT) for n in range(10)])
        self.assertEqual(q1["label"], "Q1 2027")
        self.assertEqual((_grade(q1)["priced"], _grade(q1)["median"]), (10, 14.5))
        self.assertEqual((_grade(q1)["up"], _grade(q1)["down"], _grade(q1)["same"]), (0, 0, 10))
        self.assertEqual(_grade(q1)["change"], 0)

    def test_the_latest_row_in_a_quarter_wins_whatever_the_input_order(self):
        history = [_h(1, 12, FEB), _h(1, 11, NOV), _h(1, 10, OCT)]
        row = _grade(self._quarters(history)[1])
        self.assertEqual(row["rise"]["usd"], 1.0)

    def test_rent_is_the_midpoint_of_the_quoted_range(self):
        history = [_h(n, 10, OCT) for n in range(10)]
        for row in history:
            row["rent_max_usd"] = Decimal("13")
        self.assertEqual(_grade(self._quarters(history)[0])["median"], 11.5)

    def test_under_min_summary_n_has_a_count_but_no_median(self):
        row = _grade(self._quarters([_h(n, 10, OCT) for n in range(9)])[0])
        self.assertEqual((row["priced"], row["median"]), (9, None))

    def test_a_removed_rent_drops_out_of_the_count_and_the_comparison(self):
        history = [_h(1, 10, OCT), _h(2, 10, OCT), _h(1, None, FEB)]
        q4, q1 = self._quarters(history)
        self.assertEqual((_grade(q4)["priced"], _grade(q1)["priced"]), (2, 1))
        self.assertEqual((_grade(q1)["up"], _grade(q1)["down"], _grade(q1)["same"]), (0, 0, 1))

    def test_a_building_without_a_rent_last_quarter_is_not_compared(self):
        history = [_h(1, 10, OCT), _h(2, None, OCT), _h(2, 50, FEB), _h(3, 90, FEB)]
        row = _grade(self._quarters(history)[1])
        self.assertEqual((row["priced"], row["up"], row["down"], row["same"]), (3, 0, 0, 1))
        self.assertEqual(row["change"], 0)

    def test_a_building_not_seen_in_a_quarter_is_left_out_of_the_comparison(self):
        # Building 1 was rechecked in Q1, building 2 was not: its rent is old, not unchanged.
        history = [_h(1, 10, OCT), _h(2, 20, OCT, last_seen=NOV)]
        q4, q1 = self._quarters(history)
        self.assertEqual((q4["not_seen"], q1["not_seen"]), (0, 1))
        self.assertEqual((_grade(q1)["priced"], _grade(q1)["same"]), (2, 1))

    def test_a_building_missed_one_quarter_and_seen_the_next_stays_out_of_the_first(self):
        history = [_h(1, 10, OCT, last_seen=MAY), _h(2, 10, OCT, last_seen=MAY)]
        _, q1, q2 = self._quarters(history, MAY, sightings=[(1, Q1)])
        self.assertEqual((q1["label"], q1["not_seen"], _grade(q1)["same"]), ("Q1 2027", 1, 1))
        self.assertEqual((q2["label"], q2["not_seen"], _grade(q2)["same"]), ("Q2 2027", 0, 2))

    def test_a_quarter_no_crawl_reached_is_left_out(self):
        q4, q2 = self._quarters([_h(1, 10, OCT, last_seen=MAY), _h(1, 11, MAY, last_seen=MAY)], MAY)
        self.assertEqual((q4["label"], q2["label"], q2["previous"]), ("Q4 2026", "Q2 2027", "Q4 2026"))
        self.assertEqual(_grade(q2)["up"], 1)

    def test_a_past_quarter_with_a_crawl_and_no_changes_still_appears(self):
        quarters = self._quarters([_h(1, 10, OCT, last_seen=MAY)], MAY, sightings=[(1, Q1)])
        self.assertEqual([q["label"] for q in quarters], ["Q4 2026", "Q1 2027", "Q2 2027"])

    def test_last_seen_turns_over_at_midnight_in_ho_chi_minh_city(self):
        history = [
            _h(1, 10, OCT, last_seen=_utc(2026, 12, 31, 16, 59)),
            _h(2, 10, OCT, last_seen=_utc(2026, 12, 31, 18)),
        ]
        self.assertEqual(self._quarters(history)[1]["not_seen"], 1)

    def test_a_rent_quoted_as_zero_is_not_compared(self):
        # A change from 0 has no percent, and dividing by it would break the page.
        row = _grade(self._quarters([_h(1, 0, OCT), _h(1, 10, FEB)])[1])
        self.assertEqual((row["up"], row["change"]), (0, None))

    def test_average_rise_fall_and_overall_change(self):
        # +10%, +30%, -25% and one unchanged: the overall average is 15 / 4.
        history = [_h(1, 10, OCT), _h(2, 20, OCT), _h(3, 40, OCT), _h(4, 15, OCT)]
        history += [_h(1, 11, FEB), _h(2, 26, FEB), _h(3, 30, FEB)]
        row = _grade(self._quarters(history)[1])
        self.assertEqual((row["up"], row["down"], row["same"]), (2, 1, 1))
        self.assertAlmostEqual(row["rise"]["usd"], 3.5)
        self.assertAlmostEqual(row["rise"]["pct"], 20)
        self.assertAlmostEqual(row["fall"]["usd"], 10)
        self.assertAlmostEqual(row["fall"]["pct"], 25)
        self.assertAlmostEqual(row["change"], 3.75)

    def test_no_rise_no_fall_and_nothing_compared_have_no_average(self):
        q4, q1 = self._quarters([_h(1, 10, OCT)])
        self.assertEqual((_grade(q1)["rise"], _grade(q1)["fall"]), (None, None))
        self.assertIsNone(_grade(q1, "Grade A")["change"])

    def test_grades_stay_apart_and_run_a_b_c_then_not_graded(self):
        history = [_h(1, 40, OCT, "A"), _h(2, 10, OCT, None), _h(1, 44, FEB, "A")]
        q4, q1 = self._quarters(history)
        self.assertEqual(
            [(row["label"], row["priced"]) for row in q4["grades"]],
            [("Grade A", 1), ("Grade B", 0), ("Grade C", 0), ("Not graded", 1)],
        )
        self.assertEqual((_grade(q1, "Grade A")["up"], _grade(q1, "Not graded")["up"]), (1, 0))

    def test_each_quarter_ranks_its_own_district_medians(self):
        # Quận 1 leads in Q4, Quận 3 overtakes it in Q1. Quận 4 has 9 rents, one too few.
        history = [_h(n, 20, OCT) for n in range(10)]
        history += [_h(100 + n, 10, OCT, district="Quận 3") for n in range(10)]
        history += [_h(200 + n, 90, OCT, district="Quận 4") for n in range(9)]
        history += [_h(100 + n, 30, FEB, district="Quận 3") for n in range(10)]
        q4, q1 = self._quarters(history)
        self.assertEqual(
            [[(row["label"], row["median"]) for row in q["districts"]] for q in (q4, q1)],
            [[("Quận 1", 20.0), ("Quận 3", 10.0)], [("Quận 3", 30.0), ("Quận 1", 20.0)]],
        )

    def test_first_seen_counts_each_building_once_in_its_first_quarter(self):
        # Building 3 has no rent, and counts: it was still seen.
        history = [_h(1, 10, OCT), _h(1, 11, FEB), _h(2, 10, FEB), _h(3, None, FEB)]
        q4, q1 = self._quarters(history)
        self.assertEqual((q4["previous"], q1["previous"]), (None, "Q4 2026"))
        self.assertEqual(q1["first_seen"], 2)

    def test_only_a_quarter_that_has_not_ended_is_unfinished(self):
        history = [_h(1, 10, OCT)]
        # 18:00 UTC on 3 January is the 4th in Ho Chi Minh City.
        crawl = _utc(2027, 1, 3, 18)
        during = self._quarters(history, crawl, today=date(2027, 3, 31))
        self.assertEqual([q["unfinished"] for q in during], [False, True])
        self.assertEqual(during[1]["data_up_to"], date(2027, 1, 4))
        after = self._quarters(history, crawl, today=date(2027, 4, 1))
        self.assertEqual([q["unfinished"] for q in after], [False, False])


def _save(n, rent=None, district="Quận 1", grade="C", is_active=True):
    rent = None if rent is None else Decimal(str(rent))
    return OfficeBuilding.objects.create(
        source_id=str(n),
        url=f"https://maisonoffice.vn/test/{n}/",
        name=f"Building {n}",
        district=district,
        grade=grade,
        rent_min_usd=rent,
        rent_max_usd=rent,
        last_seen_at=timezone.now(),
        is_active=is_active,
    )


class DashboardTests(TestCase):
    def test_small_district_with_high_rents_is_listed_not_ranked(self):
        # The live trap: sorted by median, Huyện Bình Chánh (2 priced) ranks
        # third, above Quận 2 (137).
        for n in range(10):
            _save(n, rent=10 + n)
        _save(100, rent=30, district="Huyện Bình Chánh")
        _save(101, rent=40, district="Huyện Bình Chánh")
        ctx = dashboard()
        self.assertEqual([r["label"] for r in ctx["districts"]], ["Quận 1"])
        self.assertEqual([r["label"] for r in ctx["thin_districts"]], ["Huyện Bình Chánh"])

    def test_ranked_districts_sort_by_median_descending(self):
        for n in range(10):
            _save(n, rent=10 + n)
            _save(100 + n, rent=20 + n, district="Quận 3")
        self.assertEqual(
            [r["label"] for r in dashboard()["districts"]], ["Quận 3", "Quận 1"]
        )

    def test_grades_run_a_b_c_then_not_graded(self):
        for n, grade in enumerate([None, "C", "A", "B"]):
            _save(n, grade=grade)
        self.assertEqual(
            [r["label"] for r in dashboard()["grades"]],
            ["Grade A", "Grade B", "Grade C", "Not graded"],
        )

    def test_inactive_buildings_are_excluded(self):
        _save(1, rent=12)
        _save(2, rent=13, is_active=False)
        self.assertEqual(dashboard()["total"], 1)

    def test_each_chart_gets_its_own_scale(self):
        # Grade A tops out near 50 USD. No district has 10 grade-A buildings,
        # so the district scale follows Quận 3's grade-C rents instead.
        for n in range(10):
            _save(n, rent=40 + n, grade="A", district=f"Quận {n + 4}")
            _save(100 + n, rent=10 + n, district="Quận 3")
        ctx = dashboard()
        self.assertEqual((ctx["grade_axis"], ctx["district_axis"]), (50, 20))

    def test_empty_table_returns_zero_counts_and_no_axis(self):
        ctx = dashboard()
        self.assertEqual(
            (ctx["total"], ctx["priced"], ctx["grade_axis"], ctx["district_axis"]),
            (0, 0, None, None),
        )
        self.assertEqual(ctx["grades"], [])


class OfficeDashboardViewTests(TestCase):
    def test_page_renders_rows_and_never_prints_none(self):
        for n in range(10):
            _save(n, rent=10 + n)
        # Every nullable field null at once: rent, grade, floor, fee, district.
        _save(99, district=None, grade=None)
        response = self.client.get("/offices/")
        self.assertContains(response, "Rent by grade")
        self.assertContains(response, "How this is calculated")
        self.assertContains(response, "Quận 1")
        self.assertContains(response, "Not graded")
        self.assertContains(response, "No district")
        self.assertNotContains(response, "None")

    def test_empty_table_renders_the_empty_state(self):
        response = self.client.get("/offices/")
        self.assertContains(response, "No office buildings have been crawled yet.")
        self.assertNotContains(response, "Rent by grade")

    def test_rows_label_the_median_and_the_band_ends(self):
        for n in range(10):
            _save(n, rent=10 + n)  # 11.75 / 14.5 / 17.25
            _save(100 + n, rent=20 + n, district="Quận 3")
        html = " ".join(self.client.get("/offices/").content.decode().split())
        self.assertIn("Quận 1: median 14.5 USD, middle half 11.8 to 17.3", html)
        self.assertEqual(
            compare_sentence(html), "Quận 3 asks about 1.7 times as much rent per m² as Quận 1."
        )

    def _quarters_html(self, now, **params):
        with patch("django.utils.timezone.now", return_value=now):
            return " ".join(self.client.get("/offices/", params).content.decode().split())

    def test_one_quarter_says_there_is_nothing_to_compare(self):
        building = _save(1, rent=10)
        OfficeBuilding.objects.update(last_seen_at=NOV)
        OfficeRentHistory.objects.create(
            building=building, rent_min_usd=10, rent_max_usd=10, observed_at=OCT
        )
        html = self._quarters_html(NOV)
        self.assertIn("Q4 2026, not finished yet. Data up to 05/11/2026.", html)
        self.assertIn("nothing to compare yet", html)
        self.assertIn('<option value="Q4 2026" selected>Q4 2026</option>', html)
        self.assertNotIn("first seen by SaiPrice", html)

    def _shown_and_hidden(self, html):
        """The per-quarter blocks as {label: html}, split by whether the page hides them."""
        shown, hidden = {}, {}
        for block in html.split('<div data-quarter="')[1:]:
            label, rest = block.split('"', 1)
            (hidden if rest.startswith(" hidden>") else shown)[label] = rest
        return shown, hidden

    def _two_quarters(self):
        # 10 up to 11 (+10%), 20 down to 15 (-25%): the average change is -7.5%.
        for n, (old, new) in enumerate([(10, 11), (20, 15)]):
            building = _save(n, rent=new)
            for rent, at in ((old, OCT), (new, FEB)):
                OfficeRentHistory.objects.create(
                    building=building, rent_min_usd=rent, rent_max_usd=rent, observed_at=at
                )
        OfficeBuilding.objects.update(last_seen_at=FEB)

    def test_the_newest_quarter_shows_first_with_its_comparison(self):
        self._two_quarters()
        html = self._quarters_html(FEB)
        self.assertIn("Q1 2027, not finished yet", html)
        self.assertIn(
            '<option value="Q1 2027" selected>Q1 2027</option>'
            '<option value="Q4 2026">Q4 2026</option>',
            html,
        )
        self.assertIn("0 buildings first seen by SaiPrice", html)
        for cell in ("1.0 (10.0%)", "5.0 (25.0%)", "-7.5%"):
            self.assertIn(f">{cell}<", html)
        self.assertNotIn("nothing to compare yet", html)

    def test_a_picked_quarter_replaces_the_newest_one(self):
        self._two_quarters()
        html = self._quarters_html(FEB, quarter="Q4 2026")
        self.assertIn('<option value="Q4 2026" selected>Q4 2026</option>', html)
        shown, hidden = self._shown_and_hidden(html)
        self.assertEqual((list(shown), list(hidden)), (["Q4 2026"], ["Q1 2027"]))
        self.assertIn("so there is nothing to compare.", shown["Q4 2026"])
        self.assertNotIn("Average change", shown["Q4 2026"])
        self.assertIn("Average change", hidden["Q1 2027"])

    def test_an_unknown_quarter_falls_back_to_the_newest(self):
        self._two_quarters()
        shown, _ = self._shown_and_hidden(self._quarters_html(FEB, quarter="Q9 1999"))
        self.assertEqual(list(shown), ["Q1 2027"])

    def test_the_quarter_picker_keeps_the_picked_districts(self):
        self._two_quarters()
        html = self._quarters_html(FEB, a="Quận 1", b="Quận 3")
        self.assertIn('<input type="hidden" name="a" value="Quận 1">', html)
        self.assertIn('<input type="hidden" name="b" value="Quận 3">', html)

    def _two_districts_over_two_quarters(self):
        # Quận 3 asks 20 against Quận 1's 10 in Q4 2026, then 30 in Q1 2027.
        for n in range(10):
            for pk, district, rents in (
                (n, "Quận 1", ((10, OCT),)),
                (100 + n, "Quận 3", ((20, OCT), (30, FEB))),
            ):
                building = _save(pk, rent=rents[-1][0], district=district)
                for rent, at in rents:
                    OfficeRentHistory.objects.create(
                        building=building, rent_min_usd=rent, rent_max_usd=rent, observed_at=at
                    )
        OfficeBuilding.objects.update(last_seen_at=FEB)

    def test_the_comparison_opens_on_the_newest_quarter(self):
        self._two_districts_over_two_quarters()
        self.assertEqual(
            compare_sentence(self._quarters_html(FEB)),
            "In Q1 2027, Quận 3 asks about 3.0 times as much rent per m² as Quận 1.",
        )

    def test_the_comparison_has_a_quarter_of_its_own(self):
        self._two_districts_over_two_quarters()
        q4 = "In Q4 2026, Quận 3 asks about 2.0 times as much rent per m² as Quận 1."
        q1 = "In Q1 2027, Quận 3 asks about 3.0 times as much rent per m² as Quận 1."
        for table, compared, sentence in (
            ("Q4 2026", "Q1 2027", q1),
            ("Q1 2027", "Q4 2026", q4),
        ):
            with self.subTest(table=table, compared=compared):
                html = self._quarters_html(FEB, quarter=table, compare_quarter=compared)
                self.assertEqual(list(self._shown_and_hidden(html)[0]), [table])
                self.assertEqual(compare_sentence(html), sentence)
                # Each form carries the other's quarter through the reload.
                self.assertIn(f'<input type="hidden" name="quarter" value="{table}">', html)
                self.assertIn(
                    f'<input type="hidden" name="compare_quarter" value="{compared}">', html
                )

    def _history(self, pk, district, *rents):
        building = _save(pk, rent=rents[-1][0], district=district)
        for rent, at in rents:
            OfficeRentHistory.objects.create(
                building=building, rent_min_usd=rent, rent_max_usd=rent, observed_at=at
            )

    def test_a_district_with_too_few_rents_that_quarter_is_named_not_swapped(self):
        self._two_districts_over_two_quarters()
        for n in range(10):  # Quận 4 has 9 rents in Q4 2026 and 10 in Q1 2027.
            self._history(200 + n, "Quận 4", (40, FEB if n == 9 else OCT))
        OfficeBuilding.objects.update(last_seen_at=FEB)
        picks = {"a": "Quận 4", "b": "Quận 1"}
        self.assertEqual(
            compare_sentence(self._quarters_html(FEB, compare_quarter="Q4 2026", **picks)),
            "In Q4 2026, Quận 4 and Quận 1 cannot be compared. "
            "Quận 4 has under 10 priced buildings in that quarter.",
        )
        self.assertEqual(
            compare_sentence(self._quarters_html(FEB, compare_quarter="Q1 2027", **picks)),
            "In Q1 2027, Quận 4 asks about 4.0 times as much rent per m² as Quận 1.",
        )

    def test_a_quarter_with_one_district_cannot_hide_the_comparison(self):
        for n in range(10):
            self._history(n, "Quận 1", (10, OCT))
            self._history(100 + n, "Quận 3", (20, FEB))
        OfficeBuilding.objects.update(last_seen_at=FEB)
        html = self._quarters_html(FEB, compare_quarter="Q4 2026")
        self.assertIn("In Q1 2027, Quận 3 asks about 2.0 times", compare_sentence(html))
        picker = html[html.index('name="compare_quarter" aria-label') :].split("</select>")[0]
        self.assertNotIn("Q4 2026", picker)

    def test_the_page_reads_past_sightings_and_names_the_quarter_it_compares_with(self):
        self._history(1, "Quận 1", (10, OCT))
        self._history(2, "Quận 1", (10, OCT))
        OfficeBuilding.objects.update(last_seen_at=MAY)
        OfficeSighting.objects.create(building=OfficeBuilding.objects.get(source_id="1"), quarter=Q1)
        shown, _ = self._shown_and_hidden(self._quarters_html(MAY, quarter="Q1 2027"))
        self.assertIn("1 building not seen in this quarter", shown["Q1 2027"])
        self.assertIn("the last rent SaiPrice saw for it by the end of Q4 2026", shown["Q1 2027"])

    def test_the_page_says_how_many_buildings_were_not_seen_this_quarter(self):
        self._two_quarters()
        self._history(5, "Quận 1", (10, OCT))
        OfficeBuilding.objects.filter(source_id="5").update(last_seen_at=NOV)
        shown, _ = self._shown_and_hidden(self._quarters_html(FEB))
        self.assertIn("1 building not seen in this quarter", shown["Q1 2027"])

    def test_picking_only_a_table_quarter_leaves_the_comparison_on_the_newest(self):
        self._two_districts_over_two_quarters()
        html = self._quarters_html(FEB, quarter="Q4 2026")
        self.assertIn("In Q1 2027,", compare_sentence(html))

    def test_an_average_change_that_rounds_to_zero_has_no_sign(self):
        # +10% and -9.96% average to +0.02%, and the reverse to -0.02%.
        for old, first, second in ((100, 110, "90.04"), (100, 90, "109.96")):
            with self.subTest(first=first):
                OfficeBuilding.objects.all().delete()
                for n, new in enumerate((first, second)):
                    building = _save(n, rent=new)
                    for rent, at in ((old, OCT), (new, FEB)):
                        OfficeRentHistory.objects.create(
                            building=building, rent_min_usd=rent, rent_max_usd=rent, observed_at=at
                        )
                OfficeBuilding.objects.update(last_seen_at=FEB)
                self.assertIn(">0.0%<", self._quarters_html(FEB))

    def test_no_history_hides_the_quarter_section(self):
        _save(1, rent=10)
        self.assertNotContains(self.client.get("/offices/"), "Rent by quarter")
