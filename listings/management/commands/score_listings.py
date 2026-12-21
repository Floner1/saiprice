import hashlib
import logging
from decimal import Decimal

import numpy as np
import pandas as pd
from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from listings.analytics import accuracy_metrics
from listings.ml.dataset import MAX_AREA_SQM, MAX_BEDROOMS
from listings.ml.predict import MODEL_PATH, load, predict
from listings.models import PUBLIC_SOURCES, Listing, ScoringRun

logger = logging.getLogger(__name__)

LOW_PHOTOS_THRESHOLD = 3
STALE_LISTING_THRESHOLD_DAYS = 30
PRICE_GAP_PERCENTILE = 95
# Under this many priced+predicted rows a percentile is noise, so the rule
# sits out the run. The other three rules still run -- each scopes its own
# population, and none of them needs the model.
PRICE_GAP_MIN_SAMPLE = 20
# The model has a villa column and treats everything else as an apartment, so
# a house or land row would get an apartment's price and pool into the
# price_gap percentile. Add a type here only after a retrain that knows it.
PREDICTED_TYPES = ("apartment", "villa")


def record(statuses, code):
    statuses[code] = statuses.get(code, 0) + 1
    logger.error(f"score_listings: {code}")


def model_fingerprint():
    """First 12 hex of sha256(model.pkl), so a retrain is visible on the chart.

    None rather than a raise if the file is unreadable -- the same run already
    records model_load_failed, and a missing fingerprint must not be a second
    way for scoring to die.
    """
    try:
        return hashlib.sha256(MODEL_PATH.read_bytes()).hexdigest()[:12]
    except OSError:
        return None


def _predictions(statuses):
    """{listing id: predicted whole VND} for the rows the model can score.

    The filters are the model's requirements, not a policy choice.
    `features.listing_age` has no null fallback, so a null posted_date reaches
    sklearn as NaN and raises; the fit is sale-only because rent prices are
    monthly totals (ml/dataset.py). A null district needs no filter --
    `district_median_price` falls back to the train-wide median.

    The two domain caps are imported from `dataset`, not restated, so scoring
    can never outgrow the set the model was fit on. Past them a random forest
    does not extrapolate, it returns its top leaf: measured on live data, a
    19,884 m2 / 100-bedroom building listed at 999 ty scored 31.2 ty, and 39 of
    802 rows were in that state. Null is the honest answer for those.
    """
    rows = list(
        Listing.objects.filter(
            is_active=True,
            source_site__in=PUBLIC_SOURCES,
            listing_intent="sale",
            property_type__in=PREDICTED_TYPES,
            area_sqm__gt=0,
            posted_date__isnull=False,
        )
        .exclude(Q(area_sqm__gt=MAX_AREA_SQM) | Q(bedrooms__gt=MAX_BEDROOMS))
        .values("id", "district", "property_type", "area_sqm", "posted_date")
    )
    # Also keeps an empty run from loading the 7.5 MB pickle for nothing.
    if not rows:
        return {}
    # load() is called explicitly, before predict() calls it internally, purely
    # so a missing/corrupt pickle is distinguishable from a bad input row. It
    # is @cache'd, so the second call inside predict() is free.
    try:
        load()
    except Exception:
        record(statuses, "model_load_failed")
        return {}
    frame = pd.DataFrame(rows)
    # area_sqm arrives as Decimal, which makes the column object-dtyped;
    # sklearn rejects that.
    frame["area_sqm"] = frame["area_sqm"].astype(float)
    try:
        values = predict(frame)
    except Exception:
        # A model failure must not take down low_photos, stale_listing or
        # implausible_data, none of which needs the model. Empty dict, run continues.
        record(statuses, "inference_failed")
        return {}
    return {
        row_id: Decimal(float(value)).quantize(Decimal("1"))
        for row_id, value in zip(frame["id"], values)
    }


def _price_gap_ratios(predictions):
    """{listing id: (predicted - price) / price} for rows carrying both.

    This rule covers only listings with `price` and `predicted_price` both
    populated. `price__gt=0` is that filter and the guard on the division:
    a "Thỏa thuận" listing has nothing to compare a prediction against.
    """
    prices = Listing.objects.filter(
        id__in=[int(pk) for pk in predictions],
        source_site__in=PUBLIC_SOURCES,
        price__gt=0,
    ).values_list("id", "price")
    return {pk: float((predictions[pk] - price) / price) for pk, price in prices}


def _price_gap_threshold(ratios):
    """The top-PRICE_GAP_PERCENTILE cutoff for this run, or None if too thin.

    Recomputed every run rather than fixed: the point is the listings
    most underpriced relative to the model, which is a moving target as the
    model's own accuracy changes. A fixed percentage would encode an accuracy
    figure nobody has measured.
    """
    if len(ratios) < PRICE_GAP_MIN_SAMPLE:
        return None
    return float(np.percentile(list(ratios.values()), PRICE_GAP_PERCENTILE))


def _price_premium_threshold(ratios):
    """The bottom cutoff of the same ratio, or None if too thin.

    Mirror of _price_gap_threshold: the listings asking the most above the
    model. The rule compares strictly below it, so a population where most
    rows tie at the cutoff does not flag all of them.
    """
    if len(ratios) < PRICE_GAP_MIN_SAMPLE:
        return None
    return float(np.percentile(list(ratios.values()), 100 - PRICE_GAP_PERCENTILE))


class Command(BaseCommand):
    help = (
        "Score active listings: ML predicted_price plus the anomaly rules -- "
        "price_gap, price_premium, low_photos, stale_listing and implausible_data."
    )

    def handle(self, *args, **options):
        # One timestamp for the whole run, so every row it touches agrees.
        now = timezone.now()
        run = ScoringRun.objects.create(
            started_at=now, model_fingerprint=model_fingerprint()
        )
        statuses = {}
        scored = flagged = 0
        try:
            predictions = _predictions(statuses)
            # An empty dict means either "no row qualified" or "the model
            # failed". Only the first justifies clearing stored predictions:
            # nulling the whole table because model.pkl was unreadable would do
            # more damage than the crash this handler replaced.
            model_ran = not statuses.keys() & {"model_load_failed", "inference_failed"}
            # Both are empty when the model failed or priced nothing, which
            # leaves gap_threshold None and sits the rule out -- the same path
            # as a genuinely too-thin population, and the right one: a run with
            # no predictions has nothing to measure a gap against.
            gap_ratios = _price_gap_ratios(predictions)
            gap_threshold = _price_gap_threshold(gap_ratios)
            premium_threshold = _price_premium_threshold(gap_ratios)
            # Each rule scopes its own population from is_active=True.
            # anomaly_reason holds one key per rule that ran; a listing no rule
            # covers is left untouched, not written with an empty dict.
            for listing in Listing.objects.filter(
                is_active=True, source_site__in=PUBLIC_SOURCES
            ):
                # update_fields is built per row, never a fixed list: a scoring
                # write must not touch last_seen_at, and it must not stamp
                # predicted_at on a row the model didn't actually price.
                fields = []
                if listing.pk in predictions:
                    listing.predicted_price = predictions[listing.pk]
                    listing.predicted_at = now
                    fields += ["predicted_price", "predicted_at"]
                elif model_ran and listing.predicted_price is not None:
                    # predicted_price is current-state output. A row that
                    # left the population (area re-parsed past the cap,
                    # posted_date nulled by a markup change) must not keep the
                    # last run's number as though the model still stands behind it.
                    listing.predicted_price = listing.predicted_at = None
                    fields += ["predicted_price", "predicted_at"]

                reason = {}
                if gap_threshold is not None and listing.pk in gap_ratios:
                    gap = gap_ratios[listing.pk]
                    reason["price_gap"] = {
                        "triggered": gap >= gap_threshold,
                        "value": round(gap, 4),
                    }
                    # Stored as how far the asking price sits above the
                    # estimate (price / predicted - 1), the reading a person
                    # expects, not the gap's own negative tail.
                    reason["price_premium"] = {
                        "triggered": gap < premium_threshold,
                        "value": round(1 / (1 + gap) - 1, 4),
                    }
                # images IS NULL means the LDP was never visited
                # (scrape_listings), not zero photos -- low_photos skips those.
                if listing.images is not None:
                    count = len(listing.images)
                    reason["low_photos"] = {
                        "triggered": count < LOW_PHOTOS_THRESHOLD,
                        "value": count,
                    }
                days = listing.days_on_market
                if days is not None:
                    reason["stale_listing"] = {
                        "triggered": days > STALE_LISTING_THRESHOLD_DAYS,
                        "value": days,
                    }
                # The area cap tells an apartment from a whole building. Land
                # plots past it are ordinary, so land checks bedrooms only.
                area = None if listing.property_type == "land" else listing.area_sqm
                if listing.area_sqm is not None or listing.bedrooms is not None:
                    tripped = [
                        name
                        for name, value, cap in (
                            ("area_sqm", area, MAX_AREA_SQM),
                            ("bedrooms", listing.bedrooms, MAX_BEDROOMS),
                        )
                        if value is not None and value > cap
                    ]
                    reason["implausible_data"] = {
                        "triggered": bool(tripped),
                        "value": tripped,
                    }
                if reason:
                    listing.is_anomaly = any(
                        rule["triggered"] for rule in reason.values()
                    )
                    listing.anomaly_reason = reason
                    listing.anomaly_scored_at = now
                    fields += ["is_anomaly", "anomaly_reason", "anomaly_scored_at"]

                if fields:
                    try:
                        listing.save(update_fields=fields)
                    except Exception as exc:
                        # One unwritable row must not abandon the rest of the
                        # table half-scored.
                        self.stderr.write(
                            f"save failed for listing {listing.pk}: {exc}"
                        )
                        record(statuses, "listing_save_failed")
                        continue
                    # counted after the write, so a row that failed to save is
                    # not reported as scored
                    if reason:
                        scored += 1
                        flagged += listing.is_anomaly

            run.predicted = len(predictions)
            run.scored = scored
            run.flagged = flagged
            run.mae_vnd, run.median_ape, run.n_compared = accuracy_metrics(
                Listing.objects.filter(
                    is_active=True,
                    source_site__in=PUBLIC_SOURCES,
                    listing_intent="sale",
                    predicted_price__isnull=False,
                    price__isnull=False,
                ).values_list("predicted_price", "price")
            )
        except BaseException:
            record(statuses, "run_aborted")
            raise
        finally:
            run.finished_at = timezone.now()
            run.status_counts = statuses or None
            run.error_count = sum(statuses.values())
            run.save()
        self.stdout.write(
            f"predicted={run.predicted} scored={run.scored} flagged={run.flagged} "
            f"compared={run.n_compared} median_ape={run.median_ape} "
            f"status={run.status_counts or '{}'}"
        )
