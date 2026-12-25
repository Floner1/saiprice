"""Read-side aggregation for the office rent dashboard at /offices/.

Apart from analytics.py on purpose: OfficeBuilding never mixes with the
residential pipeline, and neither does the code that summarizes it. Pure
functions over the dicts dashboard() reads, so the maths is testable without
a request.
"""

import math
import statistics
from collections import defaultdict
from zoneinfo import ZoneInfo

from django.db.models import Max, Min

from listings.models import OfficeBuilding

# Below this many priced buildings, quartiles are a few numbers posing as a
# distribution, and a median sort ranks Huyện Bình Chánh (2 buildings) third,
# above Quận 2. Those groups list their raw range instead of a bar.
MIN_SUMMARY_N = 10

HCM = ZoneInfo("Asia/Ho_Chi_Minh")

# Each chart's rent scale rounds up to this many USD.
AXIS_STEP = 10

FIELDS = (
    "district",
    "grade",
    "rent_min_usd",
    "rent_max_usd",
    "typical_floor_sqm",
    "service_fee_usd",
)


def group_rows(buildings, key):
    """One row per distinct value of `key`, null included.

    A building's rent is the midpoint of its quoted USD/m2/month range. An
    unpriced building counts toward `total` and nothing else, so a group with
    no published rent still gets a row: the gap is information, the same rule
    as the no-run days on /health/.
    """
    groups = {}
    for b in buildings:
        group = groups.setdefault(
            b[key], {"total": 0, "rents": [], "floors": [], "fees": []}
        )
        group["total"] += 1
        if b["rent_min_usd"] is not None and b["rent_max_usd"] is not None:
            group["rents"].append(float(b["rent_min_usd"] + b["rent_max_usd"]) / 2)
        if b["typical_floor_sqm"] is not None:
            group["floors"].append(float(b["typical_floor_sqm"]))
        if b["service_fee_usd"] is not None:
            group["fees"].append(float(b["service_fee_usd"]))

    rows = []
    for value, group in groups.items():
        rents = sorted(group["rents"])
        # Fee 0 means "bundled into the rent", so it is counted, not averaged
        # in: about half of grade C bundles it, which would drag that median to 0.
        charged = [fee for fee in group["fees"] if fee > 0]
        row = {
            "key": value,
            "total": group["total"],
            "priced": len(rents),
            "low": rents[0] if rents else None,
            "high": rents[-1] if rents else None,
            "p25": None,
            "median": None,
            "p75": None,
            "floor_median": statistics.median(group["floors"]) if group["floors"] else None,
            "fee_median": statistics.median(charged) if charged else None,
            "fee_bundled": len(group["fees"]) - len(charged),
        }
        if len(rents) >= MIN_SUMMARY_N:
            row["p25"], row["median"], row["p75"] = statistics.quantiles(rents, n=4)
        rows.append(row)
    return rows


def axis_top(rows):
    """One rent scale for every bar in a chart, rounded up to AXIS_STEP."""
    tops = [row["p75"] for row in rows if row["p75"] is not None]
    return math.ceil(max(tops) / AXIS_STEP) * AXIS_STEP if tops else None


def place(rows, top):
    """Give each summarized row its `bar`: three widths, in % of the track.

    Width is the only inline style the templates allow, so the band's offset
    is an empty lead span rather than a `left:` position, and the median is
    where the two filled spans meet. Each edge is rounded once and the widths
    are differences of edges, so they never sum past the p75 edge. Whole
    numbers, so a locale with a decimal comma can't write `24,2%` into a style.
    """

    def edge(value):
        return round(value / top * 100)

    for row in rows:
        if row["median"] is None:
            continue
        p25, median, p75 = edge(row["p25"]), edge(row["median"]), edge(row["p75"])
        row["bar"] = {
            "lead": p25, "low": median - p25, "high": p75 - median,
            # span (p25 to p75) and median (lead to the notch) place the labels.
            "span": p75 - p25, "median": median,
        }


def coverage(buildings):
    """How many buildings publish each nullable field, for the coverage bars."""

    def published(field):
        return sum(b[field] is not None for b in buildings)

    return [
        {"label": "Rent", "count": published("rent_min_usd")},
        {"label": "Grade", "count": published("grade")},
        {"label": "Typical floor area", "count": published("typical_floor_sqm")},
        {
            "label": "Service fee",
            "count": published("service_fee_usd"),
            "bundled": sum(b["service_fee_usd"] == 0 for b in buildings),
        },
    ]


def _quarter(day):
    """Quarters counted from year 0, so the next quarter is always + 1."""
    return day.year * 4 + (day.month - 1) // 3


def _average(changes):
    """Mean size of (usd, pct) changes. The caller's label gives the direction."""
    if not changes:
        return None
    return {
        "usd": statistics.fmean(abs(usd) for usd, _ in changes),
        "pct": statistics.fmean(abs(pct) for _, pct in changes),
    }


def _grade_quarter(grade, rents, previous, grades):
    """One grade at the end of one quarter, set against the end of the one before."""
    priced = {b: r for b, r in rents.items() if grades[b] == grade and r is not None}
    # A previous rent of 0 is skipped with the nulls: a change from 0 has no percent.
    changes = [
        (rent - previous[b], (rent - previous[b]) / previous[b] * 100)
        for b, rent in priced.items()
        if previous.get(b)
    ]
    rises = [c for c in changes if c[0] > 0]
    falls = [c for c in changes if c[0] < 0]
    return {
        "label": f"Grade {grade}" if grade else "Not graded",
        "priced": len(priced),
        "median": statistics.median(priced.values()) if len(priced) >= MIN_SUMMARY_N else None,
        "up": len(rises),
        "down": len(falls),
        "same": len(changes) - len(rises) - len(falls),
        "rise": _average(rises),
        "fall": _average(falls),
        "change": statistics.fmean(pct for _, pct in changes) if changes else None,
    }


def _district_medians(rents, districts):
    """Districts with enough rents at the end of one quarter, dearest first."""
    groups = defaultdict(list)
    for building, rent in rents.items():
        if rent is not None:
            groups[districts[building] or "No district"].append(rent)
    rows = [
        {"label": label, "priced": len(group), "median": statistics.median(group)}
        for label, group in groups.items()
        if len(group) >= MIN_SUMMARY_N
    ]
    return sorted(rows, key=lambda r: (-r["median"], -r["priced"], r["label"]))


def rent_by_quarter(history, last_crawl, today, sightings):
    """Rents by grade and by district at the end of each quarter, oldest quarter first.

    `history` is OfficeRentHistory rows as dicts. A building keeps its latest
    row until the next one, so a quarter without rows repeats the one before.
    `today` is the date in Ho Chi Minh City. `sightings` is (building id,
    quarter start) pairs from OfficeSighting. A history row and the last crawl
    of a building prove a sighting too, which covers crawls from before that
    table existed. A quarter in which no building was seen had no crawl, so it
    is left out and the next one compares with the last quarter shown.
    """
    if not history or last_crawl is None:
        return []
    seen = defaultdict(set)
    for building, quarter_start in sightings:
        seen[_quarter(quarter_start)].add(building)
    by_quarter = defaultdict(list)
    for row in sorted(history, key=lambda r: r["observed_at"]):
        observed = _quarter(row["observed_at"].astimezone(HCM))
        by_quarter[observed].append(row)
        seen[observed].add(row["building_id"])
        seen[_quarter(row["building__last_seen_at"].astimezone(HCM))].add(row["building_id"])
    crawled = last_crawl.astimezone(HCM).date()

    quarters, rents, grades, districts, previous = [], {}, {}, {}, {}
    for quarter in range(min(by_quarter), _quarter(crawled) + 1):
        if not seen[quarter]:
            continue
        known = len(rents)
        for row in by_quarter[quarter]:
            low, high = row["rent_min_usd"], row["rent_max_usd"]
            priced = low is not None and high is not None
            rents[row["building_id"]] = float(low + high) / 2 if priced else None
            grades[row["building_id"]] = row["building__grade"]
            districts[row["building_id"]] = row["building__district"]
        # A rent no crawl rechecked in this quarter is old, not unchanged.
        rechecked = {b: rent for b, rent in previous.items() if b in seen[quarter]}
        quarters.append(
            {
                "label": f"Q{quarter % 4 + 1} {quarter // 4}",
                "unfinished": quarter == _quarter(today),
                "data_up_to": crawled,
                "previous": quarters[-1]["label"] if quarters else None,
                "first_seen": len(rents) - known,
                "not_seen": len(previous) - len(rechecked),
                "grades": [
                    _grade_quarter(grade, rents, rechecked, grades)
                    for grade in ("A", "B", "C", None)
                ],
                "districts": _district_medians(rents, districts),
            }
        )
        previous = dict(rents)
    return quarters


def dashboard():
    """Everything /offices/ renders. Two queries: the rows, then the dates."""
    active = OfficeBuilding.objects.filter(is_active=True)
    buildings = list(active.values(*FIELDS))

    grades = sorted(
        group_rows(buildings, "grade"), key=lambda r: (r["key"] is None, r["key"] or "")
    )
    for row in grades:
        row["label"] = f"Grade {row['key']}" if row["key"] else "Not graded"

    districts = group_rows(buildings, "district")
    for row in districts:
        row["label"] = row["key"] or "No district"
    ranked = sorted(
        (r for r in districts if r["median"] is not None),
        key=lambda r: (-r["median"], -r["priced"], r["label"]),
    )
    thin = sorted(
        (r for r in districts if r["median"] is None),
        key=lambda r: (-r["priced"], -r["total"], r["label"]),
    )

    # One scale per chart, not one per page: a shared 0-60 axis (grade A)
    # squeezed every district band into a tenth of the track.
    grade_axis = axis_top(grades)
    if grade_axis:
        place(grades, grade_axis)
    district_axis = axis_top(ranked)
    if district_axis:
        place(ranked, district_axis)

    return {
        "total": len(buildings),
        "priced": sum(row["priced"] for row in grades),
        "grades": grades,
        "districts": ranked,
        "thin_districts": thin,
        "district_table": ranked + thin,
        "min_summary_n": MIN_SUMMARY_N,
        "grade_axis": grade_axis,
        "district_axis": district_axis,
        "coverage": coverage(buildings),
        "dates": active.aggregate(
            crawled=Max("last_seen_at"),
            edited_from=Min("source_modified_at"),
            edited_to=Max("source_modified_at"),
        ),
    }
