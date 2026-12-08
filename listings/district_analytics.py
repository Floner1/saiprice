"""Median asking price per m2 by district, for the daily snapshot and /districts/.

Read-only. Built on asking prices, never sale prices.
"""

import math
import statistics
from collections import defaultdict
from datetime import timedelta

from django.db.models import F, Q
from django.utils import timezone

from listings.ml.dataset import MAX_AREA_SQM, MAX_BEDROOMS
from listings.models import PUBLIC_SOURCES, Listing  # noqa: F401  views import it from here

# A run that ends on an srp_ code skips the delisting sweep, and recent runs
# all have, so is_active alone keeps listings that left the market weeks ago.
# Seen in the last FRESH_DAYS is the stand-in.
FRESH_DAYS = 30

# Below this many distinct rows, quartiles are a few numbers posing as a
# distribution. Same threshold as the office dashboard.
MIN_SUMMARY_N = 10

MARKET_SOURCES = ("alonhadat", "homedy")

# An apartment under this price per m2 is a monthly rent filed as a sale, a
# down-payment teaser, or a price typed without its decimal: on 2026-11-16 the
# cheapest of 1,696 rows after four such ones was 16.4 triệu, the median 57.4.
# Rows stay in the database and on the listing views; only the medians skip them.
# Apartments only: outer-district land and houses can sit under it for real.
APARTMENT_FLOOR_PER_SQM = 10_000_000


def district_stats(queryset, as_of):
    """One dict per (district, property_type) over the listings on the market.

    A repost with the same price, area and district counts in listing_count
    but only once in distinct_count and in every median, so a project posted
    fifty times at one price does not set its district's figure alone.
    """
    rows = (
        queryset.filter(
            is_active=True,
            listing_intent="sale",
            price__gt=0,
            area_sqm__gt=0,
            area_sqm__lte=MAX_AREA_SQM,
            last_seen_at__gte=as_of - timedelta(days=FRESH_DAYS),
        )
        .exclude(bedrooms__gt=MAX_BEDROOMS)
        .exclude(Q(district__isnull=True) | Q(district=""))
        .exclude(
            property_type="apartment",
            price__lt=F("area_sqm") * APARTMENT_FLOOR_PER_SQM,
        )
        .values_list("district", "property_type", "price", "area_sqm")
    )

    groups = defaultdict(list)
    for district, property_type, price, area in rows:
        groups[district, property_type].append((price, area))

    out = []
    for (district, property_type), listed in groups.items():
        pairs = set(listed)
        per_sqm = [float(price / area) for price, area in pairs]
        p25, _, p75 = (
            statistics.quantiles(per_sqm, n=4)
            if len(pairs) >= MIN_SUMMARY_N
            else (None, None, None)
        )
        out.append(
            {
                "district": district,
                "property_type": property_type,
                "listing_count": len(listed),
                "distinct_count": len(pairs),
                "median_price_per_sqm": statistics.median(per_sqm),
                "p25_price_per_sqm": p25,
                "p75_price_per_sqm": p75,
                "median_price": float(statistics.median(p for p, _ in pairs)),
            }
        )
    return out


def _million(vnd):
    return None if vnd is None else vnd / 1_000_000


def band(p25, median, p75, top):
    """Widths in % of the track: empty lead, p25 to median, median to p75.

    `span` (p25 to p75) and `median` (lead to the notch) place the labels.

    Width is the only inline style the templates allow, so the offset is an
    empty lead span. Each edge is rounded once and the widths are differences
    of edges, so the median notch never drifts. An edge past `top` stops at
    the track end. Whole numbers, so a decimal comma can't reach a style.
    """

    def edge(value):
        return min(round(value / top * 100), 100)

    a, m, b = edge(p25), edge(median), edge(p75)
    return {"lead": a, "low": m - a, "high": b - m, "span": b - a, "median": m}


def dashboard(as_of=None):
    """Apartment rows for /districts/, split by whether a median means anything.

    Villas are left out because their price per m2 is not comparable with an
    apartment's. A district under MIN_SUMMARY_N distinct rows goes to
    thin_districts and shows a count, never a figure.
    """
    rows = district_stats(
        Listing.objects.filter(
            source_site__in=MARKET_SOURCES, property_type="apartment"
        ),
        as_of or timezone.now(),
    )
    for row in rows:
        for key in ("median", "p25", "p75"):
            row[f"{key}_million"] = _million(row[f"{key}_price_per_sqm"])

    shown = sorted(
        (r for r in rows if r["distinct_count"] >= MIN_SUMMARY_N),
        key=lambda r: (-r["median_price_per_sqm"], r["district"]),
    )
    thin = sorted(
        (r for r in rows if r["distinct_count"] < MIN_SUMMARY_N),
        key=lambda r: (-r["distinct_count"], r["district"]),
    )
    # The axis follows the top median, not the top p75: one district's wide
    # upper quartile would otherwise squash every other band to the left.
    axis = math.ceil(shown[0]["median_million"] / 10) * 10 if shown else None
    for row in shown:
        row["bar"] = band(row["p25_million"], row["median_million"], row["p75_million"], axis)
        row["over_axis"] = row["p75_million"] > axis
    return {
        "districts": shown,
        "thin_districts": thin,
        "total": sum(r["distinct_count"] for r in rows),
        "axis_top": axis,
        "min_summary_n": MIN_SUMMARY_N,
        "fresh_days": FRESH_DAYS,
        "floor_million": APARTMENT_FLOOR_PER_SQM // 1_000_000,
    }
