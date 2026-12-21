import io
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone

from listings.management.commands import score_listings
from listings.models import Listing, PriceHistory, ScoringRun
from listings.tests.test_models import _make_listing as _make_any_listing


def _make_listing(**overrides):
    # score_listings scores PUBLIC_SOURCES only, so rows here default to a public source.
    return _make_any_listing(**{"source_site": "alonhadat", **overrides})


def _score():
    call_command("score_listings", stdout=io.StringIO())


class LowPhotosRuleTests(TestCase):
    def _scored_listing(self, source_id, **overrides):
        listing = _make_listing(
            source_id=source_id,
            url=f"https://batdongsan.com.vn/{source_id}-pr1",
            **overrides,
        )
        _score()
        listing.refresh_from_db()
        return listing

    def test_flags_listing_with_under_three_photos(self):
        listing = self._scored_listing("lp1", images=["a.jpg", "b.jpg"])
        self.assertTrue(listing.is_anomaly)
        self.assertEqual(
            listing.anomaly_reason,
            {"low_photos": {"triggered": True, "value": 2}},
        )

    def test_empty_gallery_is_zero_photos_and_flagged(self):
        listing = self._scored_listing("lp2", images=[])
        self.assertTrue(listing.is_anomaly)
        self.assertEqual(
            listing.anomaly_reason,
            {"low_photos": {"triggered": True, "value": 0}},
        )

    def test_three_photos_scored_but_not_flagged(self):
        listing = self._scored_listing("lp3", images=["a.jpg", "b.jpg", "c.jpg"])
        self.assertFalse(listing.is_anomaly)
        self.assertEqual(
            listing.anomaly_reason,
            {"low_photos": {"triggered": False, "value": 3}},
        )

    def test_null_images_left_untouched(self):
        listing = self._scored_listing("lp4", images=None)
        self.assertFalse(listing.is_anomaly)
        self.assertIsNone(listing.anomaly_reason)

    def test_inactive_listing_left_untouched(self):
        listing = self._scored_listing("lp5", images=["a.jpg"], is_active=False)
        self.assertFalse(listing.is_anomaly)
        self.assertIsNone(listing.anomaly_reason)

    def test_idempotent_rerun_leaves_state_unchanged(self):
        listing = self._scored_listing("lp6", images=["a.jpg"])
        _score()
        rerun = type(listing).objects.get(pk=listing.pk)
        self.assertTrue(rerun.is_anomaly)
        self.assertEqual(
            rerun.anomaly_reason,
            {"low_photos": {"triggered": True, "value": 1}},
        )

    def test_unflags_listing_that_gained_photos(self):
        listing = self._scored_listing("lp7", images=["a.jpg"])
        self.assertTrue(listing.is_anomaly)
        listing.images = ["a.jpg", "b.jpg", "c.jpg", "d.jpg"]
        listing.save(update_fields=["images"])
        _score()
        listing.refresh_from_db()
        self.assertFalse(listing.is_anomaly)
        self.assertEqual(
            listing.anomaly_reason,
            {"low_photos": {"triggered": False, "value": 4}},
        )

    def test_scoring_does_not_move_last_seen_at(self):
        listing = self._scored_listing("lp8", images=["a.jpg"])
        before = listing.last_seen_at
        _score()
        listing.refresh_from_db()
        self.assertEqual(listing.last_seen_at, before)


class StaleListingRuleTests(TestCase):
    """stale_listing: days_on_market > 30. images stays None in most cases
    so low_photos doesn't run and anomaly_reason isolates the rule under test."""

    def _scored_listing(self, source_id, **overrides):
        listing = _make_listing(
            source_id=source_id,
            url=f"https://batdongsan.com.vn/{source_id}-pr1",
            **overrides,
        )
        _score()
        listing.refresh_from_db()
        return listing

    def _posted(self, days_ago):
        return (timezone.now() - timedelta(days=days_ago)).date()

    def test_flags_listing_over_30_days(self):
        listing = self._scored_listing("sl1", posted_date=self._posted(45))
        self.assertTrue(listing.is_anomaly)
        self.assertEqual(
            listing.anomaly_reason,
            {"stale_listing": {"triggered": True, "value": 45}},
        )

    def test_recent_listing_scored_but_not_flagged(self):
        listing = self._scored_listing("sl2", posted_date=self._posted(10))
        self.assertFalse(listing.is_anomaly)
        self.assertEqual(
            listing.anomaly_reason,
            {"stale_listing": {"triggered": False, "value": 10}},
        )

    def test_exactly_30_days_not_flagged(self):
        listing = self._scored_listing("sl3", posted_date=self._posted(30))
        self.assertFalse(listing.is_anomaly)
        self.assertEqual(
            listing.anomaly_reason,
            {"stale_listing": {"triggered": False, "value": 30}},
        )

    def test_posted_date_null_falls_back_to_earliest_price_history(self):
        listing = _make_listing(
            source_id="sl4",
            url="https://batdongsan.com.vn/sl4-pr1",
            posted_date=None,
        )
        PriceHistory.objects.create(
            listing=listing,
            price=1000,
            observed_at=timezone.now() - timedelta(days=120),
        )
        _score()
        listing.refresh_from_db()
        self.assertTrue(listing.is_anomaly)
        self.assertEqual(
            listing.anomaly_reason,
            {"stale_listing": {"triggered": True, "value": 120}},
        )

    def test_no_posted_date_and_no_history_left_untouched(self):
        listing = self._scored_listing("sl5", posted_date=None)
        self.assertFalse(listing.is_anomaly)
        self.assertIsNone(listing.anomaly_reason)

    def test_combines_with_low_photos_into_two_key_dict(self):
        listing = self._scored_listing(
            "sl6",
            posted_date=self._posted(100),
            images=["a.jpg", "b.jpg", "c.jpg"],
        )
        self.assertTrue(listing.is_anomaly)
        self.assertEqual(
            listing.anomaly_reason,
            {
                "low_photos": {"triggered": False, "value": 3},
                "stale_listing": {"triggered": True, "value": 100},
            },
        )


class ImplausibleDataRuleTests(TestCase):
    """implausible_data: area_sqm over MAX_AREA_SQM or bedrooms over
    MAX_BEDROOMS. images and posted_date stay None so no other rule runs."""

    def _scored_listing(self, source_id, **overrides):
        listing = _make_listing(
            source_id=source_id,
            url=f"https://alonhadat.com.vn/{source_id}.html",
            **overrides,
        )
        _score()
        listing.refresh_from_db()
        return listing

    def test_area_over_cap_triggers(self):
        listing = self._scored_listing("id1", area_sqm=Decimal("900"))
        self.assertEqual(
            listing.anomaly_reason,
            {"implausible_data": {"triggered": True, "value": ["area_sqm"]}},
        )

    def test_bedrooms_over_cap_triggers(self):
        listing = self._scored_listing("id2", bedrooms=11)
        self.assertEqual(
            listing.anomaly_reason,
            {"implausible_data": {"triggered": True, "value": ["bedrooms"]}},
        )

    def test_values_at_the_caps_do_not_trigger(self):
        listing = self._scored_listing(
            "id3", area_sqm=Decimal("500"), bedrooms=10
        )
        self.assertFalse(listing.is_anomaly)
        self.assertEqual(
            listing.anomaly_reason,
            {"implausible_data": {"triggered": False, "value": []}},
        )

    def test_land_over_the_area_cap_does_not_trigger(self):
        # The cap separates an apartment from a whole building. A land plot
        # past 500 m2 is ordinary, not a sign the listing is wrong.
        listing = self._scored_listing(
            "id7", property_type="land", area_sqm=Decimal("900")
        )
        self.assertFalse(listing.is_anomaly)
        self.assertEqual(
            listing.anomaly_reason,
            {"implausible_data": {"triggered": False, "value": []}},
        )

    def test_land_still_checks_bedrooms(self):
        listing = self._scored_listing(
            "id8", property_type="land", area_sqm=Decimal("900"), bedrooms=11
        )
        self.assertEqual(
            listing.anomaly_reason,
            {"implausible_data": {"triggered": True, "value": ["bedrooms"]}},
        )

    def test_row_with_neither_field_gets_no_entry(self):
        listing = self._scored_listing("id4", images=["a.jpg"])
        self.assertNotIn("implausible_data", listing.anomaly_reason)

    def test_triggered_row_is_an_anomaly(self):
        listing = self._scored_listing("id5", area_sqm=Decimal("900"))
        self.assertTrue(listing.is_anomaly)

    def test_rerun_leaves_state_unchanged(self):
        listing = self._scored_listing("id6", area_sqm=Decimal("900"), bedrooms=11)
        _score()
        rerun = Listing.objects.get(pk=listing.pk)
        self.assertTrue(rerun.is_anomaly)
        self.assertEqual(
            rerun.anomaly_reason,
            {
                "implausible_data": {
                    "triggered": True,
                    "value": ["area_sqm", "bedrooms"],
                }
            },
        )


class AnomalyScoredAtTests(TestCase):
    """anomaly_scored_at dates anomaly_reason's stored values, so a reader can
    tell how far they have drifted from live fields like days_on_market."""

    def test_set_when_a_rule_runs(self):
        before = timezone.now()
        listing = _make_listing(
            source_id="ax1",
            url="https://batdongsan.com.vn/ax1-pr1",
            images=["a.jpg"],
        )
        _score()
        listing.refresh_from_db()
        self.assertIsNotNone(listing.anomaly_scored_at)
        self.assertGreaterEqual(listing.anomaly_scored_at, before)

    def test_left_null_when_no_rule_covers_the_listing(self):
        listing = _make_listing(
            source_id="ax2",
            url="https://batdongsan.com.vn/ax2-pr1",
            images=None,
            posted_date=None,
        )
        _score()
        listing.refresh_from_db()
        self.assertIsNone(listing.anomaly_reason)
        self.assertIsNone(listing.anomaly_scored_at)

    def test_advances_on_rerun(self):
        listing = _make_listing(
            source_id="ax3",
            url="https://batdongsan.com.vn/ax3-pr1",
            images=["a.jpg"],
        )
        _score()
        listing.refresh_from_db()
        first = listing.anomaly_scored_at
        _score()
        listing.refresh_from_db()
        self.assertGreater(listing.anomaly_scored_at, first)

    def test_anomaly_only_row_leaves_predicted_at_null(self):
        # predicted_at marks a run that actually produced a prediction. A
        # row the model skipped must not carry one just because rules ran.
        listing = _make_listing(
            source_id="ax4",
            url="https://batdongsan.com.vn/ax4-pr1",
            images=["a.jpg"],
        )
        _score()
        listing.refresh_from_db()
        self.assertIsNotNone(listing.anomaly_scored_at)
        self.assertIsNone(listing.predicted_at)
        self.assertIsNone(listing.predicted_price)


class PredictionTests(TestCase):
    """score_listings runs the committed model over the rows it can score.

    Population is forced by the model, not chosen: listing_age has no null
    fallback so a null posted_date reaches sklearn as NaN, and the fit was
    sale-only because rent prices are monthly (ml/dataset.py).
    """

    def _eligible(self, source_id, **overrides):
        defaults = dict(
            area_sqm=Decimal("80"),
            district="Quận 7",
            posted_date=(timezone.now() - timedelta(days=14)).date(),
        )
        defaults.update(overrides)
        return _make_listing(
            source_id=source_id,
            url=f"https://alonhadat.com.vn/{source_id}.html",
            **defaults,
        )

    def test_populates_predicted_price_and_predicted_at(self):
        before = timezone.now()
        listing = self._eligible("pr1")
        _score()
        listing.refresh_from_db()
        self.assertIsNotNone(listing.predicted_price)
        self.assertGreater(listing.predicted_price, 0)
        self.assertGreaterEqual(listing.predicted_at, before)

    def test_larger_area_predicts_higher_price(self):
        small = self._eligible("pr2", area_sqm=Decimal("60"))
        large = self._eligible("pr3", area_sqm=Decimal("150"))
        _score()
        small.refresh_from_db()
        large.refresh_from_db()
        self.assertGreater(large.predicted_price, small.predicted_price)

    def test_skips_listing_without_area(self):
        listing = self._eligible("pr4", area_sqm=None)
        _score()
        listing.refresh_from_db()
        self.assertIsNone(listing.predicted_price)
        self.assertIsNone(listing.predicted_at)

    def test_skips_listing_without_posted_date(self):
        listing = self._eligible("pr5", posted_date=None)
        _score()
        listing.refresh_from_db()
        self.assertIsNone(listing.predicted_price)
        self.assertIsNone(listing.predicted_at)

    def test_skips_rent_listing(self):
        listing = self._eligible("pr6", listing_intent="rent")
        _score()
        listing.refresh_from_db()
        self.assertIsNone(listing.predicted_price)
        self.assertIsNone(listing.predicted_at)

    def test_skips_inactive_listing(self):
        listing = self._eligible("pr7", is_active=False)
        _score()
        listing.refresh_from_db()
        self.assertIsNone(listing.predicted_price)
        self.assertIsNone(listing.predicted_at)

    def test_null_district_falls_back_instead_of_failing(self):
        # features.district_median_price fills an unknown district with the
        # train-wide median, so a null district is scoreable, not a skip.
        listing = self._eligible("pr8", district=None)
        _score()
        listing.refresh_from_db()
        self.assertIsNotNone(listing.predicted_price)

    def test_prediction_does_not_move_last_seen_at(self):
        listing = self._eligible("pr9")
        before = listing.last_seen_at
        _score()
        listing.refresh_from_db()
        self.assertEqual(listing.last_seen_at, before)

    def test_skips_listing_past_the_training_area_cap(self):
        # A random forest cannot extrapolate -- past dataset.MAX_AREA_SQM it
        # returns its top leaf, a confident number for a whole building.
        listing = self._eligible("pr10", area_sqm=Decimal("900"))
        _score()
        listing.refresh_from_db()
        self.assertIsNone(listing.predicted_price)
        self.assertIsNone(listing.predicted_at)

    def test_skips_listing_past_the_training_bedroom_cap(self):
        listing = self._eligible("pr11", bedrooms=40)
        _score()
        listing.refresh_from_db()
        self.assertIsNone(listing.predicted_price)
        self.assertIsNone(listing.predicted_at)

    def test_predicts_villa(self):
        listing = self._eligible("pr13", property_type="villa")
        _score()
        listing.refresh_from_db()
        self.assertIsNotNone(listing.predicted_price)

    def test_skips_types_the_model_was_not_fit_on(self):
        # The model only has a villa column, so a house or land row would be
        # priced as an apartment and pool into the price_gap percentile.
        for source_id, kind in (("pr14", "house"), ("pr15", "land")):
            with self.subTest(kind=kind):
                listing = self._eligible(source_id, property_type=kind)
                _score()
                listing.refresh_from_db()
                self.assertIsNone(listing.predicted_price)
                self.assertIsNone(listing.predicted_at)

    def test_clears_old_prediction_on_a_house(self):
        listing = self._eligible("pr16", property_type="house")
        Listing.objects.filter(pk=listing.pk).update(
            predicted_price=Decimal("5000000000"), predicted_at=timezone.now()
        )
        _score()
        listing.refresh_from_db()
        self.assertIsNone(listing.predicted_price)
        self.assertIsNone(listing.predicted_at)

    def test_clears_prediction_when_row_leaves_the_population(self):
        # predicted_price is current-state output, overwritten each run.
        # A row that drops out must not keep the last run's number forever.
        listing = self._eligible("pr12")
        _score()
        listing.refresh_from_db()
        self.assertIsNotNone(listing.predicted_price)
        listing.area_sqm = Decimal("900")
        listing.save(update_fields=["area_sqm"])
        _score()
        listing.refresh_from_db()
        self.assertIsNone(listing.predicted_price)
        self.assertIsNone(listing.predicted_at)


class ScoringRunTests(TestCase):
    def test_a_run_row_is_written_with_finished_at_set(self):
        _make_listing(
            source_id="sr1", url="https://alonhadat.com.vn/sr1.html", images=["a.jpg"]
        )
        _score()
        run = ScoringRun.objects.latest("id")
        self.assertIsNotNone(run.finished_at)
        self.assertEqual(run.scored, 1)

    def test_model_fingerprint_is_recorded(self):
        _make_listing(
            source_id="sr2", url="https://alonhadat.com.vn/sr2.html", images=["a.jpg"]
        )
        _score()
        run = ScoringRun.objects.latest("id")
        self.assertIsNotNone(run.model_fingerprint)
        self.assertEqual(len(run.model_fingerprint), 12)

    def test_empty_accuracy_population_stores_null_metrics(self):
        _make_listing(
            source_id="sr3", url="https://alonhadat.com.vn/sr3.html",
            images=["a.jpg"], price=None,
        )
        _score()
        run = ScoringRun.objects.latest("id")
        self.assertEqual(run.n_compared, 0)
        self.assertIsNone(run.median_ape)
        self.assertIsNone(run.mae_vnd)

    def test_no_failures_stores_null_status_counts(self):
        _make_listing(
            source_id="sr4", url="https://alonhadat.com.vn/sr4.html", images=["a.jpg"]
        )
        _score()
        run = ScoringRun.objects.latest("id")
        self.assertIsNone(run.status_counts)
        self.assertEqual(run.error_count, 0)


class ScoringFailureTests(TestCase):
    def _scorable(self, source_id):
        return _make_listing(
            source_id=source_id,
            url=f"https://alonhadat.com.vn/{source_id}.html",
            images=["a.jpg"],
            area_sqm=Decimal("70"),
            posted_date=timezone.localdate(),
        )

    def test_model_load_failure_is_counted_and_does_not_kill_the_command(self):
        self._scorable("mf1")
        with patch.object(score_listings, "load", side_effect=OSError("no model.pkl")):
            _score()
        run = ScoringRun.objects.latest("id")
        self.assertEqual(run.status_counts, {"model_load_failed": 1})
        self.assertEqual(run.error_count, 1)

    def test_anomaly_rules_still_run_when_the_model_fails(self):
        # This is the point of the change: low_photos and stale_listing do not
        # need the model, and used to die with it.
        listing = self._scorable("mf2")
        with patch.object(score_listings, "load", side_effect=OSError("no model.pkl")):
            _score()
        listing.refresh_from_db()
        self.assertTrue(listing.is_anomaly)
        self.assertEqual(
            listing.anomaly_reason["low_photos"], {"triggered": True, "value": 1}
        )

    def test_inference_failure_is_counted_separately_from_load_failure(self):
        self._scorable("mf3")
        with patch.object(score_listings, "predict", side_effect=ValueError("nan")):
            _score()
        run = ScoringRun.objects.latest("id")
        self.assertEqual(run.status_counts, {"inference_failed": 1})

    def test_a_row_that_fails_to_save_is_counted_and_the_run_continues(self):
        _make_listing(
            source_id="mf4", url="https://alonhadat.com.vn/mf4.html", images=["a.jpg"]
        )
        good = _make_listing(
            source_id="mf5", url="https://alonhadat.com.vn/mf5.html",
            images=["a.jpg", "b.jpg", "c.jpg"],
        )
        original = Listing.save
        calls = {"n": 0}

        def flaky(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise DatabaseError("write failed")
            return original(self, *args, **kwargs)

        # assertLogs keeps the expected "listing_save_failed" error out of the
        # suite's console output, where it reads like a live incident
        with patch.object(Listing, "save", flaky):
            with self.assertLogs(
                "listings.management.commands.score_listings", level="ERROR"
            ):
                _score()
        run = ScoringRun.objects.latest("id")
        self.assertEqual(run.status_counts, {"listing_save_failed": 1})
        good.refresh_from_db()
        self.assertIsNotNone(good.anomaly_scored_at)


class ModelFailureDoesNotWipePredictionsTests(TestCase):
    """A caught model failure must degrade, not destroy.

    The null-out branch exists for a row that left the model's population; it
    cannot tell that from "the model never ran", and an empty predictions dict
    looks identical to both.
    """

    def test_load_failure_leaves_existing_predictions_intact(self):
        # area_sqm + posted_date are required for the row to reach the model at
        # all; without them _predictions returns early and load() never runs.
        listing = _make_listing(
            source_id="mw1", url="https://alonhadat.com.vn/mw1.html",
            images=["a.jpg"], area_sqm=Decimal("70"),
            posted_date=timezone.localdate(),
            predicted_price=Decimal("3720083477"),
        )
        with patch.object(score_listings, "load", side_effect=OSError("no model.pkl")):
            _score()
        listing.refresh_from_db()
        self.assertEqual(listing.predicted_price, Decimal("3720083477"))

    def test_inference_failure_leaves_existing_predictions_intact(self):
        listing = _make_listing(
            source_id="mw2", url="https://alonhadat.com.vn/mw2.html",
            images=["a.jpg"], area_sqm=Decimal("70"),
            posted_date=timezone.localdate(),
            predicted_price=Decimal("3720083477"),
        )
        with patch.object(score_listings, "predict", side_effect=ValueError("nan")):
            _score()
        listing.refresh_from_db()
        self.assertEqual(listing.predicted_price, Decimal("3720083477"))

    def test_a_healthy_run_still_clears_a_row_that_left_the_population(self):
        # The null-out branch must keep working when the model did run.
        listing = _make_listing(
            source_id="mw3", url="https://alonhadat.com.vn/mw3.html",
            images=["a.jpg"], posted_date=None,
            predicted_price=Decimal("3720083477"),
        )
        _score()
        listing.refresh_from_db()
        self.assertIsNone(listing.predicted_price)
        self.assertIsNone(listing.predicted_at)


class PriceGapRuleTests(TestCase):
    """price_gap: flag the top 5% of (predicted - price) / price."""

    def _population(self, n, gap_on_last=1.0):
        """n priced listings; the last one is `gap_on_last` above its price."""
        listings = [
            _make_listing(
                source_id=f"pg{i}",
                url=f"https://alonhadat.com.vn/pg{i}.html",
                price=Decimal("4000000000"),
            )
            for i in range(n)
        ]
        predictions = {
            listing.pk: Decimal("4000000000") for listing in listings[:-1]
        }
        predictions[listings[-1].pk] = Decimal(
            round(4_000_000_000 * (1 + gap_on_last))
        )
        return listings, predictions

    def _score_with(self, predictions):
        with patch.object(
            score_listings, "_predictions", side_effect=lambda statuses: predictions
        ):
            _score()

    def test_flags_only_the_top_five_percent(self):
        listings, predictions = self._population(20)
        self._score_with(predictions)
        flagged = list(Listing.objects.filter(is_anomaly=True))
        self.assertEqual([listing.pk for listing in flagged], [listings[-1].pk])
        self.assertEqual(
            flagged[0].anomaly_reason,
            {
                "price_gap": {"triggered": True, "value": 1.0},
                "price_premium": {"triggered": False, "value": -0.5},
            },
        )

    def test_ordinary_listing_is_scored_but_not_triggered(self):
        listings, predictions = self._population(20)
        self._score_with(predictions)
        ordinary = Listing.objects.get(pk=listings[0].pk)
        self.assertFalse(ordinary.is_anomaly)
        self.assertEqual(
            ordinary.anomaly_reason,
            {
                "price_gap": {"triggered": False, "value": 0.0},
                "price_premium": {"triggered": False, "value": 0.0},
            },
        )

    def test_flags_the_bottom_five_percent_as_price_premium(self):
        # Estimate is half the asking price: the asking price sits 100% above it.
        listings, predictions = self._population(20, gap_on_last=-0.5)
        self._score_with(predictions)
        high = Listing.objects.get(pk=listings[-1].pk)
        self.assertTrue(high.is_anomaly)
        self.assertEqual(
            high.anomaly_reason["price_premium"], {"triggered": True, "value": 1.0}
        )
        self.assertFalse(high.anomaly_reason["price_gap"]["triggered"])
        for ordinary in Listing.objects.exclude(pk=high.pk):
            self.assertFalse(ordinary.anomaly_reason["price_premium"]["triggered"])

    def test_no_listing_is_both_below_and_above_the_estimate(self):
        listings, predictions = self._population(40, gap_on_last=1.0)
        predictions[listings[0].pk] = Decimal("2000000000")
        self._score_with(predictions)
        for listing in Listing.objects.all():
            reason = listing.anomaly_reason
            self.assertFalse(
                reason["price_gap"]["triggered"] and reason["price_premium"]["triggered"]
            )
        self.assertTrue(
            Listing.objects.get(pk=listings[0].pk).anomaly_reason["price_premium"]["triggered"]
        )

    def test_rule_sits_out_a_population_under_the_minimum(self):
        # 19 rows: too thin for a percentile, so no price_gap key is written
        # at all -- the partial-dict convention, not a faked triggered:false.
        listings, predictions = self._population(19)
        self._score_with(predictions)
        for listing in Listing.objects.all():
            self.assertIsNone(listing.anomaly_reason)
            self.assertFalse(listing.is_anomaly)

    def test_negotiable_listing_gets_no_price_gap_key(self):
        # A null price has nothing to compare a prediction against.
        listings, predictions = self._population(20)
        negotiable = _make_listing(
            source_id="pgnull",
            url="https://alonhadat.com.vn/pgnull.html",
            price=None,
            images=["a.jpg", "b.jpg"],
        )
        predictions[negotiable.pk] = Decimal("9000000000")
        self._score_with(predictions)
        negotiable.refresh_from_db()
        self.assertEqual(
            negotiable.anomaly_reason,
            {"low_photos": {"triggered": True, "value": 2}},
        )

    def test_model_failure_sits_the_rule_out_without_touching_the_others(self):
        listing = _make_listing(
            source_id="pgfail",
            url="https://alonhadat.com.vn/pgfail.html",
            price=Decimal("4000000000"),
            images=["a.jpg"],
        )
        with patch.object(score_listings, "load", side_effect=OSError("no pickle")):
            self._score_with({})
        listing.refresh_from_db()
        self.assertEqual(
            listing.anomaly_reason,
            {"low_photos": {"triggered": True, "value": 1}},
        )

    def test_ratios_exclude_null_and_zero_prices(self):
        priced = _make_listing(
            source_id="pgr1", url="https://alonhadat.com.vn/pgr1.html",
            price=Decimal("2000000000"),
        )
        negotiable = _make_listing(
            source_id="pgr2", url="https://alonhadat.com.vn/pgr2.html", price=None,
        )
        free = _make_listing(
            source_id="pgr3", url="https://alonhadat.com.vn/pgr3.html",
            price=Decimal("0"),
        )
        predictions = {
            priced.pk: Decimal("3000000000"),
            negotiable.pk: Decimal("3000000000"),
            free.pk: Decimal("3000000000"),
        }
        self.assertEqual(
            score_listings._price_gap_ratios(predictions), {priced.pk: 0.5}
        )

    def test_threshold_is_none_under_the_minimum_sample(self):
        thin = {i: 0.1 for i in range(score_listings.PRICE_GAP_MIN_SAMPLE - 1)}
        self.assertIsNone(score_listings._price_gap_threshold(thin))
        self.assertIsNotNone(
            score_listings._price_gap_threshold({**thin, 99: 0.1})
        )
        self.assertIsNone(score_listings._price_premium_threshold(thin))
        self.assertIsNotNone(
            score_listings._price_premium_threshold({**thin, 99: 0.1})
        )


class PublicSourcesScoringTests(TestCase):
    """Only PUBLIC_SOURCES rows are scored. A homedy or batdongsan row never
    delists, so it must not move the price_gap cutoff or /health/."""

    def setUp(self):
        posted = (timezone.now() - timedelta(days=14)).date()
        same = dict(
            listing_intent="sale", area_sqm=Decimal("80"), district="Quận 7",
            posted_date=posted, price=Decimal("5000000000"), images=["a.jpg"],
        )
        self.alon = _make_listing(
            source_site="alonhadat", source_id="ps1", url="https://alonhadat.com.vn/ps1.html", **same,
        )
        self.hidden = [
            _make_listing(source_site="homedy", source_id="ps2", url="https://homedy.com/ps2-es2", **same),
            _make_listing(source_site="batdongsan", source_id="ps3", url="https://batdongsan.com.vn/ps3-pr3", **same),
        ]

    def test_hidden_sources_get_no_prediction_and_no_anomaly_write(self):
        _score()
        self.alon.refresh_from_db()
        self.assertIsNotNone(self.alon.predicted_price)
        self.assertIsNotNone(self.alon.anomaly_reason)
        for listing in self.hidden:
            with self.subTest(source=listing.source_site):
                listing.refresh_from_db()
                self.assertIsNone(listing.predicted_price)
                self.assertIsNone(listing.predicted_at)
                self.assertIsNone(listing.anomaly_reason)
                self.assertIsNone(listing.anomaly_scored_at)
                self.assertFalse(listing.is_anomaly)

    def test_run_counts_only_public_rows(self):
        _score()
        run = ScoringRun.objects.latest("id")
        self.assertEqual(run.predicted, 1)
        self.assertEqual(run.scored, 1)

    def test_price_gap_pool_holds_only_public_rows(self):
        ratios = score_listings._price_gap_ratios(
            {self.alon.pk: Decimal("6000000000"),
             **{listing.pk: Decimal("60000000000") for listing in self.hidden}}
        )
        self.assertEqual(set(ratios), {self.alon.pk})

    def test_accuracy_query_holds_only_public_rows(self):
        # A hidden row keeps whatever prediction an earlier run left on it.
        for listing in self.hidden:
            listing.predicted_price = Decimal("1000000000")
            listing.save(update_fields=["predicted_price"])
        _score()
        self.assertEqual(ScoringRun.objects.latest("id").n_compared, 1)
