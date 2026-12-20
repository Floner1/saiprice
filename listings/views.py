import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib.auth.mixins import UserPassesTestMixin
from django.db.models import Count, Max, Q
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.views.generic import DetailView, ListView, TemplateView

from listings.analytics import accuracy_trend, bar_max, recent_runs, scrapes_per_day
from listings.district_analytics import FRESH_DAYS, PUBLIC_SOURCES, dashboard as district_dashboard
from listings.models import Listing, ScoringRun, ScrapeRun
from listings.office_analytics import dashboard as office_dashboard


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
    ordering = ["-id"]

    def get_queryset(self):
        qs = super().get_queryset().prefetch_related("pricehistory_set")
        params = self.request.GET
        if districts := [d for d in params.getlist("district") if d]:
            qs = qs.filter(district__in=districts)
        if property_types := [t for t in params.getlist("property_type") if t]:
            qs = qs.filter(property_type__in=property_types)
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
            "new_count": fresh.filter(scraped_at__gte=timezone.now() - timedelta(days=7)).count(),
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


def _comparison(rows, name, median, params):
    """Two ranked rows picked by ?a= and ?b=, for the "asks about N times" line.

    Rows come sorted dearest first, so an unknown or missing pick falls back
    to the dearest and the cheapest. The picks keep the reader's order, so
    the ratio is a over b and can fall below 1. Every shown median is above
    zero: the apartment floor and published rents see to that.
    """
    if len(rows) < 2:
        return None
    by_name = {r[name]: r for r in rows}
    a = by_name.get(params.get("a"), rows[0])
    b = by_name.get(params.get("b"), rows[-1])
    ratio = a[median] / b[median]
    return {
        "names": sorted(by_name, key=district_order),
        "a": a[name],
        "b": b[name],
        "ratio": ratio,
        "same": abs(ratio - 1) < 0.05,
        "pickers": [
            ("a", a[name], "First district"),
            ("b", b[name], "Second district"),
        ],
    }


class OfficeDashboardView(TemplateView):
    template_name = "listings/office_dashboard.html"

    def get_context_data(self, **kwargs):
        data = office_dashboard()
        data["compare"] = _comparison(data["districts"], "label", "median", self.request.GET)
        return {**super().get_context_data(**kwargs), **data}


class DistrictPricesView(TemplateView):
    template_name = "listings/district_prices.html"

    def get_context_data(self, **kwargs):
        data = district_dashboard()
        data["compare"] = _comparison(
            data["districts"], "district", "median_million", self.request.GET
        )
        return {**super().get_context_data(**kwargs), **data}
