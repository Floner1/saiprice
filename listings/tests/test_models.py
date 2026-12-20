from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import FieldDoesNotExist
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from listings.models import (
    Agent, DistrictSnapshot, Listing, PriceHistory, ScoringRun, ScrapeRun,
)
from listings.scraping.parsers import ParsedListing
from listings.upsert import upsert


def _make_listing(**overrides):
    defaults = dict(
        source_site="batdongsan",
        source_id="1",
        url="https://batdongsan.com.vn/listing-pr1",
        title="Test listing",
        category_id_source=324,
        property_type="apartment",
        listing_intent="sale",
        last_seen_at=timezone.now(),
    )
    defaults.update(overrides)
    return Listing.objects.create(**defaults)


class UrlFieldLengthTests(TestCase):
    def test_url_max_length_is_500(self):
        field = Listing._meta.get_field("url")
        self.assertEqual(field.max_length, 500)


class NoPhoneNumberFieldTests(TestCase):
    def test_listing_has_no_phone_number_field(self):
        with self.assertRaises(FieldDoesNotExist):
            Listing._meta.get_field("phone_number")


class NoAgentNameFieldTests(TestCase):
    def test_agent_has_no_name_field(self):
        with self.assertRaises(FieldDoesNotExist):
            Agent._meta.get_field("name")


class ListingUniquenessTests(TestCase):
    def test_source_site_source_id_unique_together_enforced(self):
        _make_listing(source_id="dup", url="https://batdongsan.com.vn/a-pr1")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                _make_listing(source_id="dup", url="https://batdongsan.com.vn/b-pr1")


class DistrictSnapshotUniquenessTests(TestCase):
    def _snapshot(self, **overrides):
        fields = dict(
            snapshot_date=date(2026, 11, 12),
            source_site="alonhadat",
            district="Quận 7",
            property_type="apartment",
            listing_count=3,
            distinct_count=3,
            median_price_per_sqm=60_000_000,
            median_price=3_000_000_000,
        )
        fields.update(overrides)
        return DistrictSnapshot.objects.create(**fields)

    def test_four_key_fields_unique_together_enforced(self):
        self._snapshot()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self._snapshot(listing_count=9)

    def test_any_one_key_field_may_differ(self):
        self._snapshot()
        self._snapshot(snapshot_date=date(2026, 11, 13))
        self._snapshot(source_site="homedy")
        self._snapshot(district="Quận 2")
        self._snapshot(property_type="villa")
        self.assertEqual(DistrictSnapshot.objects.count(), 5)

    def test_quartiles_are_nullable(self):
        row = self._snapshot()
        self.assertIsNone(row.p25_price_per_sqm)
        self.assertIsNone(row.p75_price_per_sqm)


class AgentDedupTests(TestCase):
    def _parsed(self, source_id):
        return ParsedListing(
            source_site="alonhadat",
            source_id=source_id,
            agent_source_id="900",
            expired=False,
            fields={
                "url": f"https://alonhadat.com.vn/{source_id}.html",
                "title": "Test",
                "property_type": "apartment",
                "listing_intent": "sale",
            },
        )

    def test_two_listings_same_agent_reuse_one_agent_row(self):
        upsert(self._parsed("a"))
        upsert(self._parsed("b"))
        agents = Agent.objects.filter(source_site="alonhadat", source_id="900")
        self.assertEqual(agents.count(), 1)
        listing_a, listing_b = Listing.objects.filter(source_id__in=["a", "b"])
        self.assertEqual(listing_a.agent_id, agents.get().pk)
        self.assertEqual(listing_b.agent_id, agents.get().pk)


class PriceHistoryUpsertPatternTests(TestCase):
    """Exercises the upsert pattern directly against the ORM: a PriceHistory
    row is inserted only when the incoming price differs from what's stored."""

    def _upsert_pass(self, source_id, url, price):
        existing = Listing.objects.filter(source_site="batdongsan", source_id=source_id).first()
        if existing and existing.price != price:
            PriceHistory.objects.create(
                listing=existing, price=price, observed_at=timezone.now()
            )
        listing, created = Listing.objects.update_or_create(
            source_site="batdongsan",
            source_id=source_id,
            defaults={
                "url": url,
                "title": "Test",
                "category_id_source": 324,
                "property_type": "apartment",
                "listing_intent": "sale",
                "price": price,
                "last_seen_at": timezone.now(),
            },
        )
        if created:
            PriceHistory.objects.create(listing=listing, price=price, observed_at=timezone.now())
        return listing

    def test_first_insert_creates_exactly_one_price_history_row(self):
        listing = self._upsert_pass("1", "https://batdongsan.com.vn/pr1", 1000)
        self.assertEqual(PriceHistory.objects.filter(listing=listing).count(), 1)

    def test_same_price_creates_no_new_row(self):
        listing = self._upsert_pass("2", "https://batdongsan.com.vn/pr2", 1000)
        self._upsert_pass("2", "https://batdongsan.com.vn/pr2", 1000)
        self.assertEqual(PriceHistory.objects.filter(listing=listing).count(), 1)

    def test_price_change_creates_exactly_one_new_row(self):
        listing = self._upsert_pass("3", "https://batdongsan.com.vn/pr3", 1000)
        self._upsert_pass("3", "https://batdongsan.com.vn/pr3", 2000)
        self.assertEqual(PriceHistory.objects.filter(listing=listing).count(), 2)


class NegotiablePriceUpsertTests(TestCase):
    """A negotiable ("Thỏa thuận") listing still gets exactly one
    PriceHistory row (with null price) at insert time, so the
    days_on_market posted_date-null fallback has something to compute from."""

    def _parsed(self):
        return ParsedListing(
            source_site="alonhadat",
            source_id="neg1",
            agent_source_id=None,
            expired=False,
            fields={
                "url": "https://alonhadat.com.vn/neg1.html",
                "title": "Negotiable listing",
                "property_type": "house",
                "listing_intent": "sale",
                "price": None,
            },
        )

    def test_null_price_insert_creates_one_price_history_row(self):
        upsert(self._parsed())
        listing = Listing.objects.get(source_site="alonhadat", source_id="neg1")
        history = PriceHistory.objects.filter(listing=listing)
        self.assertEqual(history.count(), 1)
        self.assertIsNone(history.get().price)

    def test_days_on_market_fallback_works_for_negotiable_listing(self):
        upsert(self._parsed())
        listing = Listing.objects.get(source_site="alonhadat", source_id="neg1")
        self.assertIsNone(listing.posted_date)
        self.assertEqual(listing.days_on_market, 0)


class DaysOnMarketTests(TestCase):
    def test_uses_posted_date_when_present_and_still_active(self):
        posted = (timezone.now() - timedelta(days=10)).date()
        listing = _make_listing(
            source_id="dom1",
            url="https://batdongsan.com.vn/dom1-pr1",
            posted_date=posted,
        )
        self.assertEqual(listing.days_on_market, 10)

    def test_uses_delisted_at_as_end_when_delisted(self):
        posted = (timezone.now() - timedelta(days=20)).date()
        delisted = timezone.now() - timedelta(days=5)
        listing = _make_listing(
            source_id="dom2",
            url="https://batdongsan.com.vn/dom2-pr1",
            posted_date=posted,
            delisted_at=delisted,
        )
        self.assertEqual(listing.days_on_market, 15)

    def test_falls_back_to_earliest_price_history_when_posted_date_null(self):
        listing = _make_listing(
            source_id="dom3",
            url="https://batdongsan.com.vn/dom3-pr1",
            posted_date=None,
        )
        observed = timezone.now() - timedelta(days=7)
        PriceHistory.objects.create(listing=listing, price=1000, observed_at=observed)
        self.assertEqual(listing.days_on_market, 7)

    def test_none_when_no_posted_date_and_no_price_history(self):
        listing = _make_listing(
            source_id="dom4",
            url="https://batdongsan.com.vn/dom4-pr1",
            posted_date=None,
        )
        self.assertIsNone(listing.days_on_market)


class ReactivationTests(TestCase):
    """A listing that was delisted, then reappears on a later crawl, must
    have delisted_at cleared by upsert() so days_on_market falls through to
    now() again. Otherwise the stale delisted_at caps the age and silently
    suppresses the stale_listing anomaly rule."""

    def test_reactivation_clears_stale_delisted_at(self):
        posted = (timezone.now() - timedelta(days=95)).date()
        delisted = timezone.now() - timedelta(days=10)
        _make_listing(
            source_site="alonhadat",
            source_id="react1",
            url="https://alonhadat.com.vn/react1.html",
            posted_date=posted,
            is_active=False,
            delisted_at=delisted,
        )

        parsed = ParsedListing(
            source_site="alonhadat",
            source_id="react1",
            agent_source_id=None,
            expired=False,
            fields={
                "url": "https://alonhadat.com.vn/react1.html",
                "title": "Reactivated listing",
                "property_type": "house",
                "listing_intent": "sale",
                "price": 1000,
                "posted_date": posted,
            },
        )
        upsert(parsed)

        listing = Listing.objects.get(source_site="alonhadat", source_id="react1")
        self.assertTrue(listing.is_active)
        self.assertIsNone(listing.delisted_at)
        self.assertGreater(listing.days_on_market, 90)


class PriceDisplayTests(TestCase):
    def _display(self, price, source_id):
        return _make_listing(
            source_id=source_id,
            url=f"https://batdongsan.com.vn/{source_id}-pr1",
            price=price,
        ).price_display

    def test_exactly_one_billion_is_ty(self):
        self.assertEqual(self._display(1_000_000_000, "pd1"), "1 tỷ")

    def test_just_under_one_billion_is_trieu(self):
        self.assertEqual(self._display(999_000_000, "pd2"), "999 triệu")

    def test_two_decimals_kept(self):
        self.assertEqual(self._display(6_280_000_000, "pd3"), "6.28 tỷ")

    def test_trailing_zero_stripped(self):
        self.assertEqual(self._display(8_500_000_000, "pd4"), "8.5 tỷ")

    def test_null_price_is_none(self):
        self.assertIsNone(self._display(None, "pd5"))


class PriceHistorySeriesTests(TestCase):
    def _listing(self, *prices):
        listing = _make_listing()
        start = timezone.now() - timedelta(days=len(prices))
        # Inserted newest first, so the series must sort by observed_at itself.
        for days, price in reversed(list(enumerate(prices))):
            PriceHistory.objects.create(
                listing=listing, price=price, observed_at=start + timedelta(days=days),
            )
        return Listing.objects.get(pk=listing.pk)

    def test_drops_null_prices_and_collapses_equal_neighbours(self):
        listing = self._listing(8_000_000_000, None, 8_000_000_000, 7_680_000_000, 7_680_000_000)
        series = listing.price_history
        self.assertEqual([p["price"] for p in series], [8_000_000_000, 7_680_000_000])
        self.assertEqual([p["price_display"] for p in series], ["8 tỷ", "7.68 tỷ"])
        self.assertIsNone(series[0]["change"])
        self.assertEqual(series[1]["change"], Decimal("-0.04"))
        self.assertIs(listing.last_price_change, series[1])

    def test_switch_to_negotiable_and_back_is_no_change(self):
        listing = self._listing(8_000_000_000, None, 8_000_000_000)
        self.assertEqual(len(listing.price_history), 1)
        self.assertIsNone(listing.last_price_change)

    def test_zero_previous_price_has_no_change(self):
        listing = self._listing(0, 5_000_000_000)
        self.assertEqual(len(listing.price_history), 2)
        self.assertIsNone(listing.price_history[1]["change"])
        self.assertIsNone(listing.last_price_change)

    def test_no_priced_rows_is_empty(self):
        listing = self._listing(None)
        self.assertEqual(listing.price_history, [])
        self.assertIsNone(listing.last_price_change)



class EstimateGapTests(TestCase):
    def test_gap_is_wide_only_past_one_and_a_half_times_either_way(self):
        cases = [
            (4_250_000_000, 9_660_000_000, True),
            (9_660_000_000, 4_250_000_000, True),
            (8_000_000_000, 9_000_000_000, False),
            (6_000_000_000, 9_000_000_000, False),
            (9_000_000_000, 6_000_000_000, False),
            (6_000_000_000, 9_100_000_000, True),
            (9_100_000_000, 6_000_000_000, True),
        ]
        for price, predicted, wide in cases:
            with self.subTest(price=price, predicted=predicted):
                listing = Listing(price=Decimal(price), predicted_price=Decimal(predicted))
                self.assertIs(listing.estimate_gap_is_wide, wide)

    def test_gap_is_not_wide_when_a_price_is_null_or_zero(self):
        cases = [(None, 9), (9, None), (None, None), (0, 9), (9, 0), (0, 0)]
        for price, predicted in cases:
            with self.subTest(price=price, predicted=predicted):
                listing = Listing(
                    price=None if price is None else Decimal(price),
                    predicted_price=None if predicted is None else Decimal(predicted),
                )
                self.assertIs(listing.estimate_gap_is_wide, False)


class ScoringRunSchemaTests(TestCase):
    def test_scrape_run_status_counts_defaults_to_null(self):
        run = ScrapeRun.objects.create(
            source_site="alonhadat", started_at=timezone.now()
        )
        run.refresh_from_db()
        self.assertIsNone(run.status_counts)

    def test_scrape_run_status_counts_round_trips_a_dict(self):
        run = ScrapeRun.objects.create(
            source_site="alonhadat",
            started_at=timezone.now(),
            status_counts={"ldp_404": 2, "srp_bot_challenge": 1},
        )
        run.refresh_from_db()
        self.assertEqual(run.status_counts, {"ldp_404": 2, "srp_bot_challenge": 1})

    def test_scoring_run_counters_default_to_zero_and_metrics_to_null(self):
        run = ScoringRun.objects.create(started_at=timezone.now())
        run.refresh_from_db()
        self.assertEqual(
            (run.predicted, run.scored, run.flagged, run.n_compared, run.error_count),
            (0, 0, 0, 0, 0),
        )
        self.assertIsNone(run.finished_at)
        self.assertIsNone(run.mae_vnd)
        self.assertIsNone(run.median_ape)
        self.assertIsNone(run.model_fingerprint)
        self.assertIsNone(run.status_counts)

    def test_scoring_run_median_ape_keeps_four_decimal_places(self):
        run = ScoringRun.objects.create(
            started_at=timezone.now(), median_ape=Decimal("0.2287")
        )
        run.refresh_from_db()
        self.assertEqual(run.median_ape, Decimal("0.2287"))
