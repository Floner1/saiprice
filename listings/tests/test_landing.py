import re
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from listings.district_analytics import FRESH_DAYS
from listings.models import Listing, PriceHistory
from listings.tests.test_district_analytics import TY, _fill
from listings.tests.test_models import _make_listing as _make_any_listing
from listings.tests.test_office_analytics import _save as _save_building

ERROR_SENTENCE = (
    "Across 20 test splits, its median error averaged 22.0%, against 23.8% for "
    "the district's median price per m² times the floor area (figures as of 19 "
    "December 2026). This measures distance from asking prices. It does not "
    "measure property value."
)
GAP = {"price_gap": {"triggered": True, "value": 0.4}}


def _listing(n, **overrides):
    return _make_any_listing(**{
        "source_site": "alonhadat",
        "source_id": f"l{n}",
        "url": f"https://alonhadat.com.vn/l{n}.html",
        "title": f"Căn hộ {n}",
        **overrides,
    })


def _flagged(n, **overrides):
    return _listing(n, **{
        "price": Decimal(2 * TY),
        "predicted_price": Decimal(3 * TY),
        "price_per_sqm": Decimal(40_000_000),
        "area_sqm": Decimal("50"),
        "bedrooms": 2,
        "district": "Quận 7",
        "is_anomaly": True,
        "anomaly_reason": GAP,
        **overrides,
    })


def _text(html):
    main = re.search(r"<main[^>]*>(.*)</main>", html, re.S).group(1)
    return " ".join(re.sub(r"<[^>]+>", " ", main).split())


class RouteTests(TestCase):
    def test_landing_is_the_root(self):
        self.assertEqual(reverse("landing"), "/")
        self.assertTemplateUsed(self.client.get("/"), "listings/landing.html")

    def test_old_filter_links_on_the_root_redirect_to_listings(self):
        response = self.client.get("/", {"district": "Quận 7", "page": 2})
        self.assertRedirects(
            response, "/listings/?district=Qu%E1%BA%ADn+7&page=2", fetch_redirect_response=False
        )

    def test_other_query_strings_stay_on_the_landing_page(self):
        response = self.client.get("/", {"utm_source": "x"})
        self.assertEqual(response.status_code, 200)

    def test_listings_page_moved_to_listings(self):
        self.assertEqual(reverse("listing-list"), "/listings/")
        response = self.client.get("/listings/")
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "listings/listing_list.html")


class LandingPageTests(TestCase):
    def test_sections_render_in_order_inside_base(self):
        _flagged(1)
        html = self.client.get("/").content.decode()
        self.assertRegex(html, r'<body[^>]*>\s*<nav aria-label="Main"')
        self.assertIn("<footer", html)
        ids = re.findall(r'<section id="([^"]+)"', html)
        self.assertEqual(ids, ["hero", "proof", "product", "how-it-works", "data-and-method"])

    def test_headline_and_supporting_copy(self):
        response = self.client.get("/")
        self.assertContains(response, "Ho Chi Minh City property prices deserve a clearer picture.")
        self.assertContains(
            response,
            "SaiPrice puts the asking price of a Ho Chi Minh City apartment next to the "
            "typical asking price for its size and district, so you can see what deserves a closer look.",
        )
        self.assertEqual(response.content.decode().count("<h1"), 1)

    def test_primary_button_goes_to_listings_and_secondary_jumps_on_page(self):
        html = self.client.get("/").content.decode()
        self.assertRegex(html, r'<a href="/listings/"[^>]*>(<span[^>]*>)?Explore SaiPrice')
        self.assertRegex(html, r'<a href="#how-it-works"[^>]*>How it works</a>')
        self.assertIn('<section id="how-it-works"', html)

    def test_hero_has_no_skyline_image(self):
        html = self.client.get("/").content.decode()
        hero = re.search(r'<section id="hero".*?</section>', html, re.S).group()
        self.assertNotIn("<img", hero)
        self.assertNotIn("skyline", html)

    def test_github_link_is_underlined_without_hovering(self):
        html = self.client.get("/").content.decode()
        classes = re.search(
            r'<a href="https://github.com/Floner1/saiprice" class="([^"]*)">GitHub</a>', html
        ).group(1).split()
        self.assertIn("underline", classes)
        self.assertFalse([name for name in classes if "after:" in name])

    def test_error_figure_is_the_quoted_sentence_only(self):
        text = _text(self.client.get("/").content.decode())
        self.assertIn(ERROR_SENTENCE, text)
        self.assertNotIn("accura", text.lower())

    def test_page_avoids_banned_words(self):
        _flagged(1)
        text = _text(self.client.get("/").content.decode()).lower()
        for word in ("daily", "live", "valuation", "sign up", "get started"):
            with self.subTest(word=word):
                self.assertNotRegex(text, rf"\b{word}\b")

    def test_title_and_meta_description(self):
        html = self.client.get("/").content.decode()
        self.assertRegex(html, r'<meta name="description" content="[^"]+">')
        self.assertIn("<title>SaiPrice", html)

    def test_logo_links_home_and_residential_links_to_listings(self):
        html = self.client.get("/").content.decode()
        nav = re.search(r'<nav aria-label="Main".*?</nav>', html, re.S).group()
        hrefs = re.findall(r'<a href="([^"]*)"', nav)
        self.assertEqual(hrefs[:2], ["/", "/listings/"])
        self.assertNotIn('aria-current="page"', nav)


class ProofStripTests(TestCase):
    def test_counts_and_date_follow_the_listings_page_queryset(self):
        seen = timezone.now() - timedelta(days=1)
        earlier = seen - timedelta(hours=9)
        later = seen + timedelta(hours=12)
        _listing(1, district="Quận 1", last_seen_at=seen)
        _listing(2, district="Quận 1", last_seen_at=earlier)
        _listing(3, district="Quận 7", last_seen_at=earlier)
        _listing(4, district="", last_seen_at=earlier)
        _listing(5, district="Quận 9", is_active=False, last_seen_at=later)
        _listing(6, district="Quận 12", source_site="homedy",
                 url="https://homedy.com/l6", last_seen_at=later)

        ctx = self.client.get("/").context
        self.assertEqual(ctx["listing_count"], 4)
        self.assertEqual(ctx["district_count"], 2)
        self.assertEqual(ctx["last_updated"], seen)
        text = _text(self.client.get("/").content.decode())
        self.assertIn("4 listings seen in the last 30 days", text)
        self.assertIn("2 districts", text)
        self.assertIn(timezone.localtime(seen).strftime("%d/%m/%Y"), text)

    def test_every_strip_figure_leaves_out_listings_not_seen_in_30_days(self):
        now = timezone.now()
        for n, days in ((1, 1), (2, FRESH_DAYS + 1)):
            row = _flagged(n, district=f"Quận {n}", last_seen_at=now - timedelta(days=days))
            PriceHistory.objects.create(listing=row, price=row.price, observed_at=now)
            PriceHistory.objects.create(listing=row, price=row.price, observed_at=now)
        # The unseen row was also collected back then, so apartments are past their first day.
        Listing.objects.filter(pk=row.pk).update(scraped_at=now - timedelta(days=FRESH_DAYS + 1))
        ctx = self.client.get("/").context
        for key in ("listing_count", "district_count", "below_estimate_count",
                    "estimate_count", "price_change_count", "new_count"):
            self.assertEqual(ctx[key], 1, key)
        self.assertEqual(ctx["last_updated"], now - timedelta(days=1))
        # The listings page itself keeps every active row.
        self.assertEqual(self.client.get("/listings/").context["paginator"].count, 2)

    def test_listing_count_keeps_land_that_the_listings_page_hides(self):
        _listing(1)
        _listing(2, property_type="land")
        self.assertEqual(self.client.get("/").context["listing_count"], 2)
        self.assertEqual(self.client.get("/listings/").context["paginator"].count, 1)

    def test_empty_database_still_renders(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["tour"])
        self.assertNotContains(response, 'href="/listing/')
        self.assertContains(response, "No listings have been collected yet.")
        self.assertContains(response, "Nothing to show here yet.")


class NewThisWeekTests(TestCase):
    """A type's first crawl finds listings that were already for sale, so none of it is new."""

    def _seen_first(self, n, ago, **overrides):
        row = _listing(n, property_type="land", **overrides)
        Listing.objects.filter(pk=row.pk).update(scraped_at=timezone.now() - ago)

    def _new_count(self):
        return self.client.get("/").context["new_count"]

    def test_first_crawl_of_a_type_counts_zero(self):
        self._seen_first(1, timedelta(hours=1))
        self._seen_first(2, timedelta(minutes=55))
        self.assertEqual(self._new_count(), 0)

    def test_listing_first_seen_a_week_after_the_first_crawl_counts(self):
        self._seen_first(1, timedelta(days=7) - timedelta(minutes=5))
        self._seen_first(2, timedelta(0))
        self.assertEqual(self._new_count(), 1)

    def test_slow_first_crawl_stays_out_as_it_leaves_the_seven_day_window(self):
        self._seen_first(1, timedelta(days=7, minutes=1))
        self._seen_first(2, timedelta(days=7) - timedelta(minutes=2))
        self.assertEqual(self._new_count(), 0)

    def test_inactive_first_listing_still_dates_its_type(self):
        self._seen_first(1, timedelta(days=60), is_active=False)
        self._seen_first(2, timedelta(hours=1))
        self.assertEqual(self._new_count(), 1)


class TourPickTests(TestCase):
    def test_only_a_shown_complete_below_estimate_row_without_check_details_is_picked(self):
        keep = _flagged(1)
        _flagged(2, anomaly_reason={**GAP, "implausible_data": {"triggered": True, "value": ["area_sqm"]}})
        also = _flagged(3, anomaly_reason={**GAP, "implausible_data": {"triggered": False, "value": []}})
        _flagged(4, predicted_price=None)
        _flagged(5, price=None)
        _flagged(6, anomaly_reason={"price_gap": {"triggered": False, "value": 0.1}})
        _flagged(7, is_active=False)
        _flagged(8, source_site="homedy", url="https://homedy.com/l8")
        _flagged(9, property_type="villa")
        _flagged(10, district="")
        _flagged(11, bedrooms=None)
        _flagged(12, area_sqm=None)
        _flagged(13, price_per_sqm=None)
        picked = {self.client.get("/").context["tour"].pk for _ in range(20)}
        self.assertLessEqual(picked, {keep.pk, also.pk})

    def test_walkthrough_opens_from_a_card_with_no_link_and_names_every_row(self):
        row = _flagged(1)
        response = self.client.get("/")
        html = response.content.decode()
        self.assertTemplateUsed(response, "listings/_listing_card.html")
        summary = re.search(r"<summary.*?</summary>", html, re.S).group()
        self.assertIn(row.title, summary)
        self.assertNotIn("<a ", summary)
        self.assertEqual(html.count("<details class=\"group\">"), 1)
        for label in ("Asking price", "Typical asking price for this size and district", "Below estimate", "Area", "District", "Source"):
            self.assertIn(label, _text(html))
        self.assertContains(response, f'href="/listing/{row.pk}/"')

    def test_walkthrough_age_label_says_the_date_can_be_a_refresh(self):
        _flagged(1, posted_date=timezone.now().date() - timedelta(days=5))
        self.assertContains(self.client.get("/"), ">Days since posted or refreshed</dt><dd>5</dd>")

    def test_walkthrough_shows_when_saiprice_first_saw_the_listing(self):
        row = _flagged(1)
        seen = timezone.now() - timedelta(days=40)
        Listing.objects.filter(pk=row.pk).update(scraped_at=seen)
        self.assertContains(
            self.client.get("/"), f"First seen by SaiPrice</dt><dd>{seen:%d/%m/%Y}</dd>"
        )


class WalkthroughWarningTests(TestCase):
    LINE = (
        "The estimate and the asking price are far apart. "
        "Check the listing before you rely on the estimate."
    )

    def test_wide_gap_shows_the_warning_once_in_the_walkthrough(self):
        _flagged(1, price=Decimal(2 * TY), predicted_price=Decimal(5 * TY))
        self.assertContains(self.client.get("/"), self.LINE, count=1)

    def test_narrow_gap_shows_no_warning(self):
        _flagged(1)
        self.assertNotContains(self.client.get("/"), self.LINE)


class OtherViewsTests(TestCase):
    def test_district_and_office_views_left_out_without_rows(self):
        html = self.client.get("/").content.decode()
        self.assertNotIn('id="districts-view"', html)
        self.assertNotIn('id="offices-view"', html)

    def test_district_view_date_is_the_last_sighting_not_today(self):
        _fill("Quận 7", TY)
        seen = timezone.now() - timedelta(days=3)
        Listing.objects.update(last_seen_at=seen)
        self.assertIn(f"up to {seen:%d/%m/%Y}.", _text(self.client.get("/").content.decode()))

    def test_district_and_office_views_shown_with_their_sources(self):
        _fill("Quận 7", TY)
        for n in range(10):
            _save_building(n, rent=10 + n, grade="A")
        html = self.client.get("/").content.decode()
        text = _text(html)
        self.assertIn('id="districts-view"', html)
        self.assertIn('id="offices-view"', html)
        self.assertIn("alonhadat.com.vn and homedy.com", text)
        self.assertIn("maisonoffice.vn", text)
        self.assertIn("Grade A", text)
