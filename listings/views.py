import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib.auth.mixins import UserPassesTestMixin
from django.db.models import Count, F, Max, Min, Q
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.views.generic import DetailView, ListView, TemplateView

from listings.analytics import accuracy_trend, bar_max, recent_runs, scrapes_per_day
from listings.district_analytics import (
    ALL_DISTRICTS,
    CRAWL_GAPS,
    FRESH_DAYS,
    MIN_VISIBLE_WEEKS,
    PUBLIC_SOURCES,
    dashboard as district_dashboard,
    trend_chart,
    weekly_trend,
)
from listings.models import Listing, OfficeRentHistory, OfficeSighting, ScoringRun, ScrapeRun
from listings.office_analytics import HCM, dashboard as office_dashboard, rent_by_quarter


def district_order(name):
    """Sort key for district pickers: Quận 1 to Quận 12 by number, then named
    Quận, Thành phố and Huyện, each A to Z, then anything else (No district)."""
    numbered = re.fullmatch(r"Quận (\d+)", name)
    if numbered:
        return (0, int(numbered.group(1)), "")
    for rank, prefix in enumerate(("Quận ", "Thành phố ", "Huyện "), 1):
        if name.startswith(prefix):
            return (rank, 0, name)
    return (4, 0, name)


def _to_decimal(value):
    # GET params are strings; drop anything that can't be a real price so a bad
    # filter skips instead of 500ing. InvalidOperation catches junk ("abc");
    # the finite/magnitude check catches nan/inf and exponents that construct as
    # valid Decimals but overflow the price column (max_digits=15) at query time.
    if not value:
        return None
    try:
        # The price fields group digits with commas as the reader types.
        number = Decimal(value.replace(",", ""))
    except InvalidOperation:
        return None
    if not number.is_finite() or abs(number) >= Decimal("1e15"):
        return None
    return number


def _page_slots(current, last, ellipsis):
    # (left, center, right) for the pagination bar: three items a side, so the
    # bar is symmetric and each half fits a 375px screen at 32px per item. Near
    # either end the "…" (the page jump) takes the center, in the middle the
    # current page does. Up to 7 pages show every number, since a "…" never
    # stands in for a single page.
    if last <= 7:
        return [], list(range(1, last + 1)), []
    if current <= 3 or current >= last - 2:
        return [1, 2, 3], [ellipsis], [last - 2, last - 1, last]
    return (
        [1, 2 if current == 4 else ellipsis, current - 1],
        [current],
        [current + 1, last - 1 if current == last - 3 else ellipsis, last],
    )


class PageSlotsMixin:
    # Same page size as the API — one config value, not a second pagination setup.
    paginate_by = settings.REST_FRAMEWORK["PAGE_SIZE"]

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        paginator = ctx["paginator"]
        ctx["page_left"], ctx["page_center"], ctx["page_right"] = _page_slots(
            ctx["page_obj"].number, paginator.num_pages, paginator.ELLIPSIS
        )
        # The jump field is type="text" (no spinner, scroll wheel or arrow keys
        # changing the number), so pattern does the range check min/max did.
        # one alternative per page, swap for a digit-range regex if
        # page counts reach the thousands.
        ctx["page_pattern"] = "|".join(map(str, paginator.page_range))
        return ctx


# Rule code -> the words the card shows for it, so the filter and the card agree.
STATUS_CHOICES = [
    ("price_gap", "Below estimate"),
    ("price_premium", "Above estimate"),
    ("low_photos", "Few photos"),
    ("stale_listing", "Long on the market"),
    ("implausible_data", "Check details"),
]


class ListingListView(PageSlotsMixin, ListView):
    queryset = Listing.objects.filter(is_active=True, source_site__in=PUBLIC_SOURCES)
    # Postgres puts nulls first on a descending sort, so a missing date needs nulls_last.
    ordering = [F("posted_date").desc(nulls_last=True), "-id"]

    def get_queryset(self):
        qs = super().get_queryset().prefetch_related("pricehistory_set")
        params = self.request.GET
        if districts := [d for d in params.getlist("district") if d]:
            qs = qs.filter(district__in=districts)
        if property_types := [t for t in params.getlist("property_type") if t]:
            qs = qs.filter(property_type__in=property_types)
        else:
            # One land crawl adds hundreds of rows dated today, enough to fill the first pages.
            qs = qs.exclude(property_type="land")
        valid = {code for code, _ in STATUS_CHOICES}
        if statuses := [s for s in params.getlist("status") if s in valid]:
            flagged = Q()
            for code in statuses:
                flagged |= Q(**{f"anomaly_reason__{code}__triggered": True})
            qs = qs.filter(flagged)
        if (min_price := _to_decimal(params.get("min_price"))) is not None:
            qs = qs.filter(price__gte=min_price)
        if (max_price := _to_decimal(params.get("max_price"))) is not None:
            qs = qs.filter(price__lte=max_price)
        if params.get("price_changed"):
            # COUNT skips nulls, so a switch to "Thỏa thuận" and back is no change, as on the card.
            qs = qs.annotate(price_count=Count("pricehistory__price", distinct=True)).filter(price_count__gt=1)
        if q := params.get("q", "").strip():
            qs = qs.filter(
                Q(title__icontains=q)
                | Q(address_raw__icontains=q)
                | Q(project_name__icontains=q)
            )
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["districts"] = (
            Listing.objects.filter(is_active=True, source_site__in=PUBLIC_SOURCES)
            .exclude(district__isnull=True)
            .exclude(district="")
            .values_list("district", flat=True)
            .distinct()
        )
        ctx["districts"] = sorted(ctx["districts"], key=district_order)
        ctx["property_types"] = Listing.PROPERTY_TYPE_CHOICES
        ctx["selected_districts"] = self.request.GET.getlist("district")
        ctx["selected_types"] = self.request.GET.getlist("property_type")
        ctx["status_choices"] = STATUS_CHOICES
        ctx["selected_statuses"] = self.request.GET.getlist("status")
        ctx["selected_status_labels"] = [
            label for code, label in STATUS_CHOICES if code in ctx["selected_statuses"]
        ]
        return ctx


LISTING_PARAMS = {"district", "property_type", "status", "min_price", "max_price", "price_changed", "q", "page"}


class LandingView(TemplateView):
    template_name = "listings/landing.html"

    def get(self, request, *args, **kwargs):
        # The listings page lived at "/" until the landing page took it, so a
        # shared filter link still has to reach the listings.
        if LISTING_PARAMS & request.GET.keys():
            return redirect(f"{reverse('listing-list')}?{request.GET.urlencode()}")
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        # The listings page's own queryset. The strip counts only its rows seen
        # in the last FRESH_DAYS: the sweep rarely runs, so is_active alone
        # overstates the live set.
        shown = ListingListView.queryset.all()
        fresh = shown.filter(last_seen_at__gte=timezone.now() - timedelta(days=FRESH_DAYS))
        # A type's first crawl finds listings that were already for sale, so its
        # first day is not new. Measured from the type's first row, not from
        # today, so a slow first crawl never counts while it ages out.
        week_ago = timezone.now() - timedelta(days=7)
        first_seen = (
            Listing.objects.filter(source_site__in=PUBLIC_SOURCES)
            .values_list("property_type")
            .annotate(Min("scraped_at"))
        )
        new_count = sum(
            fresh.filter(
                property_type=property_type, scraped_at__gte=max(week_ago, first + timedelta(days=1))
            ).count()
            for property_type, first in first_seen
        )
        # The walkthrough's notes name each field, so the pick needs all of them.
        tour = (
            shown.filter(
                property_type="apartment",
                anomaly_reason__price_gap__triggered=True,
                price__isnull=False,
                predicted_price__isnull=False,
                price_per_sqm__isnull=False,
                area_sqm__isnull=False,
                bedrooms__isnull=False,
            )
            .exclude(district__isnull=True)
            .exclude(district="")
            # Not exclude(...triggered=True): NOT on a missing key is NULL in
            # SQL, so that would also drop every row the rule never ran on.
            .filter(
                ~Q(anomaly_reason__has_key="implausible_data")
                | Q(anomaly_reason__implausible_data__triggered=False)
            )
            .order_by("?")
            .first()
        )
        return {
            **super().get_context_data(**kwargs),
            "listing_count": fresh.count(),
            "district_count": fresh.exclude(district__isnull=True)
            .exclude(district="")
            .values("district")
            .distinct()
            .count(),
            "last_updated": fresh.aggregate(at=Max("last_seen_at"))["at"],
            "below_estimate_count": fresh.filter(anomaly_reason__price_gap__triggered=True).count(),
            "estimate_count": fresh.filter(predicted_price__isnull=False).count(),
            "price_change_count": fresh.annotate(n=Count("pricehistory")).filter(n__gt=1).count(),
            "new_count": new_count,
            "tour": tour,
            "district_view": district_dashboard(),
            "office_view": office_dashboard(),
        }


class ListingDetailView(DetailView):
    # Same scoping as the API detail view, so a hidden row's id is a 404.
    queryset = Listing.objects.filter(is_active=True, source_site__in=PUBLIC_SOURCES)


class PipelineHealthView(UserPassesTestMixin, TemplateView):
    # 403 for everyone else, anonymous included. A redirect to the login page
    # would reveal the admin path, which is kept private in production.
    raise_exception = True
    template_name = "listings/pipeline_health.html"

    def test_func(self):
        return self.request.user.is_staff

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["scrape_days"] = scrapes_per_day()
        ctx["scrape_max"] = bar_max(ctx["scrape_days"], "seen")
        ctx["accuracy_runs"] = accuracy_trend()
        ctx["accuracy_max"] = bar_max(ctx["accuracy_runs"], "median_ape_pct")
        ctx["recent_scrapes"] = recent_runs(ScrapeRun)
        ctx["recent_scorings"] = recent_runs(ScoringRun)
        return ctx


def _comparison(rows, name, median, params, names=()):
    """Two ranked rows picked by ?a= and ?b=, for the "asks about N times" line.

    Rows come sorted dearest first, so an unknown or missing pick falls back
    to the dearest and the cheapest. The picks keep the reader's order, so
    the ratio is a over b and can fall below 1. Every shown median is above
    zero: the apartment floor and published rents see to that.

    `names` are districts a reader can pick without a row here. Picking one
    puts it in `missing` and leaves the ratio out, so it is never swapped for
    another district.
    """
    if len(rows) < 2:
        return None
    by_name = {r[name]: r for r in rows}
    names = by_name.keys() | set(names)
    a = params.get("a") if params.get("a") in names else rows[0][name]
    b = params.get("b") if params.get("b") in names else rows[-1][name]
    missing = [n for n in (a, b) if n not in by_name]
    ratio = None if missing else by_name[a][median] / by_name[b][median]
    return {
        "names": sorted(names, key=district_order),
        "a": a,
        "b": b,
        "ratio": ratio,
        "missing": missing,
        "same": ratio is not None and abs(ratio - 1) < 0.05,
        "pickers": [("a", a, "First district"), ("b", b, "Second district")],
    }


def _picked_quarter(quarters, label):
    """The quarter with this label. A missing or unknown one gives the newest."""
    return next((q for q in quarters if q["label"] == label), quarters[-1] if quarters else None)


class OfficeDashboardView(TemplateView):
    template_name = "listings/office_dashboard.html"

    def get_context_data(self, **kwargs):
        data = office_dashboard()
        params = self.request.GET
        quarters = data["quarters"] = rent_by_quarter(
            OfficeRentHistory.objects.values(
                "building_id",
                "building__grade",
                "building__district",
                "building__last_seen_at",
                "rent_min_usd",
                "rent_max_usd",
                "observed_at",
            ),
            data["dates"]["crawled"],
            timezone.localdate(timezone=HCM),
            OfficeSighting.objects.values_list("building_id", "quarter"),
        )
        # Two picks on purpose: the table and the comparison can show different quarters.
        data["quarter"] = _picked_quarter(quarters, params.get("quarter"))
        # A quarter with fewer than two ranked districts has nothing to compare.
        comparable = data["compare_quarters"] = [q for q in quarters if len(q["districts"]) > 1]
        compared = data["compare_quarter"] = _picked_quarter(comparable, params.get("compare_quarter"))
        rows = compared["districts"] if compared else data["districts"]
        names = {row["label"] for q in comparable for row in q["districts"]}
        data["compare"] = _comparison(rows, "label", "median", params, names)
        return {**super().get_context_data(**kwargs), **data}


class DistrictPricesView(TemplateView):
    template_name = "listings/district_prices.html"
    # alonhadat alone: sources never pool, and homedy is too thin for weekly points.
    trend_source = "alonhadat"
    trend_types = ("apartment", "house", "land", "villa")

    def get_context_data(self, **kwargs):
        data = district_dashboard()
        params = self.request.GET
        compare = data["compare"] = _comparison(data["districts"], "district", "median_million", params)
        data["districts"] = data["bars"] = sorted(data["districts"], key=lambda r: district_order(r["district"]))
        if compare and params.get("a") and params.get("b"):
            data["bars"] = [r for r in data["districts"] if r["district"] in (compare["a"], compare["b"])]
            rest = params.copy()
            rest["a"] = rest["b"] = ""
            data["compare_clear"] = f"{self.request.path}?{rest.urlencode()}#compare"
        elif compare and ("a" in params or "b" in params):
            # Cleared (?a=&b=): both pickers start on "Choose district".
            # A fresh load has neither key and keeps the dearest-cheapest headline.
            compare["unpicked"] = True
            compare["pickers"] = [(field, "", label) for field, _, label in compare["pickers"]]
        data["trend"] = self.trend(params)
        return {**super().get_context_data(**kwargs), **data}

    def trend(self, params):
        """The weekly chart: up to two lines, each a district or All districts.

        A type is offered once its citywide line has a visible week. With no
        picks in the URL the chart shows the district with the most visible
        weeks beside All districts. An empty slot draws nothing, and an
        unknown or repeated pick is dropped, never echoed back.
        """
        trends = {t: weekly_trend(self.trend_source, t) for t in self.trend_types}
        offered = [t for t in self.trend_types if trends[t]["citywide"] and trends[t]["citywide"]["visible"]]
        offered = offered or ["apartment"]
        labels = dict(Listing.PROPERTY_TYPE_CHOICES)
        picked_type = params.get("type") if params.get("type") in offered else offered[0]
        trend = trends[picked_type]
        districts = [d["district"] for d in trend["districts"]]
        by_name = {d["district"]: d for d in trend["districts"]}
        if trend["citywide"]:
            by_name[ALL_DISTRICTS] = trend["citywide"]
        ready = [d["district"] for d in trend["districts"] if d["visible"] >= MIN_VISIBLE_WEEKS]
        if "first" in params or "second" in params:
            slots = [params.get("first", ""), params.get("second", "")]
        else:
            slots = [ready[0], ALL_DISTRICTS] if ready else [ALL_DISTRICTS, ""]
        slots = [s if s in by_name else "" for s in slots]
        if slots[1] == slots[0]:
            slots[1] = ""

        lines, thin = [], []
        district_styles = iter(("first", "second"))
        for name in filter(None, slots):
            s = by_name[name]
            style = "city" if name == ALL_DISTRICTS else next(district_styles)
            if s["visible"] >= MIN_VISIBLE_WEEKS:
                # A no-break space keeps "Quận 5" whole when a narrow table header wraps.
                heading = re.sub(r" (?=\d+$)", "\u00a0", s["district"])
                lines.append({"label": s["district"], "heading": heading, "style": style, "points": s["points"]})
            else:
                thin.append(s["district"])

        weeks = trend["weeks"]
        rows = []
        for i in reversed(range(len(weeks))):
            city = trend["citywide"]["points"][i]
            gap = city["hidden"] == CRAWL_GAPS
            rows.append({
                "week": weeks[i], "gap": gap, "after_gap": city["after_gap"] and not gap,
                "cells": [line["points"][i] for line in lines],
            })
        return {
            "types": [(t, labels[t]) for t in offered],
            "type": picked_type,
            "districts": sorted(districts, key=district_order),
            "all_districts": ALL_DISTRICTS,
            "pickers": [("first", "District", slots[0]), ("second", "Compare with", slots[1])],
            "picked": any(slots),
            "dashed": any(line["style"] == "second" for line in lines),
            "lines": lines,
            "thin": thin,
            "ready": sorted(ready, key=district_order),
            "rows": rows,
            "narrow": trend_chart(weeks, lines, width=340, height=276, right=132, text=14),
            "wide": trend_chart(weeks, lines, width=640, height=336, right=136, text=12),
            "min_weeks": MIN_VISIBLE_WEEKS,
            "metrics": ("Median", "Middle half", "Listings"),
            "span": 3 * len(lines),
            "title": (
                f"Weekly median asking price per m², {labels[picked_type]} listings on alonhadat.com.vn, "
                f"in triệu: {', '.join(line['label'] for line in lines)}"
            ),
        }
