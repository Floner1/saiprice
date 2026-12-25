from decimal import Decimal

from django.db import models
from django.utils import timezone
from django.utils.functional import cached_property

# Above this ratio between asking price and estimate, the detail page warns
# that the two are far apart.
WIDE_GAP_RATIO = Decimal("1.5")

SOURCE_SITE_CHOICES = [
    ("alonhadat", "alonhadat"),
    ("homedy", "homedy"),
    ("batdongsan", "batdongsan"),
    ("maisonoffice", "maisonoffice"),
]

SCRAPE_RUN_SOURCE_CHOICES = [
    ("alonhadat", "alonhadat"),
    ("homedy", "homedy"),
    ("batdongsan", "batdongsan"),
]

# Sources a visitor sees and the model is fit and scored on. A source with no
# delisting sweep (homedy reads search pages only, batdongsan is a manual
# import) would keep sold listings live forever, so its rows feed district
# medians only. Here rather than in district_analytics, which imports ml.dataset.
PUBLIC_SOURCES = ("alonhadat",)

# The model has a villa column and treats everything else as an apartment, so
# a house or land row would get an apartment's price and pool into the
# price_gap percentile. Add a type here only after a retrain that knows it.
PREDICTED_TYPES = ("apartment", "villa")


class Agent(models.Model):
    source_site = models.CharField(max_length=20, choices=SOURCE_SITE_CHOICES)
    source_id = models.CharField(max_length=64)

    class Meta:
        unique_together = (("source_site", "source_id"),)


def _format_vnd(value):
    if value is None:
        return None
    if value >= 1_000_000_000:
        value, unit = value / 1_000_000_000, "tỷ"
    else:
        value, unit = value / 1_000_000, "triệu"
    return f"{f'{value:.2f}'.rstrip('0').rstrip('.')} {unit}"


class Listing(models.Model):
    PROPERTY_TYPE_CHOICES = [
        ("apartment", "apartment"),
        ("house", "house"),
        ("land", "land"),
        ("villa", "villa"),
        ("office", "office"),
    ]
    LISTING_INTENT_CHOICES = [
        ("sale", "sale"),
        ("rent", "rent"),
    ]

    source_site = models.CharField(max_length=20, choices=SOURCE_SITE_CHOICES)
    source_id = models.CharField(max_length=64)
    url = models.URLField(max_length=500, unique=True)
    title = models.CharField(max_length=255)
    # nullable since 2026-07-10: batdongsan-specific (pageTrackingData.cateId),
    # no confirmed equivalent on alonhadat/homedy
    category_id_source = models.IntegerField(null=True)
    property_type = models.CharField(max_length=20, choices=PROPERTY_TYPE_CHOICES)
    project_name = models.CharField(max_length=255, null=True)
    project_id_source = models.CharField(max_length=64, null=True)
    listing_intent = models.CharField(max_length=10, choices=LISTING_INTENT_CHOICES)
    is_verified = models.BooleanField(default=False)
    vip_type = models.CharField(max_length=50, null=True)
    price = models.DecimalField(max_digits=15, decimal_places=0, null=True)
    price_unit = models.CharField(max_length=50, null=True)
    price_per_sqm = models.DecimalField(max_digits=15, decimal_places=0, null=True)
    area_sqm = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    bedrooms = models.IntegerField(null=True)
    bathrooms = models.IntegerField(null=True)
    address_raw = models.TextField(null=True)
    district_id_source = models.IntegerField(null=True)
    ward_id_source = models.IntegerField(null=True)
    district = models.CharField(max_length=100, null=True)
    ward = models.CharField(max_length=100, null=True)
    specs_raw = models.JSONField(null=True)
    description = models.TextField(null=True)
    images = models.JSONField(null=True)
    video_url = models.URLField(null=True)
    map_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True)
    map_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True)
    agent = models.ForeignKey(Agent, on_delete=models.SET_NULL, null=True)
    posted_date = models.DateField(null=True)
    scraped_at = models.DateTimeField(auto_now_add=True)
    # not auto_now: only ingestion may set this, ML writes must not
    last_seen_at = models.DateTimeField()
    is_active = models.BooleanField(default=True)
    delisted_at = models.DateTimeField(null=True)
    predicted_price = models.DecimalField(max_digits=15, decimal_places=0, null=True)
    predicted_at = models.DateTimeField(null=True)
    is_anomaly = models.BooleanField(default=False)
    anomaly_reason = models.JSONField(null=True)
    # Dates anomaly_reason's contents. Separate from predicted_at because the
    # two populations diverge: the anomaly rules skip a row with null images
    # and no computable days_on_market, but the model can still price it.
    anomaly_scored_at = models.DateTimeField(null=True)

    class Meta:
        unique_together = (("source_site", "source_id"),)

    @property
    def days_on_market(self):
        # Instance form of the days_on_market_calc annotation in api/views.py.
        # Fall back to earliest PriceHistory.observed_at when
        # posted_date failed to parse, instead of dropping the anomaly signal.
        if self.posted_date is not None:
            start = self.posted_date
        else:
            earliest = self.pricehistory_set.order_by("observed_at").first()
            if earliest is None:
                return None
            start = earliest.observed_at.date()
        end = (self.delisted_at or timezone.now()).date()
        return (end - start).days

    @property
    def price_display(self):
        # Standard VND convention: >= 1 tỷ renders in tỷ, below in triệu.
        # Computed from price, not price_unit, so rows ingested before
        # price_unit was populated (pre-2026-07-14) render too.
        return _format_vnd(self.price)

    @cached_property
    def price_history(self):
        # Sorted here, not with order_by(), so the list page's prefetch serves every card.
        series, previous = [], None
        for row in sorted(self.pricehistory_set.all(), key=lambda h: (h.observed_at, h.pk)):
            if row.price is None or row.price == previous:
                continue
            series.append({
                "observed_at": row.observed_at,
                "price": row.price,
                "price_display": _format_vnd(row.price),
                "change": (row.price - previous) / previous if previous else None,
            })
            previous = row.price
        return series

    @property
    def last_price_change(self):
        if self.price_history and self.price_history[-1]["change"] is not None:
            return self.price_history[-1]
        return None

    @property
    def predicted_price_display(self):
        return _format_vnd(self.predicted_price)

    @property
    def estimate_gap_is_wide(self):
        # Exact Decimal math: a ratio of exactly 1.5 is not wide.
        if not self.price or not self.predicted_price:
            return False
        low, high = sorted((self.price, self.predicted_price))
        return high > low * WIDE_GAP_RATIO

    @property
    def price_per_sqm_display(self):
        return _format_vnd(self.price_per_sqm)


class PriceHistory(models.Model):
    listing = models.ForeignKey(Listing, on_delete=models.CASCADE)
    # nullable to match Listing.price -- negotiable
    # ("Thỏa thuận") listings must not raise on their first PriceHistory row
    price = models.DecimalField(max_digits=15, decimal_places=0, null=True)
    price_per_sqm = models.DecimalField(max_digits=15, decimal_places=0, null=True)
    observed_at = models.DateTimeField()


class ScrapeRun(models.Model):
    source_site = models.CharField(max_length=20, choices=SCRAPE_RUN_SOURCE_CHOICES)
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True)
    listings_seen = models.IntegerField(default=0)
    inserted = models.IntegerField(default=0)
    updated = models.IntegerField(default=0)
    skipped = models.IntegerField(default=0)
    error_count = models.IntegerField(default=0)
    # A date-label rename nulls posted_date fleet-wide through the silent
    # nullable-field path; error_count never sees it, this counter does.
    posted_date_nulls = models.IntegerField(default=0)
    # {status code: count} for the run, one key per failure mode.
    # error_count stays what it always was -- a single total that cannot say
    # whether the failure was a bot wall, a timeout or a dead URL. This can.
    # Same dict-of-codes shape as Listing.anomaly_reason, not a second convention.
    status_counts = models.JSONField(null=True)
    # Comma-joined property types whose roots this run crawled ("land").
    # Null means every root, which is also what runs before this column did.
    types = models.CharField(max_length=100, null=True)


class ScoringRun(models.Model):
    """One row per score_listings invocation, mirroring ScrapeRun.

    Accuracy has to be stored per run, not derived: predicted_price and
    predicted_at are current-state columns overwritten on every run, so every
    active priced row shares one predicted_at and grouping by it yields a
    single bucket rather than a trend.
    """

    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True)
    predicted = models.IntegerField(default=0)
    scored = models.IntegerField(default=0)
    flagged = models.IntegerField(default=0)
    # rows behind mae_vnd/median_ape: the accuracy population, which is smaller
    # than `predicted` because it also requires a non-null, non-zero price.
    n_compared = models.IntegerField(default=0)
    mae_vnd = models.DecimalField(max_digits=15, decimal_places=0, null=True)
    # In-sample: train_model fits on these same rows, so this reads better than
    # the model's held-out medAPE and must not be quoted as held-out accuracy.
    median_ape = models.DecimalField(max_digits=6, decimal_places=4, null=True)
    model_fingerprint = models.CharField(max_length=12, null=True)
    error_count = models.IntegerField(default=0)
    status_counts = models.JSONField(null=True)


class DistrictSnapshot(models.Model):
    """One day's median asking price per m2 for one district and property type.

    Aggregates, not per-listing rows. source_site is in the key so a second
    source adds rows and never moves the first source's series. A day the
    scraper's machine was off has no rows, and nothing backfills it.
    """

    snapshot_date = models.DateField()
    source_site = models.CharField(max_length=20, choices=SCRAPE_RUN_SOURCE_CHOICES)
    district = models.CharField(max_length=100)
    property_type = models.CharField(max_length=20)
    # listing_count includes reposts, distinct_count collapses them.
    listing_count = models.IntegerField()
    distinct_count = models.IntegerField()
    median_price_per_sqm = models.DecimalField(max_digits=15, decimal_places=0)
    median_price = models.DecimalField(max_digits=15, decimal_places=0)
    # Null below the minimum distinct rows a quartile needs.
    p25_price_per_sqm = models.DecimalField(max_digits=15, decimal_places=0, null=True)
    p75_price_per_sqm = models.DecimalField(max_digits=15, decimal_places=0, null=True)

    class Meta:
        unique_together = (
            ("snapshot_date", "source_site", "district", "property_type"),
        )


class OfficeBuilding(models.Model):
    """One maisonoffice.vn building: a broker's rent quote, not a unit listing.

    Apart from Listing on purpose. Listing.price is a whole-VND total while
    this source quotes a USD/m2/month range, and residential readers (API, ML
    dataset, scoring, the delisting sweep) must never see these rows.
    """

    # one office source, so source_id alone is unique. Add a
    # source_site column if a second office source ever lands.
    source_id = models.CharField(max_length=64, unique=True)
    url = models.URLField(max_length=500, unique=True)
    name = models.CharField(max_length=255)
    district = models.CharField(max_length=100, null=True)
    ward = models.CharField(max_length=100, null=True)
    address_raw = models.TextField(null=True)
    grade = models.CharField(max_length=2, null=True)
    rent_min_usd = models.DecimalField(max_digits=7, decimal_places=2, null=True)
    rent_max_usd = models.DecimalField(max_digits=7, decimal_places=2, null=True)
    # 0 when the source says the fee is bundled into the rent; null when it
    # publishes no figure ("Liên hệ", "Đang cập nhật").
    service_fee_usd = models.DecimalField(max_digits=7, decimal_places=2, null=True)
    typical_floor_sqm = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    specs_raw = models.JSONField(null=True)
    source_modified_at = models.DateTimeField(null=True)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField()
    # no sweep yet, so every row stays active. A sitemap-based sweep
    # lands with the first full crawl; save_building already maintains both
    # columns, so it needs no migration.
    is_active = models.BooleanField(default=True)
    delisted_at = models.DateTimeField(null=True)


class OfficeRentHistory(models.Model):
    """One row per observed rent change, inserted on first sight too.

    The building row is overwritten every pass, so a change can't be
    reconstructed later -- same reasoning as PriceHistory and ScoringRun.
    """

    building = models.ForeignKey(OfficeBuilding, on_delete=models.CASCADE)
    rent_min_usd = models.DecimalField(max_digits=7, decimal_places=2, null=True)
    rent_max_usd = models.DecimalField(max_digits=7, decimal_places=2, null=True)
    observed_at = models.DateTimeField()


class OfficeSighting(models.Model):
    """One row per building per quarter in which a crawl saw it.

    OfficeBuilding.last_seen_at keeps only the latest sighting, so without this
    a building missed all quarter and seen in the next one looks unchanged, and
    a quarter without a crawl looks like a quarter without rent changes.
    """

    building = models.ForeignKey(OfficeBuilding, on_delete=models.CASCADE)
    # First day of the calendar quarter in Ho Chi Minh City.
    quarter = models.DateField()

    class Meta:
        unique_together = (("building", "quarter"),)
