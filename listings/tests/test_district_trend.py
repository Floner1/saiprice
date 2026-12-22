from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.test import TestCase

from listings.district_analytics import good_days, trend_chart, weekly_trend
from listings.models import PriceHistory, ScrapeRun
from listings.tests.test_district_analytics import _row

HCM = ZoneInfo("Asia/Ho_Chi_Minh")
# Mondays. W0 is the bulge week the trend drops. AS_OF falls in the week
# after W3, so W1 to W3 are the complete weeks on show.
W0, W1, W2, W3 = (date(2026, 11, 30) + timedelta(weeks=k) for k in range(4))
AS_OF = datetime(2026, 12, 29, 12, tzinfo=HCM)


def _at(day, hour=10):
    return datetime.combine(day, time(hour), HCM)


def _listing(seen, per_sqm_million, district="Quận 7", area=100, **overrides):
    per_sqm = per_sqm_million * 10**6
    listing = _row(per_sqm * area, area=area, district=district, **overrides)
    PriceHistory.objects.create(
        listing=listing, price=per_sqm * area, price_per_sqm=per_sqm, observed_at=seen
    )
    return listing


def _week(week, district="Quận 7", n=10, base=50, **overrides):
    # n distinct listings, n triệu/m² apart from base, first seen on the week's Tuesday.
    for k in range(n):
        _listing(_at(week + timedelta(days=1)), base + k, district=district, **overrides)


def _crawl(source="alonhadat", start=W0, days=28, seen=100, **overrides):
    for k in range(days):
        started = _at(start + timedelta(days=k), 9)
        ScrapeRun.objects.create(
            source_site=source, started_at=started,
            finished_at=started + timedelta(minutes=30), listings_seen=seen, **overrides,
        )


def _points(trend, district="Quận 7"):
    return {p["week"]: p for d in trend["districts"] if d["district"] == district for p in d["points"]}


class FirstAppearanceTests(TestCase):
    def setUp(self):
        _crawl()
        _week(W0)

    def test_a_listing_counts_in_the_week_of_its_first_price_row_at_that_price(self):
        _week(W1, n=9)
        moved = _listing(_at(W1 + timedelta(days=2)), 90)
        PriceHistory.objects.create(
            listing=moved, price=1, price_per_sqm=10**9, observed_at=_at(W2)
        )
        points = _points(weekly_trend("alonhadat", "apartment", AS_OF))
        self.assertEqual(points[W1]["count"], 10)
        self.assertEqual(points[W1]["median"], 54.5)
        self.assertEqual(points[W2]["count"], 0)

    def test_week_starts_monday_in_ho_chi_minh_time(self):
        # Sunday 23:30 UTC is already Monday 06:30 in Ho Chi Minh City.
        _week(W1)
        sunday_night_utc = datetime.combine(W2 - timedelta(days=1), time(23, 30), ZoneInfo("UTC"))
        _listing(sunday_night_utc, 70)
        points = _points(weekly_trend("alonhadat", "apartment", AS_OF))
        self.assertEqual(points[W1]["count"], 10)
        self.assertEqual(points[W2]["count"], 1)

    def test_first_row_without_price_per_sqm_is_not_counted(self):
        _week(W1)
        listing = _row(5 * 10**9, area=100)
        PriceHistory.objects.create(listing=listing, price=5 * 10**9, observed_at=_at(W1))
        PriceHistory.objects.create(
            listing=listing, price=6 * 10**9, price_per_sqm=60 * 10**6, observed_at=_at(W2)
        )
        points = _points(weekly_trend("alonhadat", "apartment", AS_OF))
        self.assertEqual(points[W1]["count"], 10)
        self.assertEqual(points[W2]["count"], 0)


class LeadingBulgeTests(TestCase):
    def setUp(self):
        _crawl()

    def test_the_first_week_with_listings_is_dropped(self):
        _week(W0)
        _week(W1)
        trend = weekly_trend("alonhadat", "apartment", AS_OF)
        self.assertEqual(trend["weeks"], [W1, W2, W3])

    def test_following_weeks_above_twice_the_median_count_drop_too(self):
        # Weekly counts 3, 60, 25, 10, 10: median 10, so 60 and 25 are backlog.
        _week(W0 - timedelta(weeks=1), n=3)
        _week(W0, n=60)
        _week(W1, n=25)
        _week(W2)
        _week(W3)
        trend = weekly_trend("alonhadat", "apartment", AS_OF)
        self.assertEqual(trend["weeks"], [W2, W3])

    def test_the_current_week_is_left_out_until_it_ends(self):
        _week(W0)
        _week(W1)
        _week(W3 + timedelta(weeks=1))
        trend = weekly_trend("alonhadat", "apartment", AS_OF)
        self.assertEqual(trend["weeks"][-1], W3)

    def test_a_series_with_only_one_week_is_empty(self):
        _week(W0)
        self.assertEqual(weekly_trend("alonhadat", "apartment", AS_OF), {"weeks": [], "citywide": None, "districts": []})


class MinimumListingsTests(TestCase):
    def setUp(self):
        _crawl()
        _week(W0)

    def test_nine_listings_hide_the_point_and_keep_the_count(self):
        _week(W1, n=9)
        point = _points(weekly_trend("alonhadat", "apartment", AS_OF))[W1]
        self.assertEqual(point["hidden"], "fewer than 10 listings")
        self.assertEqual(point["count"], 9)
        self.assertIsNone(point["median"])

    def test_ten_listings_show_with_quartiles(self):
        _week(W1)
        point = _points(weekly_trend("alonhadat", "apartment", AS_OF))[W1]
        self.assertIsNone(point["hidden"])
        self.assertEqual((point["p25"], point["median"], point["p75"]), (51.75, 54.5, 57.25))

    def test_reposts_at_one_price_and_area_count_once(self):
        _week(W1, n=9)
        _listing(_at(W1), 50)
        point = _points(weekly_trend("alonhadat", "apartment", AS_OF))[W1]
        self.assertEqual(point["count"], 9)

    def test_apartments_under_the_floor_and_rents_are_left_out(self):
        _week(W1, n=9)
        _listing(_at(W1), 9)
        _listing(_at(W1), 60, listing_intent="rent")
        _listing(_at(W1), 60, area=600)
        point = _points(weekly_trend("alonhadat", "apartment", AS_OF))[W1]
        self.assertEqual(point["count"], 9)

    def test_districts_with_more_visible_weeks_come_first(self):
        _week(W1, district="Quận 1")
        _week(W2, district="Quận 1")
        _week(W1)
        trend = weekly_trend("alonhadat", "apartment", AS_OF)
        self.assertEqual([(d["district"], d["visible"]) for d in trend["districts"]], [("Quận 1", 2), ("Quận 7", 1)])


class BlockedDayTests(TestCase):
    def setUp(self):
        _week(W0)
        _week(W1)

    def _hidden(self):
        return _points(weekly_trend("alonhadat", "apartment", AS_OF))[W1]["hidden"]

    def test_four_good_days_keep_the_week(self):
        _crawl(start=W1, days=4)
        self.assertIsNone(self._hidden())

    def test_three_good_days_hide_the_week(self):
        _crawl(start=W1, days=3)
        self.assertEqual(self._hidden(), "crawl gaps that week")

    def test_an_unfinished_run_is_not_a_good_day(self):
        _crawl(start=W1, days=3)
        ScrapeRun.objects.create(source_site="alonhadat", started_at=_at(W1 + timedelta(days=5)), listings_seen=100)
        self.assertEqual(self._hidden(), "crawl gaps that week")

    def test_a_run_under_half_the_prior_one_is_not_a_good_day(self):
        _crawl(start=W1, days=3)
        _crawl(start=W1 + timedelta(days=3), days=1, seen=49)
        self.assertEqual(self._hidden(), "crawl gaps that week")
        ScrapeRun.objects.filter(listings_seen=49).update(listings_seen=50)
        self.assertIsNone(self._hidden())

    def test_a_run_with_zero_seen_is_not_a_good_day(self):
        _crawl(start=W1, days=3, seen=0)
        _crawl(start=W1 + timedelta(days=3), days=4, seen=0)
        self.assertEqual(self._hidden(), "crawl gaps that week")

    def test_a_bot_challenge_code_spoils_the_day(self):
        _crawl(start=W1, days=3)
        _crawl(start=W1 + timedelta(days=3), days=1, status_counts={"ldp_bot_challenge": 1})
        self.assertEqual(self._hidden(), "crawl gaps that week")

    def test_another_sources_runs_do_not_count(self):
        _crawl(source="homedy", start=W1, days=7)
        self.assertEqual(self._hidden(), "crawl gaps that week")

    def test_a_land_only_run_is_not_a_good_day_for_apartments(self):
        _crawl(start=W1, days=3, types="apartment,house,villa")
        _crawl(start=W1 + timedelta(days=3), days=1, types="land")
        land_day = W1 + timedelta(days=3)
        self.assertNotIn(land_day, good_days("alonhadat", "apartment"))
        self.assertEqual(good_days("alonhadat", "land"), {land_day})
        self.assertEqual(self._hidden(), "crawl gaps that week")

    def test_a_small_land_run_does_not_lower_the_bar_for_apartments(self):
        # 40 is under half of the last apartment run's 100, not of land's 50.
        _crawl(start=W1, days=1, types="apartment,house,villa")
        _crawl(start=W1 + timedelta(days=1), days=1, seen=50, types="land")
        _crawl(start=W1 + timedelta(days=2), days=1, seen=40, types="apartment,house,villa")
        self.assertEqual(good_days("alonhadat", "apartment"), {W1})

    def test_a_run_with_no_types_counts_for_every_type(self):
        _crawl(start=W1, days=4)
        days = {W1 + timedelta(days=k) for k in range(4)}
        self.assertEqual(good_days("alonhadat", "apartment"), days)
        self.assertEqual(good_days("alonhadat", "land"), days)
        self.assertIsNone(self._hidden())

    def test_crawl_gaps_win_over_a_low_count(self):
        _week(W2, n=3)
        point = _points(weekly_trend("alonhadat", "apartment", AS_OF))[W2]
        self.assertEqual(point["hidden"], "crawl gaps that week")
        self.assertEqual(point["count"], 3)


class NoPoolingTests(TestCase):
    def setUp(self):
        _crawl()
        _crawl(source="homedy")

    def test_sources_never_share_a_series(self):
        _week(W0)
        _week(W1, n=5)
        _week(W0, source_site="homedy")
        _week(W1, n=5, source_site="homedy")
        for source in ("alonhadat", "homedy"):
            point = _points(weekly_trend(source, "apartment", AS_OF))[W1]
            self.assertEqual((point["count"], point["hidden"]), (5, "fewer than 10 listings"))

    def test_property_types_never_share_a_series(self):
        _week(W0)
        _week(W1, n=5)
        _week(W0, property_type="villa")
        _week(W1, n=5, property_type="villa")
        for property_type in ("apartment", "villa"):
            self.assertEqual(_points(weekly_trend("alonhadat", property_type, AS_OF))[W1]["count"], 5)

    def test_each_source_drops_its_own_first_week(self):
        _week(W0)
        _week(W1)
        _week(W1, source_site="homedy")
        _week(W2, source_site="homedy")
        self.assertEqual(weekly_trend("alonhadat", "apartment", AS_OF)["weeks"], [W1, W2, W3])
        self.assertEqual(weekly_trend("homedy", "apartment", AS_OF)["weeks"], [W2, W3])


class CitywideTests(TestCase):
    def setUp(self):
        _crawl()
        _week(W0)

    def test_districts_pool_into_one_citywide_series(self):
        _week(W1, n=5)
        _week(W1, n=5, district="Quận 1")
        trend = weekly_trend("alonhadat", "apartment", AS_OF)
        city = {p["week"]: p for p in trend["citywide"]["points"]}
        self.assertEqual((city[W1]["count"], city[W1]["hidden"]), (10, None))
        self.assertEqual(_points(trend)[W1]["hidden"], "fewer than 10 listings")

    def test_citywide_follows_crawl_gaps(self):
        ScrapeRun.objects.filter(started_at__date__gte=W2, started_at__date__lt=W3).delete()
        _week(W2)
        city = {p["week"]: p for p in weekly_trend("alonhadat", "apartment", AS_OF)["citywide"]["points"]}
        self.assertEqual(city[W2]["hidden"], "crawl gaps that week")


class AfterGapTests(TestCase):
    def test_the_week_after_a_crawl_gap_shows_and_says_so(self):
        _crawl(start=W0, days=7)
        _crawl(start=W2, days=14)
        _week(W0)
        for week in (W1, W2, W3):
            _week(week)
        points = _points(weekly_trend("alonhadat", "apartment", AS_OF))
        self.assertEqual(points[W1]["hidden"], "crawl gaps that week")
        self.assertEqual((points[W2]["hidden"], points[W2]["after_gap"]), (None, True))
        self.assertFalse(points[W3]["after_gap"])


def _line(medians, style="first", after_gap=()):
    points = [
        {
            "week": W0 + timedelta(weeks=i), "median": m, "p25": m and m - 5, "p75": m and m + 5,
            "count": 12, "hidden": None if m else "fewer than 10 listings", "after_gap": i in after_gap,
        }
        for i, m in enumerate(medians)
    ]
    return {"label": style, "style": style, "points": points}


class TrendChartTests(TestCase):
    WEEKS = [W0, W1, W2, W3]

    def _chart(self, *lines):
        return trend_chart(self.WEEKS, list(lines), width=400, height=200, right=100, text=12)

    def test_a_hidden_week_breaks_the_line(self):
        line = self._chart(_line([50, 60, None, 70]))["lines"][0]
        self.assertEqual(line["path"].count("M"), 2)
        self.assertEqual(len(line["dots"]), 3)

    def test_a_bridge_joins_the_points_on_either_side_of_hidden_weeks(self):
        line = self._chart(_line([50, None, None, 70]))["lines"][0]
        first, last = line["dots"]
        self.assertEqual(line["bridge"], f"M{first['x']} {first['y']} L{last['x']} {last['y']}")

    def test_no_bridge_before_the_first_or_after_the_last_point(self):
        self.assertEqual(self._chart(_line([None, 50, 60, None]))["lines"][0]["bridge"], "")

    def test_y_ticks_are_clean_steps_around_the_medians(self):
        ticks = [t["value"] for t in self._chart(_line([52, 61, 58, 67]))["y_ticks"]]
        self.assertEqual(ticks, [50, 55, 60, 65, 70])

    def test_month_ticks_mark_the_first_week_of_each_month(self):
        ticks = [t["week"] for t in self._chart(_line([50, 60, 55, 70]))["x_ticks"]]
        self.assertEqual(ticks, [W0, W1])

    def test_end_labels_that_would_touch_are_pushed_apart(self):
        chart = self._chart(_line([50, 60, 55, 70]), _line([50, 60, 55, 70.5], "second"))
        first, second = (line["label_y"] for line in chart["lines"])
        self.assertGreaterEqual(abs(first - second), 14)

    def test_coordinates_are_whole_numbers(self):
        dot = self._chart(_line([50.3, 60.7, 55.1, 70.9]))["lines"][0]["dots"][1]
        self.assertIsInstance(dot["x"], int)
        self.assertIsInstance(dot["y"], int)

    def _tip_text(self, dot):
        return " ".join(line["text"] for line in dot["tip"]["lines"])

    def test_a_filled_dot_tip_gives_the_numbers_and_says_what_filled_means(self):
        dot = self._chart(_line([50, 60.25, 55, 70], "Quận 7"))["lines"][0]["dots"][1]
        text = self._tip_text(dot)
        for part in ("Quận 7", "07/12/2026", "60.3 triệu/m²", "12 listings", "55 to 65", "Filled dot"):
            self.assertIn(part, text)
        self.assertNotIn("Hollow dot", text)

    def test_a_hollow_dot_tip_says_it_follows_a_crawl_gap(self):
        dot = self._chart(_line([50, 60, 55, 70], after_gap={2}))["lines"][0]["dots"][2]
        self.assertIn("Hollow dot: the first week after a crawl gap", self._tip_text(dot))

    def test_tips_stay_inside_the_chart_and_flip_below_near_the_top(self):
        chart = self._chart(_line([50, 60, 55, 70]))
        for dot in chart["lines"][0]["dots"]:
            tip = dot["tip"]
            self.assertGreaterEqual(tip["x"], 0)
            self.assertLessEqual(tip["x"] + tip["w"], chart["width"])
            self.assertGreaterEqual(tip["y"], 0)
        top = chart["lines"][0]["dots"][3]
        self.assertGreater(top["tip"]["y"], top["y"])

    def test_no_visible_point_means_no_chart(self):
        self.assertIsNone(self._chart(_line([None, None, None, None])))


class TrendViewTests(TestCase):
    """The page runs on today's date, so fixtures sit in the four weeks before this one."""

    def setUp(self):
        this_week = date.today() - timedelta(days=date.today().weekday())
        self.weeks = [this_week - timedelta(weeks=k) for k in range(6, 0, -1)]
        _crawl(start=self.weeks[0], days=42)
        _week(self.weeks[0], district="Quận 3")
        for week in self.weeks[1:]:
            _week(week, district="Quận 1", base=80)
            _week(week, district="Quận 7")
        _week(self.weeks[1], district="Quận 3")

    def _get(self, **params):
        return self.client.get("/districts/", params)

    def test_defaults_to_apartments_and_the_one_district_with_most_weeks(self):
        trend = self._get().context["trend"]
        self.assertEqual(trend["type"], "apartment")
        self.assertEqual([line["label"] for line in trend["lines"]], ["Quận 1", "All districts"])
        self.assertEqual(trend["ready"], ["Quận 1", "Quận 7"])

    def test_only_the_picked_lines_are_drawn(self):
        trend = self._get(first="Quận 1", second="Quận 7").context["trend"]
        self.assertEqual([line["label"] for line in trend["lines"]], ["Quận 1", "Quận 7"])
        self.assertTrue(trend["dashed"])

    def test_one_district_and_no_district_draws_one_line(self):
        trend = self._get(first="Quận 1", second="").context["trend"]
        self.assertEqual([line["label"] for line in trend["lines"]], ["Quận 1"])

    def test_all_districts_is_a_pick(self):
        response = self._get(first="", second="All districts")
        self.assertEqual([line["label"] for line in response.context["trend"]["lines"]], ["All districts"])
        self.assertContains(response, '<option value="All districts" selected>')

    def test_no_picks_draws_nothing_and_says_so(self):
        response = self._get(first="", second="")
        self.assertEqual(response.context["trend"]["lines"], [])
        self.assertContains(response, "Pick a district or All districts to see its weekly trend.")

    def test_a_district_without_four_visible_weeks_says_not_enough_data(self):
        response = self._get(first="Quận 3", second="")
        self.assertEqual(response.context["trend"]["lines"], [])
        self.assertContains(response, "Quận 3: not enough data")

    def test_unknown_values_fall_back(self):
        trend = self._get(type="castle", first="<script>", second="Quận 7").context["trend"]
        self.assertEqual(trend["type"], "apartment")
        self.assertEqual([line["label"] for line in trend["lines"]], ["Quận 7"])

    def test_the_same_district_twice_draws_once(self):
        trend = self._get(first="Quận 7", second="Quận 7").context["trend"]
        self.assertEqual([line["label"] for line in trend["lines"]], ["Quận 7"])

    def test_picked_values_are_escaped(self):
        self.assertNotContains(self._get(first="<script>x</script>"), "<script>x</script>")

    def test_the_chart_is_an_image_with_a_title_and_a_table_follows(self):
        html = self._get().content.decode()
        self.assertIn('role="img"', html)
        self.assertIn("<title>", html)
        self.assertIn("<table", html[html.index('role="img"'):])

    def test_the_table_groups_columns_by_figure_then_district(self):
        html = self._get().content.decode()
        head = html[html.index("<thead", html.index('id="trend"')):html.index("</thead>", html.index('id="trend"'))]
        self.assertLess(head.index(">Median</th>"), head.index(">Middle half</th>"))
        self.assertLess(head.index(">Middle half</th>"), head.index(">Listings</th>"))
        self.assertEqual(head.count(">All districts</th>"), 3)
        self.assertEqual(head.count(">Quận\u00a01</th>"), 3)

    def test_the_default_page_shows_every_bar_and_no_clear(self):
        response = self._get()
        self.assertEqual(len(response.context["bars"]), 3)
        self.assertNotContains(response, ">Clear</a>")

    def test_compare_shows_only_the_two_compared_bars(self):
        response = self._get(a="Quận 7", b="Quận 1")
        self.assertEqual([r["district"] for r in response.context["bars"]], ["Quận 1", "Quận 7"])
        self.assertEqual(len(response.context["districts"]), 3)

    def test_clear_drops_the_comparison_and_keeps_the_trend_picks(self):
        response = self._get(a="Quận 1", b="Quận 7", first="Quận 1")
        self.assertEqual(response.context["compare_clear"], "/districts/?a=&b=&first=Qu%E1%BA%ADn+1#compare")
        self.assertContains(response, ">Clear</a>")

    def test_after_clear_both_pickers_say_choose_district(self):
        response = self._get(a="", b="")
        self.assertEqual(len(response.context["bars"]), 3)
        self.assertContains(response, '<option value="" disabled selected>Choose district</option>', count=2)
        self.assertContains(response, " required ", count=2)
        self.assertNotContains(response, "times as much")

    def test_bars_run_in_district_order(self):
        names = [r["district"] for r in self._get().context["bars"]]
        self.assertEqual(names, ["Quận 1", "Quận 3", "Quận 7"])

    def test_the_chart_names_both_axes(self):
        html = self._get().content.decode()
        self.assertIn("Median, triệu/m²", html)
        self.assertIn("Week listings first appeared", html)

    def test_a_week_after_a_crawl_gap_is_hollow_and_noted(self):
        ScrapeRun.objects.filter(
            started_at__date__gte=self.weeks[2], started_at__date__lt=self.weeks[3]
        ).delete()
        response = self._get()
        self.assertContains(response, ", first week after a crawl gap</span>", count=1)
        self.assertContains(response, "Crawl gaps that week, no figures", count=1)

    def test_a_crawl_gap_week_after_another_gets_no_marker(self):
        ScrapeRun.objects.filter(
            started_at__date__gte=self.weeks[2], started_at__date__lt=self.weeks[4]
        ).delete()
        rows = {row["week"]: row for row in self._get().context["trend"]["rows"]}
        self.assertEqual([rows[w]["gap"] for w in self.weeks[2:5]], [True, True, False])
        self.assertEqual([rows[w]["after_gap"] for w in self.weeks[2:5]], [False, False, True])

    def test_an_empty_database_still_renders(self):
        PriceHistory.objects.all().delete()
        response = self._get()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Not enough data for a weekly trend yet")

    def test_the_compare_form_keeps_the_trend_picks(self):
        html = self._get(first="Quận 7", second="").content.decode()
        compare = html[html.index('id="compare"'):html.index("</form>", html.index('id="compare"'))]
        self.assertIn('<input type="hidden" name="type" value="apartment">', compare)
        self.assertIn('<input type="hidden" name="first" value="Quận 7">', compare)
        self.assertIn('<input type="hidden" name="second" value="">', compare)

    def test_the_compare_form_carries_no_trend_picks_without_a_trend(self):
        PriceHistory.objects.all().delete()
        html = self._get().content.decode()
        start = html.index('id="compare"')
        self.assertNotIn('name="first"', html[start:html.index("</form>", start)])

    def test_district_options_without_enough_weeks_say_so(self):
        response = self._get()
        self.assertContains(response, '<option value="Quận 3">Quận 3 (not enough data)</option>', count=2)
        self.assertNotContains(response, "Quận 7 (not enough data)")
