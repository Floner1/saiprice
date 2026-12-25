"""Median asking price per m2 by district, for the daily snapshot and /districts/.

Read-only. Built on asking prices, never sale prices.
"""

import math
import statistics
import textwrap
from collections import defaultdict
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from django.db.models import F, Max, OuterRef, Q, Subquery
from django.utils import timezone

from listings.ml.dataset import MAX_AREA_SQM, MAX_BEDROOMS
from listings.models import PUBLIC_SOURCES, Listing, PriceHistory, ScrapeRun  # noqa: F401  views import PUBLIC_SOURCES from here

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


def _for_sale(queryset):
    """Sale listings with a district and an area a median can use."""
    return (
        queryset.filter(listing_intent="sale", area_sqm__gt=0, area_sqm__lte=MAX_AREA_SQM)
        .exclude(bedrooms__gt=MAX_BEDROOMS)
        .exclude(Q(district__isnull=True) | Q(district=""))
    )


def district_stats(queryset, as_of):
    """One dict per (district, property_type) over the listings on the market.

    A repost with the same price, area and district counts in listing_count
    but only once in distinct_count and in every median, so a project posted
    fifty times at one price does not set its district's figure alone.
    """
    rows = (
        _for_sale(queryset)
        .filter(
            is_active=True,
            price__gt=0,
            last_seen_at__gte=as_of - timedelta(days=FRESH_DAYS),
        )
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
    apartments = Listing.objects.filter(
        source_site__in=MARKET_SOURCES, property_type="apartment"
    )
    rows = district_stats(apartments, as_of or timezone.now())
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
        "latest_seen": apartments.aggregate(at=Max("last_seen_at"))["at"],
        "floor_million": APARTMENT_FLOOR_PER_SQM // 1_000_000,
    }


HCM = ZoneInfo("Asia/Ho_Chi_Minh")
# A district line needs this many visible weeks, or the page says it has too
# little data.
MIN_VISIBLE_WEEKS = 4
CHALLENGE_CODES = ("srp_bot_challenge", "ldp_bot_challenge")
FEW_LISTINGS = f"fewer than {MIN_SUMMARY_N} listings"
CRAWL_GAPS = "crawl gaps that week"
ALL_DISTRICTS = "All districts"
FILLED_DOT = "Filled dot: a normal week, with no crawl gap just before it."
HOLLOW_DOT = "Hollow dot: the first week after a crawl gap. It includes listings first seen in the gap."


def _week_of(moment):
    day = moment.astimezone(HCM).date()
    return day - timedelta(days=day.weekday())


def good_days(source, property_type):
    """Ho Chi Minh City dates with a finished run of this type that was not walled.

    A run with no types crawled every root, so it counts for any type.

    The half-of-prior test is the delisting sweep's; the zero test is there
    because two walled runs in a row pass it (0 >= 0 / 2).
    """
    good, prior = set(), None
    runs = ScrapeRun.objects.filter(
        Q(types__isnull=True) | Q(types__contains=property_type),
        source_site=source,
        finished_at__isnull=False,
    )
    for run in runs.order_by("finished_at"):
        codes = run.status_counts or {}
        if (
            run.listings_seen > 0
            and (prior is None or run.listings_seen * 2 >= prior)
            and not any(codes.get(code) for code in CHALLENGE_CODES)
        ):
            good.add(run.started_at.astimezone(HCM).date())
        prior = run.listings_seen
    return good


def weekly_trend(source, property_type, as_of=None):
    """Weekly median asking price per m2 by district, for one source and type.

    A listing counts once, in the Monday-start week of its first PriceHistory
    row, at that row's price per m2. Leading weeks are dropped while the first
    crawl's backlog still swamps them: the first week with listings, then each
    next one above twice the median weekly count. Only complete weeks show.
    Hidden points keep their count and carry the reason instead of a median.
    """
    first = PriceHistory.objects.filter(listing=OuterRef("pk")).order_by("observed_at", "pk")
    rows = (
        _for_sale(Listing.objects.filter(source_site=source, property_type=property_type))
        .annotate(
            first_seen=Subquery(first.values("observed_at")[:1]),
            first_price=Subquery(first.values("price")[:1]),
            first_per_sqm=Subquery(first.values("price_per_sqm")[:1]),
        )
        .filter(first_per_sqm__gt=0)
    )
    if property_type == "apartment":
        rows = rows.filter(first_per_sqm__gte=APARTMENT_FLOOR_PER_SQM)

    groups = defaultdict(lambda: defaultdict(dict))
    for district, seen, price, area, per_sqm in rows.values_list(
        "district", "first_seen", "first_price", "area_sqm", "first_per_sqm"
    ):
        groups[district][_week_of(seen)][price, area] = per_sqm
    citywide = defaultdict(list)
    for by_week in groups.values():
        for week, pairs in by_week.items():
            citywide[week].extend(pairs.values())

    per_week = {week: len(values) for week, values in citywide.items()}
    listed = sorted(per_week)
    cap = 2 * statistics.median(per_week.values()) if listed else 0
    start = 1
    while start < len(listed) and per_week[listed[start]] > cap:
        start += 1
    if start >= len(listed):
        return {"weeks": [], "citywide": None, "districts": []}

    end = _week_of(as_of or timezone.now())
    weeks = [listed[start] + timedelta(weeks=k) for k in range((end - listed[start]).days // 7)]
    good = good_days(source, property_type)
    gaps = {w for w in weeks if 2 * sum(w + timedelta(days=k) in good for k in range(7)) < 7}

    def series(name, by_week):
        points = []
        for week in weeks:
            per_sqm = [float(v) / 1_000_000 for v in by_week.get(week, ())]
            hidden = CRAWL_GAPS if week in gaps else FEW_LISTINGS if len(per_sqm) < MIN_SUMMARY_N else None
            # The middle quartile cut is the median.
            p25, median, p75 = (None, None, None) if hidden else statistics.quantiles(per_sqm, n=4)
            points.append({
                "week": week, "count": len(per_sqm), "median": median, "p25": p25, "p75": p75,
                "hidden": hidden, "after_gap": week - timedelta(weeks=1) in gaps,
            })
        visible = sum(p["hidden"] is None for p in points)
        return {"district": name, "points": points, "visible": visible}

    districts = [
        series(d, {w: pairs.values() for w, pairs in by_week.items()})
        for d, by_week in groups.items()
        if any(w in by_week for w in weeks)
    ]
    districts.sort(key=lambda d: (-d["visible"], d["district"]))
    return {"weeks": weeks, "citywide": series(ALL_DISTRICTS, citywide), "districts": districts}


def _half_up(value, step="0.1"):
    """Rounded half up, the way the table's floatformat rounds."""
    return str(Decimal(str(value)).quantize(Decimal(step), ROUND_HALF_UP))


def _tip(label, dot, text, width):
    """The hover card for one point: its numbers, then what its marker means.

    SVG text does not wrap, so lines are wrapped here by a character budget
    from the font size, and the card is sized to the longest line.
    """
    char_w, line_h, pad = text * 0.56, round(text * 1.4), 8
    chars = int((min(width, 300) - 2 * pad) / char_w)
    rows = [(label, "title")]
    rows += [(f"Week of {dot['week']:%d/%m/%Y}", "body")]
    rows += [(f"Median {_half_up(dot['median'])} triệu/m², {dot['count']} listings", "body")]
    rows += [(f"Middle half {_half_up(dot['p25'], '1')} to {_half_up(dot['p75'], '1')}", "body")]
    rows += [(t, "note") for t in textwrap.wrap(HOLLOW_DOT if dot["after_gap"] else FILLED_DOT, chars)]
    w = round(max(len(t) for t, _ in rows) * char_w + 2 * pad)
    h = len(rows) * line_h + 2 * pad - (line_h - text)
    x = min(max(dot["x"] - w // 2, 0), width - w)
    y = dot["y"] - h - 10 if dot["y"] - h - 10 >= 0 else dot["y"] + 10
    return {
        "x": x, "y": y, "w": w, "h": h,
        "lines": [
            {"text": t, "kind": kind, "x": x + pad, "y": y + pad + text + k * line_h}
            for k, (t, kind) in enumerate(rows)
        ],
    }


def trend_chart(weeks, lines, width, height, right, text):
    """SVG geometry for the weekly trend: one path per line, broken at hidden weeks.

    `bridge` joins the points on either side of hidden weeks, drawn fainter
    than the line, so a sparse district still reads as one trend.

    `right` is the margin kept for the end labels, `text` the font size in
    chart units, for sizing the hover cards. Coordinates are whole
    numbers, so a decimal comma from the locale can never reach an attribute.
    """
    left, top, bottom = 36, 28, 48
    medians = [p["median"] for line in lines for p in line["points"] if p["median"] is not None]
    if not medians:
        return None
    lo, hi = min(medians), max(medians)
    step = next((s for s in (1, 2, 5, 10, 20, 25, 50, 100) if (hi - lo) / s <= 4), 200)
    y0 = math.floor(lo / step) * step
    y1 = max(math.ceil(hi / step) * step, y0 + step)
    plot_w, plot_h = width - left - right, height - top - bottom

    def x(i):
        return round(left + (plot_w * i / (len(weeks) - 1) if len(weeks) > 1 else plot_w / 2))

    def y(value):
        return round(top + plot_h * (y1 - value) / (y1 - y0))

    drawn = []
    for line in lines:
        path, bridge, dots, pen_down = [], [], [], False
        for i, point in enumerate(line["points"]):
            if point["median"] is None:
                pen_down = False
                continue
            dot = {**point, "x": x(i), "y": y(point["median"])}
            dot["tip"] = _tip(line["label"], dot, text, width)
            if dots and not pen_down:
                bridge.append(f"M{dots[-1]['x']} {dots[-1]['y']} L{dot['x']} {dot['y']}")
            path.append(f"{'L' if pen_down else 'M'}{dot['x']} {dot['y']}")
            dots.append(dot)
            pen_down = True
        drawn.append({
            **line, "path": " ".join(path), "bridge": " ".join(bridge), "dots": dots,
            "label_y": dots[-1]["y"] if dots else None,
        })
    labelled = sorted((line for line in drawn if line["dots"]), key=lambda line: line["label_y"])
    for above, below in zip(labelled, labelled[1:]):
        below["label_y"] = max(below["label_y"], above["label_y"] + 16)
    return {
        "width": width, "height": height, "left": left, "top": top, "plot_right": width - right,
        "bottom": height - bottom, "label_x": width - right + 8, "mid_x": (left + width - right) // 2,
        "y_ticks": [{"y": y(v), "value": v} for v in range(y0, y1 + 1, step)],
        "x_ticks": [
            {"x": x(i), "week": w} for i, w in enumerate(weeks) if i == 0 or w.month != weeks[i - 1].month
        ],
        "lines": drawn,
    }
