from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from listings.models import ScoringRun, ScrapeRun
from listings.tests.test_models import _make_listing


def _check():
    """Exit code and output lines of one check_data run."""
    out = StringIO()
    code = 0
    try:
        call_command("check_data", stdout=out)
    except SystemExit as exc:
        code = exc.code
    return code, out.getvalue().splitlines()


def _listing(n, **overrides):
    return _make_listing(
        source_site="alonhadat", source_id=str(n), url=f"https://example.com/{n}", **overrides
    )


NOW = timezone.now()


def _scrape(source, hours_ago, finished=True, listings_seen=20, **overrides):
    """A scrape run that takes one hour."""
    started = NOW - timedelta(hours=hours_ago)
    return ScrapeRun.objects.create(
        source_site=source,
        started_at=started,
        finished_at=started + timedelta(hours=1) if finished else None,
        listings_seen=listings_seen,
        **overrides,
    )


def _score(hours_ago, finished=True, **overrides):
    started = NOW - timedelta(hours=hours_ago)
    return ScoringRun.objects.create(
        started_at=started, finished_at=started if finished else None, **overrides
    )


class NumberRuleTests(TestCase):
    def test_zero_or_negative_numbers_fail(self):
        bad = [
            _listing(1, price=0),
            _listing(2, price_per_sqm=-1),
            _listing(3, area_sqm=0, is_active=False),
        ]
        _listing(4, price=1)
        code, lines = _check()
        self.assertEqual(code, 1)
        ids = ", ".join(str(listing.pk) for listing in bad)
        self.assertEqual(lines[0], f"FAIL numbers: 3 ({ids})")

    def test_null_and_positive_numbers_pass(self):
        _listing(1, price=None, price_per_sqm=None, area_sqm=None)
        _listing(2, price=4_000_000_000, price_per_sqm=60_000_000, area_sqm="0.5")
        code, lines = _check()
        self.assertEqual(code, 0)
        self.assertEqual(lines[0], "PASS numbers: 0")

    def test_prints_the_full_count_but_only_ten_ids(self):
        pks = [_listing(n, price=0).pk for n in range(11)]
        _, lines = _check()
        shown = ", ".join(map(str, pks[:10]))
        self.assertEqual(lines[0], f"FAIL numbers: 11 ({shown})")


class PhoneRuleTests(TestCase):
    def test_a_phone_number_in_any_text_field_fails(self):
        cases = [
            ("title", {"title": "Bán nhà 0900 000 000"}),
            ("address_raw", {"address_raw": "LH.0900000000, Quận 7"}),
            ("district", {"district": "Quận 7 LH 0900000000"}),
            ("ward", {"ward": "Phường 1 - 0900.000.000"}),
            ("project_name", {"project_name": "Dự án (+84) 900.000.000"}),
            ("description", {"description": "Gọi\n0900-000-000", "is_active": False}),
            ("specs_raw", {"specs_raw": {"Pháp lý": "Sổ hồng", "Khác": "0900000000"}}),
        ]
        for field, overrides in cases:
            with self.subTest(field=field):
                listing = _listing(field, **overrides)
                code, lines = _check()
                self.assertEqual(code, 1)
                self.assertEqual(lines[1], f"FAIL phone numbers: 1 ({listing.pk} {field})")
                listing.delete()

    def test_a_listing_counts_once_and_names_every_field(self):
        listing = _listing(1, title="0900000000", description="0900000000")
        _, lines = _check()
        self.assertEqual(
            lines[1], f"FAIL phone numbers: 1 ({listing.pk} title+description)"
        )

    def test_every_source_is_checked(self):
        for source in ("alonhadat", "homedy", "batdongsan", "maisonoffice"):
            _make_listing(
                source_site=source, url=f"https://example.com/{source}", title="0900000000"
            )
        _, lines = _check()
        self.assertTrue(lines[1].startswith("FAIL phone numbers: 4 "), lines[1])

    def test_prices_double_spaces_and_nulls_pass(self):
        _listing(
            1,
            title="Bán  nhà 2.050.000.000 đồng",
            description="Diện tích 100 m2,\n\n3 phòng ngủ",
            specs_raw={"Lộ giới": "12m", "Số tầng": 4, "Hướng": None},
        )
        _listing(2, address_raw=None, project_name=None, description=None, specs_raw=None)
        _listing(3, district="Quận 10", ward="Phường 14")
        _listing(4, district=None, ward=None)
        code, lines = _check()
        self.assertEqual(code, 0)
        self.assertEqual(lines[1], "PASS phone numbers: 0")


class FinishedRunRuleTests(TestCase):
    def test_unfinished_latest_scrape_run_fails_for_each_source(self):
        # Created before the older finished run, so the order must come from
        # started_at and not from the id.
        alonhadat = _scrape("alonhadat", 5, finished=False)
        _scrape("alonhadat", 30)
        homedy = _scrape("homedy", 4, finished=False, listings_seen=0)
        _scrape("homedy", 29)
        code, lines = _check()
        self.assertEqual(code, 1)
        self.assertEqual(
            lines[2],
            f"FAIL finished runs: 2 (ScrapeRun {alonhadat.pk}, ScrapeRun {homedy.pk})",
        )

    def test_finished_scrape_run_that_saw_nothing_fails_for_each_source(self):
        alonhadat = _scrape("alonhadat", 5, listings_seen=0)
        homedy = _scrape("homedy", 4, listings_seen=0)
        _score(1)
        code, lines = _check()
        self.assertEqual(code, 1)
        self.assertEqual(
            lines[2],
            f"FAIL finished runs: 2 (ScrapeRun {alonhadat.pk}, ScrapeRun {homedy.pk})",
        )

    def test_older_and_batdongsan_runs_that_saw_nothing_pass(self):
        _scrape("alonhadat", 30, listings_seen=0)
        _scrape("alonhadat", 5, listings_seen=1)
        _scrape("batdongsan", 2, listings_seen=0)
        _score(1)
        code, lines = _check()
        self.assertEqual(code, 0)
        self.assertEqual(lines[2], "PASS finished runs: 0")

    def test_unfinished_latest_scoring_run_fails(self):
        run = _score(1, finished=False)
        code, lines = _check()
        self.assertEqual(code, 1)
        self.assertEqual(lines[2], f"FAIL finished runs: 1 (ScoringRun {run.pk})")

    def test_latest_scoring_run_with_errors_fails(self):
        run = _score(1, error_count=1)
        code, lines = _check()
        self.assertEqual(code, 1)
        self.assertEqual(lines[2], f"FAIL finished runs: 1 (ScoringRun {run.pk})")

    def test_scrape_errors_old_failures_and_batdongsan_pass(self):
        _scrape("alonhadat", 30, finished=False)
        _scrape("alonhadat", 5, error_count=1, status_counts={"srp_fetch_gave_up": 1})
        _scrape("batdongsan", 2, finished=False)
        _score(29, finished=False, error_count=1)
        _score(1)
        code, lines = _check()
        self.assertEqual(code, 0)
        self.assertEqual(lines[2], "PASS finished runs: 0")

    def test_no_runs_pass(self):
        code, lines = _check()
        self.assertEqual(code, 0)
        self.assertEqual(lines[2], "PASS finished runs: 0")


class FreshScoresRuleTests(TestCase):
    def test_scoring_before_the_latest_alonhadat_run_finished_fails(self):
        _scrape("alonhadat", 30)
        scrape = _scrape("alonhadat", 3)
        score = _score(2.5)
        code, lines = _check()
        self.assertEqual(code, 1)
        self.assertEqual(
            lines[3], f"FAIL fresh scores: 1 (ScrapeRun {scrape.pk}, ScoringRun {score.pk})"
        )

    def test_unfinished_alonhadat_run_fails(self):
        scrape = _scrape("alonhadat", 3, finished=False)
        score = _score(1)
        code, lines = _check()
        self.assertEqual(code, 1)
        self.assertEqual(
            lines[3], f"FAIL fresh scores: 1 (ScrapeRun {scrape.pk}, ScoringRun {score.pk})"
        )

    def test_alonhadat_run_without_any_scoring_run_fails(self):
        scrape = _scrape("alonhadat", 3)
        code, lines = _check()
        self.assertEqual(code, 1)
        self.assertEqual(lines[3], f"FAIL fresh scores: 1 (ScrapeRun {scrape.pk})")

    def test_scoring_at_the_moment_the_run_finished_passes(self):
        _scrape("alonhadat", 3)
        _score(2)
        code, lines = _check()
        self.assertEqual(code, 0)
        self.assertEqual(lines[3], "PASS fresh scores: 0")

    def test_a_later_homedy_run_does_not_make_scores_stale(self):
        _scrape("alonhadat", 5)
        _score(4)
        _scrape("homedy", 3)
        code, lines = _check()
        self.assertEqual(code, 0)
        self.assertEqual(lines[3], "PASS fresh scores: 0")

    def test_no_alonhadat_run_passes(self):
        _scrape("homedy", 3)
        code, lines = _check()
        self.assertEqual(code, 0)
        self.assertEqual(lines[3], "PASS fresh scores: 0")
