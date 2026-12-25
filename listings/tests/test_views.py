import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from html import unescape
from html.parser import HTMLParser
from urllib.parse import parse_qs

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from listings.ml.dataset import MAX_AREA_SQM, MAX_BEDROOMS
from listings.models import Agent, Listing, PriceHistory, ScoringRun, ScrapeRun
from listings.tests.test_district_analytics import TY, _fill
from listings.tests.test_models import _make_listing as _make_any_listing


def _make_listing(**overrides):
    # Visitor views show PUBLIC_SOURCES only, so rows here default to a public source.
    return _make_any_listing(**{"source_site": "alonhadat", **overrides})
from listings.views import _page_slots, district_order



def compare_sentence(html):
    """The comparison line as a reader sees it, each picker read as its selected name."""
    html = " ".join(html.split())
    p = re.search(r'<form id="compare".*?<p[^>]*>(.*?)</p>', html).group(1)
    p = re.sub(r'<select.*?<option value="([^"]*)" selected>.*?</select>', r"\1", p)
    return re.sub(r"<[^>]+>", "", p)

class DashboardListingListTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        for i in range(1, 22):
            _make_listing(
                source_id=f"v{i}", url=f"https://alonhadat.com.vn/v{i}.html"
            )
        _make_listing(
            source_id="gone", url="https://alonhadat.com.vn/gone.html",
            is_active=False, delisted_at=timezone.now(),
        )

    def test_page_renders_with_result_count(self):
        response = self.client.get("/listings/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["paginator"].count, 21)
        self.assertContains(response, "21 results")

    def test_first_page_shows_page_size_listings(self):
        response = self.client.get("/listings/")
        self.assertEqual(len(response.context["page_obj"]), 20)

    def test_page_2_shows_the_remaining_listing(self):
        response = self.client.get("/listings/", {"page": 2})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["page_obj"]), 1)
        self.assertEqual(response.context["page_obj"][0].source_id, "v1")

    def test_invalid_page_param_returns_404_not_500(self):
        self.assertEqual(self.client.get("/listings/", {"page": "abc"}).status_code, 404)
        self.assertEqual(self.client.get("/listings/", {"page": "999"}).status_code, 404)

    def test_scraped_title_is_html_escaped(self):
        _make_listing(
            source_id="xss", url="https://alonhadat.com.vn/xss.html",
            title='<script>alert("x")</script>',
        )
        response = self.client.get("/listings/")
        self.assertNotContains(response, '<script>alert("x")</script>')
        self.assertContains(response, "&lt;script&gt;")

    def test_list_links_to_detail(self):
        response = self.client.get("/listings/")
        listing = response.context["page_obj"][0]
        self.assertContains(response, f'href="/listing/{listing.pk}/"')


class ListingOrderTests(TestCase):
    """Rows are created so that newest id first gives the wrong order every time."""

    def _order(self, *posted_dates):
        for n, posted in enumerate(posted_dates, 1):
            _make_listing(
                source_id=f"o{n}", url=f"https://alonhadat.com.vn/o{n}.html", posted_date=posted,
            )
        return [listing.source_id for listing in self.client.get("/listings/").context["page_obj"]]

    def test_newer_posted_date_comes_first(self):
        self.assertEqual(self._order(date(2026, 12, 20), date(2026, 12, 1)), ["o1", "o2"])

    def test_same_posted_date_falls_back_to_the_higher_id(self):
        same = date(2026, 12, 20)
        self.assertEqual(self._order(same, same, date(2026, 12, 1)), ["o2", "o1", "o3"])

    def test_missing_posted_date_comes_after_every_dated_listing(self):
        self.assertEqual(self._order(date(2020, 1, 1), None), ["o1", "o2"])


class LandHiddenByDefaultTests(TestCase):
    """A land crawl brings hundreds of fresh rows at once, which would fill the first pages."""

    @classmethod
    def setUpTestData(cls):
        for property_type in ("apartment", "villa", "house", "land"):
            _make_listing(
                source_id=property_type, url=f"https://alonhadat.com.vn/{property_type}.html",
                property_type=property_type, district="Quận 7", price=3_000_000_000,
            )

    def _types(self, **params):
        page = self.client.get("/listings/", params).context["page_obj"]
        return sorted(listing.property_type for listing in page)

    def test_default_list_leaves_land_out(self):
        self.assertEqual(self._types(), ["apartment", "house", "villa"])

    def test_other_filters_leave_land_out(self):
        for params in ({"district": "Quận 7"}, {"min_price": "1"}, {"q": "Test"}, {"property_type": ""}):
            with self.subTest(params=params):
                self.assertEqual(self._types(**params), ["apartment", "house", "villa"])

    def test_ticking_land_shows_it(self):
        self.assertEqual(self._types(property_type="land"), ["land"])
        self.assertEqual(self._types(property_type=["land", "villa"]), ["land", "villa"])

    def test_type_filter_says_land_is_left_out(self):
        self.assertContains(self.client.get("/listings/"), "<span>All types except land</span>", html=True)


WIDE_GAP_LINE = (
    "The estimate and the asking price are far apart. "
    "Check the listing before you rely on the estimate."
)
TYPICAL_LABEL = "Typical asking price for this size and district"


class EstimateWarningTests(TestCase):
    def _page(self, n, price, predicted):
        listing = _make_listing(
            source_id=f"w{n}", url=f"https://alonhadat.com.vn/w{n}.html",
            price=price, predicted_price=predicted,
        )
        return self.client.get(f"/listing/{listing.pk}/")

    def test_warning_shows_for_a_wide_gap_in_either_direction(self):
        for n, (price, predicted) in enumerate([
            (4_250_000_000, 9_660_000_000),
            (9_660_000_000, 4_250_000_000),
            (6_000_000_000, 9_100_000_000),
        ]):
            with self.subTest(price=price, predicted=predicted):
                response = self._page(n, price, predicted)
                self.assertContains(response, WIDE_GAP_LINE, count=1)

    def test_warning_is_off_at_exactly_one_and_a_half_and_below(self):
        for n, (price, predicted) in enumerate([
            (8_000_000_000, 9_000_000_000),
            (6_000_000_000, 9_000_000_000),
        ]):
            with self.subTest(price=price, predicted=predicted):
                self.assertNotContains(self._page(n, price, predicted), WIDE_GAP_LINE)

    def test_page_loads_without_warning_when_a_price_is_missing_or_zero(self):
        for n, (price, predicted) in enumerate([
            (None, 9_000_000_000), (9_000_000_000, None), (None, None),
            (0, 9_000_000_000), (9_000_000_000, 0),
        ]):
            with self.subTest(price=price, predicted=predicted):
                response = self._page(n, price, predicted)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, WIDE_GAP_LINE)

    def test_estimate_has_the_typical_asking_price_label_and_no_note(self):
        response = self._page(1, 8_000_000_000, 9_000_000_000)
        html = response.content.decode()
        self.assertRegex(html, TYPICAL_LABEL + r"</p>\s*<p[^>]*>9 tỷ</p>")
        self.assertNotContains(response, "not a valuation")
        self.assertNotContains(response, "Model estimate")


class NoEstimateTextTests(TestCase):
    """Only the types the model prices can be waiting for an estimate."""

    def _pages(self, property_type):
        """The listing's card and its detail page, as one line of text each."""
        listing = _make_listing(
            source_id=f"e-{property_type}", url=f"https://alonhadat.com.vn/e-{property_type}.html",
            property_type=property_type,
        )
        card = self.client.get("/listings/", {"property_type": property_type}).content.decode()
        card = re.search(r"<article.*?</article>", card, re.S).group()
        detail = self.client.get(f"/listing/{listing.pk}/").content.decode()
        detail = re.search(r"<main.*?</main>", detail, re.S).group()
        return [" ".join(re.sub(r"<[^>]+>", " ", html).split()) for html in (card, detail)]

    def test_land_says_no_estimate_for_land(self):
        card, detail = self._pages("land")
        self.assertIn("No estimate for land", card)
        self.assertIn(f"{TYPICAL_LABEL} No estimate for land", detail)
        self.assertNotIn("pending", card + detail)

    def test_house_says_no_estimate_for_houses(self):
        card, detail = self._pages("house")
        self.assertIn("No estimate for houses", card)
        self.assertIn(f"{TYPICAL_LABEL} No estimate for houses", detail)
        self.assertNotIn("pending", card + detail)

    def test_waiting_apartment_and_villa_stay_pending_on_the_detail_page_only(self):
        for property_type in ("apartment", "villa"):
            with self.subTest(property_type=property_type):
                card, detail = self._pages(property_type)
                self.assertIn(f"{TYPICAL_LABEL} pending", detail)
                self.assertNotIn("No estimate", card + detail)
                self.assertNotIn("pending", card)

    def _estimate_line(self, n, **fields):
        listing = _make_listing(source_id=f"cap{n}", url=f"https://alonhadat.com.vn/cap{n}.html", **fields)
        html = self.client.get(f"/listing/{listing.pk}/").content.decode()
        return re.search(TYPICAL_LABEL + r"</p>\s*<p[^>]*>([^<]*)</p>", html).group(1)

    def test_over_the_area_or_bedroom_cap_says_the_property_is_too_large(self):
        for n, fields in enumerate([
            {"area_sqm": MAX_AREA_SQM + 1}, {"bedrooms": MAX_BEDROOMS + 1},
            {"area_sqm": MAX_AREA_SQM + 1, "property_type": "villa"},
        ]):
            with self.subTest(fields=fields):
                self.assertEqual(self._estimate_line(n, **fields), "No estimate for a property this large")

    def test_at_both_caps_is_still_pending(self):
        self.assertEqual(self._estimate_line(1, area_sqm=MAX_AREA_SQM, bedrooms=MAX_BEDROOMS), "pending")

    def test_large_land_keeps_the_land_text(self):
        self.assertEqual(
            self._estimate_line(1, property_type="land", area_sqm=MAX_AREA_SQM + 1), "No estimate for land"
        )


class DashboardListingDetailTests(TestCase):
    def test_renders_full_info_with_pending_prediction(self):
        listing = _make_listing(
            source_id="d1", url="https://alonhadat.com.vn/d1.html",
            price=8_500_000_000, area_sqm=80, district="Quận 7",
        )
        response = self.client.get(f"/listing/{listing.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Test listing")
        self.assertContains(response, "8.5 tỷ")
        self.assertRegex(response.content.decode(), r"Typical asking price for this size and district</p>\s*<p[^>]*>pending</p>")
        self.assertContains(response, "Quận 7")
        self.assertContains(response, "Not scored yet.")

    def test_posted_labels_say_the_date_can_be_a_refresh(self):
        posted = timezone.now().date() - timedelta(days=5)
        listing = _make_listing(
            source_id="pr", url="https://alonhadat.com.vn/pr.html", posted_date=posted,
        )
        html = self.client.get(f"/listing/{listing.pk}/").content.decode()
        self.assertIn(f">Posted or refreshed</dt><dd>{posted:%d/%m/%Y}</dd>", html)
        self.assertIn(">Days since posted or refreshed</dt><dd>5</dd>", html)

    def test_first_seen_is_the_first_scrape_even_when_the_first_price_was_negotiable(self):
        listing = _make_listing(source_id="fs", url="https://alonhadat.com.vn/fs.html")
        Listing.objects.filter(pk=listing.pk).update(
            scraped_at=timezone.make_aware(datetime(2026, 12, 1, 12))
        )
        _with_history(listing, None, None, 8_000_000_000)

        html = self.client.get(f"/listing/{listing.pk}/").content.decode()
        self.assertIn("First seen by SaiPrice</dt><dd>01/12/2026</dd>", html)

    def test_null_district_renders_a_dash(self):
        listing = _make_listing(
            source_id="d0", url="https://homedy.com/d0-es0", district=None,
        )
        response = self.client.get(f"/listing/{listing.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertRegex(
            response.content.decode(), r"<dt[^>]*>District</dt><dd>-</dd>"
        )

    def test_renders_prediction_and_anomaly_reason(self):
        listing = _make_listing(
            source_id="d2", url="https://alonhadat.com.vn/d2.html",
            price=8_000_000_000, predicted_price=9_000_000_000,
            is_anomaly=True,
            anomaly_reason={
                "low_photos": {"triggered": True, "value": 1},
                "stale_listing": {"triggered": False, "value": 12},
            },
        )
        response = self.client.get(f"/listing/{listing.pk}/")
        self.assertRegex(response.content.decode(), r"Typical asking price for this size and district</p>\s*<p[^>]*>9 tỷ</p>")
        self.assertContains(response, "Flagged as anomaly")
        html = " ".join(response.content.decode().split())
        self.assertIn('<span class="font-semibold">Few photos</span> <span>Triggered</span>', html)
        self.assertIn('<span class="text-muted">Long on the market</span> <span>Not triggered</span>', html)
        self.assertNotContains(response, "value:")

    def test_renders_all_fields_populated(self):
        agent = Agent.objects.create(
            source_site="alonhadat", source_id="ag1"
        )
        listing = _make_listing(
            source_id="d4", url="https://alonhadat.com.vn/d4.html",
            price=8_000_000_000, predicted_price=7_500_000_000,
            price_per_sqm=100_000_000, area_sqm=80,
            bedrooms=3, bathrooms=2,
            district="Quận 7", ward="Phường Tân Phong",
            address_raw="12 Nguyễn Văn Linh, Phường Tân Phong, Quận 7, TP.HCM",
            posted_date=(timezone.now() - timedelta(days=5)).date(),
            images=["https://img/1.jpg", "https://img/2.jpg"],
            agent=agent,
            description="Nhà đẹp, sổ hồng riêng.",
            is_anomaly=True,
            anomaly_reason={"low_photos": {"triggered": True, "value": 2}},
        )
        response = self.client.get(f"/listing/{listing.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "8 tỷ")
        self.assertRegex(response.content.decode(), r"Typical asking price for this size and district</p>\s*<p[^>]*>7\.5 tỷ</p>")
        self.assertContains(response, "100 triệu")
        self.assertContains(response, "Phường Tân Phong")
        self.assertContains(response, "12 Nguyễn Văn Linh")
        self.assertNotContains(response, "Nhà đẹp, sổ hồng riêng.")
        self.assertContains(response, "<dd>3</dd>", html=True)
        self.assertContains(response, "<dd>2</dd>", html=True)

    def test_detail_shows_no_agent_or_phone(self):
        agent = Agent.objects.create(
            source_site="alonhadat", source_id="ag2"
        )
        listing = _make_listing(
            source_id="d6", url="https://alonhadat.com.vn/d6.html",
            agent=agent,
        )
        response = self.client.get(f"/listing/{listing.pk}/")
        self.assertEqual(response.status_code, 200)
        for absent in ("tel:", ">Agent<", ">Phone<"):
            self.assertNotContains(response, absent)

    def test_null_price_renders_negotiable(self):
        listing = _make_listing(
            source_id="d5", url="https://alonhadat.com.vn/d5.html", price=None,
        )
        response = self.client.get(f"/listing/{listing.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Thỏa thuận")

    def test_inactive_listing_404s(self):
        listing = _make_listing(
            source_id="d3", url="https://alonhadat.com.vn/d3.html",
            is_active=False, delisted_at=timezone.now(),
        )
        self.assertEqual(self.client.get(f"/listing/{listing.pk}/").status_code, 404)


class DashboardStatusFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        def rule(**triggered):
            return {code: {"triggered": on, "value": 0} for code, on in triggered.items()}

        _make_listing(
            source_id="s1", url="https://alonhadat.com.vn/s1.html", is_anomaly=True,
            anomaly_reason=rule(price_gap=True, low_photos=False),
        )
        _make_listing(
            source_id="s2", url="https://alonhadat.com.vn/s2.html", is_anomaly=True,
            anomaly_reason=rule(price_gap=False, low_photos=True),
        )
        _make_listing(
            source_id="s3", url="https://alonhadat.com.vn/s3.html",
            anomaly_reason=rule(price_gap=False, low_photos=False),
        )
        _make_listing(source_id="s4", url="https://alonhadat.com.vn/s4.html")

    def _ids(self, params):
        response = self.client.get("/listings/", params)
        return response, [x.source_id for x in response.context["page_obj"]]

    def test_one_status(self):
        self.assertEqual(self._ids({"status": "price_gap"})[1], ["s1"])

    def test_several_statuses_match_any(self):
        self.assertCountEqual(
            self._ids({"status": ["price_gap", "low_photos"]})[1], ["s1", "s2"]
        )

    def test_unknown_status_is_ignored(self):
        self.assertCountEqual(
            self._ids({"status": "nope"})[1], ["s1", "s2", "s3", "s4"]
        )

    def test_panel_uses_card_wording_and_keeps_selection(self):
        response, _ = self._ids({"status": "low_photos"})
        self.assertContains(response, "Few photos")
        self.assertContains(response, 'value="low_photos" checked')
        self.assertNotContains(response, 'value="price_gap" checked')


class DashboardListingFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        _make_listing(
            source_id="f1", url="https://alonhadat.com.vn/f1.html",
            district="Quận 1", property_type="apartment", price=2_000_000_000,
            address_raw="10 Lê Lợi, Quận 1", project_name="Vinhomes Central",
        )
        _make_listing(
            source_id="f2", url="https://alonhadat.com.vn/f2.html",
            district="Quận 7", property_type="house", price=8_000_000_000,
            address_raw="5 Nguyễn Văn Linh, Quận 7", title="Nhà phố Phú Mỹ Hưng",
        )
        _make_listing(
            source_id="f3", url="https://alonhadat.com.vn/f3.html",
            district="Quận 7", property_type="apartment", price=5_000_000_000,
            address_raw="8 Tân Phong, Quận 7",
        )

    def _ids(self, response):
        return [listing.source_id for listing in response.context["page_obj"]]

    def test_no_filter_returns_all_active(self):
        self.assertCountEqual(
            self._ids(self.client.get("/listings/")), ["f1", "f2", "f3"]
        )

    def test_filter_by_district(self):
        self.assertCountEqual(
            self._ids(self.client.get("/listings/", {"district": "Quận 7"})), ["f2", "f3"]
        )

    def test_filter_by_property_type(self):
        self.assertEqual(
            self._ids(self.client.get("/listings/", {"property_type": "house"})), ["f2"]
        )

    def test_filter_by_price_range(self):
        response = self.client.get(
            "/listings/", {"min_price": "3000000000", "max_price": "6000000000"}
        )
        self.assertEqual(self._ids(response), ["f3"])

    def test_filters_combine(self):
        response = self.client.get(
            "/listings/", {"district": "Quận 7", "property_type": "apartment"}
        )
        self.assertEqual(self._ids(response), ["f3"])

    def test_filter_by_several_districts(self):
        response = self.client.get("/listings/", {"district": ["Quận 1", "Quận 3"]})
        self.assertEqual(self._ids(response), ["f1"])

    def test_filter_by_several_property_types(self):
        response = self.client.get("/listings/", {"property_type": ["house", "villa"]})
        self.assertEqual(self._ids(response), ["f2"])

    def test_selected_checkboxes_stay_checked(self):
        response = self.client.get("/listings/", {"property_type": ["house", "land"]})
        self.assertContains(response, 'value="house" checked')
        self.assertContains(response, 'value="land" checked')
        self.assertNotContains(response, 'value="villa" checked')
        self.assertContains(response, "2 types")

    def test_search_matches_address(self):
        self.assertEqual(self._ids(self.client.get("/listings/", {"q": "Lê Lợi"})), ["f1"])

    def test_search_matches_project_name(self):
        self.assertEqual(self._ids(self.client.get("/listings/", {"q": "Vinhomes"})), ["f1"])

    def test_search_matches_title(self):
        self.assertEqual(self._ids(self.client.get("/listings/", {"q": "Phú Mỹ Hưng"})), ["f2"])

    def test_filter_by_price_range_accepts_grouping_commas(self):
        response = self.client.get(
            "/listings/", {"min_price": "3,000,000,000", "max_price": "6,000,000,000"}
        )
        self.assertEqual(self._ids(response), ["f3"])

    def test_invalid_price_is_ignored_not_500(self):
        response = self.client.get("/listings/", {"min_price": "abc"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["paginator"].count, 3)

    def test_pathological_prices_ignored_not_500(self):
        # nan/inf/huge-exponent construct as valid Decimals but blow up at the
        # DB layer; they must be dropped like any other bad input, not 500.
        for bad in ("nan", "inf", "1e999999"):
            response = self.client.get("/listings/", {"min_price": bad})
            self.assertEqual(response.status_code, 200, bad)
            self.assertEqual(response.context["paginator"].count, 3, bad)

    def test_district_options_listed(self):
        response = self.client.get("/listings/")
        self.assertContains(response, 'name="district" value="Quận 1"')
        self.assertContains(response, 'name="district" value="Quận 7"')

    def test_form_reflects_selected_state(self):
        response = self.client.get("/listings/", {"district": "Quận 7", "q": "Linh"})
        self.assertContains(response, 'value="Linh"')
        self.assertContains(response, 'value="Quận 7" checked')
        self.assertNotContains(response, 'value="Quận 1" checked')

    def test_property_type_option_label_is_capitalised_value_is_not(self):
        response = self.client.get("/listings/")
        self.assertContains(response, 'value="apartment" class="accent-accent">Apartment</label>')


class DashboardFilterPaginationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        for i in range(1, 22):
            _make_listing(
                source_id=f"p{i}", url=f"https://alonhadat.com.vn/p{i}.html",
                district="Quận 7",
            )

    def test_pagination_links_preserve_filters(self):
        response = self.client.get("/listings/", {"district": "Quận 7"})
        self.assertContains(response, "district=Qu")
        self.assertContains(response, "page=2")

    def test_page_2_with_filter_still_filters(self):
        response = self.client.get("/listings/", {"district": "Quận 7", "page": 2})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["paginator"].count, 21)
        self.assertEqual(len(response.context["page_obj"]), 1)


class ListingCardTests(TestCase):
    # Rendered standalone, not through the page: the card's contract is that a
    # listing is the only context it needs. A test client GET would hide a
    # dependency on the list view's filter context.
    def _card(self, **overrides):
        listing = _make_listing(
            source_id="c1", url="https://alonhadat.com.vn/c1.html", **overrides
        )
        return render_to_string("listings/_listing_card.html", {"listing": listing})

    def test_renders_every_populated_field(self):
        card = self._card(
            price=3_750_000_000, price_per_sqm=73_530_000, area_sqm=51,
            bedrooms=2, district="Quận Bình Tân",
            posted_date=(timezone.now() - timedelta(days=3)).date(),
        )
        self.assertIn("Apartment for sale", card)
        self.assertIn("3.75 tỷ", card)
        self.assertIn("73.53 triệu/m²", card)
        self.assertIn("51 m²", card)
        self.assertIn("2 beds", card)
        self.assertIn("Quận Bình Tân", card)
        self.assertIn("updated 3 days ago", card)

    def test_links_to_detail(self):
        listing = _make_listing(
            source_id="c2", url="https://alonhadat.com.vn/c2.html"
        )
        card = render_to_string("listings/_listing_card.html", {"listing": listing})
        self.assertIn(f'href="/listing/{listing.pk}/"', card)

    def test_nullable_fields_omitted_not_rendered_empty(self):
        card = self._card(
            price=None, price_per_sqm=None, area_sqm=None, bedrooms=None,
            district=None, posted_date=None,
        )
        self.assertIn("Thỏa thuận", card)
        for absent in ("m²", "bed", "listed", "None"):
            self.assertNotIn(absent, card)

    def test_zero_bedrooms_not_hidden(self):
        self.assertIn("0 beds", self._card(bedrooms=0))

    def test_days_on_market_falls_back_when_posted_date_null(self):
        listing = _make_listing(
            source_id="c3", url="https://alonhadat.com.vn/c3.html", posted_date=None
        )
        PriceHistory.objects.create(
            listing=listing, price=None, price_per_sqm=None,
            observed_at=timezone.now() - timedelta(days=4),
        )
        card = render_to_string("listings/_listing_card.html", {"listing": listing})
        self.assertIn("updated 4 days ago", card)


def _with_history(listing, *prices):
    # One row a day, the last on 3 Dec at noon local time.
    last = timezone.make_aware(datetime(2026, 12, 3, 12))
    for back, price in enumerate(reversed(prices)):
        PriceHistory.objects.create(
            listing=listing, price=price, observed_at=last - timedelta(days=back),
        )
    return listing


def _spec_line(card):
    return " ".join(re.sub(r"<[^>]+>", " ", re.findall(r"<p[^>]*>(.*?)</p>", card, re.S)[-1]).split())


class ListingCardPriceChangeTests(TestCase):
    def _card(self, *prices):
        listing = _with_history(
            _make_listing(source_id="pc", url="https://alonhadat.com.vn/pc.html", district="Quận 7"),
            *prices,
        )
        return render_to_string("listings/_listing_card.html", {"listing": listing})

    def test_fall_is_last_item_of_spec_line(self):
        line = _spec_line(self._card(8_000_000_000, 7_680_000_000))
        self.assertTrue(line.endswith("days ago · Price down 4% on 3 Dec ↓"), line)

    def test_rise_reads_price_up(self):
        self.assertIn("Price up 4% on 3 Dec", self._card(7_680_000_000, 8_000_000_000 - 12_800_000))

    def test_under_half_a_percent_reads_less_than_1(self):
        self.assertIn("Price down less than 1% on 3 Dec", self._card(8_000_000_000, 7_970_000_000))

    def test_unchanged_price_shows_no_note(self):
        for prices in [(8_000_000_000,), (8_000_000_000, 8_000_000_000), (8_000_000_000, None)]:
            card = self._card(*prices)
            self.assertNotIn("Price down", card)
            self.assertNotIn("Price up", card)
            PriceHistory.objects.all().delete()
            Listing.objects.all().delete()

    def test_note_is_plain_ink_text_not_a_flag_colour(self):
        card = self._card(8_000_000_000, 7_680_000_000)
        note = re.search(r'<span class="([^"]*)">Price down', card).group(1)
        self.assertIn("text-ink", note)
        self.assertIn("font-medium", note)
        self.assertNotRegex(note, r"price-text|premium-text|bg-|border|rounded")


class DetailPriceHistoryTests(TestCase):
    def _page(self, *prices):
        listing = _with_history(
            _make_listing(source_id="ph", url="https://alonhadat.com.vn/ph.html"), *prices
        )
        return self.client.get(reverse("listing-detail", args=[listing.pk])).content.decode()

    def _rows(self, html):
        table = re.search(r"Price history</h2>.*?<tbody>(.*?)</tbody>", html, re.S).group(1)
        return [
            [" ".join(re.sub(r"<[^>]+>", " ", cell).split()) for cell in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, re.S)]
            for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S)
        ]

    def test_table_is_newest_first_from_collapsed_series(self):
        html = self._page(8_000_000_000, None, 8_000_000_000, 7_680_000_000)
        self.assertEqual(
            self._rows(html),
            [["3 Dec 2026", "7.68 tỷ", "Down 4%"], ["30 Nov 2026", "8 tỷ", "First seen"]],
        )
        self.assertNotIn("No price change recorded yet.", html)

    def test_single_point_shows_first_seen_and_no_change_line(self):
        html = self._page(8_000_000_000, 8_000_000_000)
        self.assertEqual(self._rows(html), [["2 Dec 2026", "8 tỷ", "First seen"]])
        self.assertIn("No price change recorded yet.", html)

    def test_header_row_has_border_and_body_rows_zebra(self):
        html = self._page(8_000_000_000, 7_680_000_000)
        section = html.split("Price history</h2>", 1)[1].split("</table>", 1)[0]
        self.assertRegex(section, r'<thead[^>]*>\s*<tr class="[^"]*border-b')
        self.assertIn('<tr class="even:bg-zebra">', section)


class PriceChangedFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        for source_id, prices in {
            "fell": (8_000_000_000, 7_680_000_000),
            "back": (8_000_000_000, None, 8_000_000_000),
            "same": (8_000_000_000, 8_000_000_000),
            "once": (8_000_000_000,),
            "none": (None,),
        }.items():
            _with_history(
                _make_listing(source_id=source_id, url=f"https://alonhadat.com.vn/{source_id}.html"),
                *prices,
            )

    def _shown(self, params):
        response = self.client.get("/listings/", params)
        return {listing.source_id for listing in response.context["page_obj"]}

    def test_shows_only_listings_whose_real_price_changed(self):
        self.assertEqual(self._shown({"price_changed": "1"}), {"fell"})

    def test_off_by_default(self):
        self.assertEqual(len(self._shown({})), 5)

    def test_checkbox_reflects_the_url(self):
        box = r'<input type="checkbox" name="price_changed" value="1"[^>]*>'
        self.assertNotIn("checked", re.search(box, self.client.get("/listings/").content.decode()).group())
        checked = self.client.get("/listings/", {"price_changed": "1"}).content.decode()
        self.assertIn("checked", re.search(box, checked).group())

    def test_landing_link_with_the_filter_reaches_the_listings(self):
        response = self.client.get("/", {"price_changed": "1"})
        self.assertRedirects(response, "/listings/?price_changed=1")


class ListingListQueryCountTests(TestCase):
    def _queries(self, n):
        Listing.objects.all().delete()
        for i in range(n):
            listing = _make_listing(
                source_id=f"q{i}", url=f"https://alonhadat.com.vn/q{i}.html",
                posted_date=timezone.now().date(),
            )
            _with_history(listing, 8_000_000_000, 7_680_000_000)
        with CaptureQueriesContext(connection) as ctx:
            self.assertContains(self.client.get("/listings/"), "Price down 4%", count=n)
        return len(ctx)

    def test_one_listing_and_twenty_run_the_same_queries(self):
        self.assertEqual(self._queries(1), self._queries(20))


class ListingCardContactAgentTests(TestCase):
    def _card(self, **overrides):
        listing = _make_listing(
            source_id="k1", url="https://alonhadat.com.vn/k1.html", **overrides
        )
        return listing, render_to_string(
            "listings/_listing_card.html", {"listing": listing}
        )

    def test_list_pages_show_no_agent_or_phone(self):
        agent = Agent.objects.create(
            source_site="alonhadat", source_id="k-ag"
        )
        self._card(agent=agent, is_anomaly=True)
        response = self.client.get("/listings/")
        self.assertEqual(response.status_code, 200)
        for absent in ("tel:", "Call"):
            self.assertNotContains(response, absent)

    def test_no_agent_contact_info_renders_no_control(self):
        agent = Agent.objects.create(
            source_site="alonhadat", source_id="k-anon"
        )
        _, card = self._card(agent=agent)
        for absent in ("tel:", "Call", "aria-label"):
            self.assertNotIn(absent, card)


class TemplateCommentTests(TestCase):
    def test_no_comment_delimiters_leak_into_the_page(self):
        # {# #} is single-line only: a newline inside it makes Django print the comment.
        _make_listing(
            source_id="m1", url="https://alonhadat.com.vn/m1.html",
            is_anomaly=True,
        )
        self.assertNotRegex(self.client.get("/listings/").content.decode(), r"\{#|#\}")


class DashboardAnomalyBadgeTests(TestCase):
    def test_badge_shown_for_anomaly_listing(self):
        _make_listing(
            source_id="a1", url="https://alonhadat.com.vn/a1.html", is_anomaly=True,
            anomaly_reason={
                "price_gap": {"triggered": True, "value": 0.4},
                "low_photos": {"triggered": True, "value": 1},
                "stale_listing": {"triggered": False, "value": 12},
            },
        )
        response = self.client.get("/listings/")
        # The status filter panel lists these words too, so match the card markup.
        self.assertContains(response, "Below estimate <span")
        self.assertContains(response, "Few photos <span")
        self.assertNotContains(response, "Long on the market <svg")

    def test_above_estimate_status_shown_and_filterable(self):
        _make_listing(
            source_id="pp1", url="https://alonhadat.com.vn/pp1.html", is_anomaly=True,
            anomaly_reason={"price_premium": {"triggered": True, "value": 0.9}},
        )
        _make_listing(source_id="pp2", url="https://alonhadat.com.vn/pp2.html")
        response = self.client.get("/listings/", {"status": "price_premium"})
        self.assertContains(response, '<span class="text-base font-medium text-premium-text">Above estimate <span')
        self.assertEqual([x.source_id for x in response.context["page_obj"]], ["pp1"])

    def test_above_estimate_detail_row_uses_its_own_colour(self):
        listing = _make_listing(
            source_id="pp3", url="https://alonhadat.com.vn/pp3.html", is_anomaly=True,
            anomaly_reason={
                "price_gap": {"triggered": True, "value": 0.4},
                "price_premium": {"triggered": True, "value": 0.9},
            },
        )
        html = self.client.get(f"/listing/{listing.pk}/").content.decode()
        self.assertIn('<span class="font-semibold text-premium-text">Above estimate</span>', html)
        self.assertIn('<span class="font-semibold text-price-text">Below estimate</span>', html)

    def test_no_badge_for_normal_listing(self):
        _make_listing(
            source_id="n1", url="https://alonhadat.com.vn/n1.html", is_anomaly=False,
        )
        response = self.client.get("/listings/")
        for chip in ("Below estimate <span", "Few photos <span", "Long on the market <svg"):
            self.assertNotContains(response, chip)


class DetailAnomalyScoringLineTests(TestCase):
    def _detail(self, source_id, scored_at):
        listing = _make_listing(
            source_id=source_id,
            url=f"https://alonhadat.com.vn/{source_id}.html",
            posted_date=(timezone.now() - timedelta(days=100)).date(),
            is_anomaly=True,
            anomaly_reason={"stale_listing": {"triggered": True, "value": 97}},
            anomaly_scored_at=scored_at,
        )
        return self.client.get(f"/listing/{listing.pk}/")

    def test_scored_listing_shows_no_scoring_line(self):
        for scored_at in (timezone.now(), timezone.now() - timedelta(days=3)):
            with self.subTest(scored_at=scored_at):
                response = self._detail(f"sx{scored_at.day}", scored_at)
                self.assertNotContains(response, "Scored")
                self.assertNotContains(response, "stale by")

    def test_unscored_listing_shows_no_scoring_line(self):
        listing = _make_listing(
            source_id="sx3", url="https://alonhadat.com.vn/sx3.html"
        )
        response = self.client.get(f"/listing/{listing.pk}/")
        self.assertNotContains(response, "Scored")
        self.assertContains(response, "Not scored yet.")


def _login_staff(client):
    client.force_login(User.objects.create_user("staff", is_staff=True))


class PipelineHealthAccessTests(TestCase):
    def test_anonymous_visitor_gets_403_not_a_login_redirect(self):
        # A redirect would reveal the private admin login path.
        response = self.client.get("/health/")
        self.assertEqual(response.status_code, 403)

    def test_logged_in_non_staff_gets_403(self):
        self.client.force_login(User.objects.create_user("visitor"))
        self.assertEqual(self.client.get("/health/").status_code, 403)

    def test_staff_gets_the_page(self):
        _login_staff(self.client)
        self.assertEqual(self.client.get("/health/").status_code, 200)


class PipelineHealthViewTests(TestCase):
    def setUp(self):
        _login_staff(self.client)

    def test_renders_with_an_empty_database(self):
        # The page must not 500 before the first run ever happens.
        response = self.client.get("/health/")
        self.assertEqual(response.status_code, 200)

    def test_shows_scrape_volume_for_a_day_with_a_run(self):
        started = timezone.now()
        ScrapeRun.objects.create(
            source_site="alonhadat", started_at=started,
            finished_at=started, listings_seen=799, error_count=1,
        )
        response = self.client.get("/health/")
        self.assertContains(response, "799")

    def test_marks_an_unfinished_old_run_as_aborted(self):
        ScrapeRun.objects.create(
            source_site="alonhadat",
            started_at=timezone.now() - timedelta(hours=8),
        )
        response = self.client.get("/health/")
        self.assertContains(response, "aborted")

    def test_shows_median_ape_as_a_percentage(self):
        now = timezone.now()
        ScoringRun.objects.create(
            started_at=now, finished_at=now,
            median_ape=Decimal("0.2287"), n_compared=700,
            model_fingerprint="abc123abc123",
        )
        response = self.client.get("/health/")
        self.assertContains(response, "22.9")

    def test_labels_the_accuracy_figure_as_in_sample(self):
        # Non-negotiable: this number must never be read as held-out accuracy.
        now = timezone.now()
        ScoringRun.objects.create(
            started_at=now, finished_at=now, median_ape=Decimal("0.2287"),
        )
        response = self.client.get("/health/")
        self.assertContains(response, "in-sample")

    def test_says_lower_is_better_so_a_long_bar_is_not_misread(self):
        now = timezone.now()
        ScoringRun.objects.create(
            started_at=now, finished_at=now, median_ape=Decimal("0.2287"),
        )
        response = self.client.get("/health/")
        self.assertContains(response, "lower is better")

    def test_expands_status_counts_into_readable_rows(self):
        started = timezone.now()
        ScrapeRun.objects.create(
            source_site="alonhadat", started_at=started, finished_at=started,
            listings_seen=10, error_count=1,
            status_counts={"srp_bot_challenge": 1},
        )
        response = self.client.get("/health/")
        self.assertContains(response, "srp_bot_challenge")

    def test_a_day_with_no_run_is_shown_not_omitted(self):
        response = self.client.get("/health/")
        self.assertEqual(len(response.context["scrape_days"]), 30)


class AdminUrlTests(TestCase):
    def test_admin_mounted_at_admin_url_setting(self):
        self.assertEqual(settings.ADMIN_URL, "admin/")
        self.assertEqual(reverse("admin:index"), f"/{settings.ADMIN_URL}")

    def test_anonymous_admin_request_redirects_to_login(self):
        index = reverse("admin:index")
        self.assertRedirects(
            self.client.get(index), f"{reverse('admin:login')}?next={index}"
        )


class MainNavTests(TestCase):
    """base.html's nav: first in body on every page, current link marked."""

    def test_each_page_marks_only_its_own_link_current(self):
        _login_staff(self.client)
        listing = _make_listing()
        current = {
            "/listings/": "Residential",
            f"/listing/{listing.pk}/": "Residential",
            "/health/": "Health",
            "/offices/": "Offices",
            "/districts/": "Districts",
        }
        for path, expected in current.items():
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                self.assertRegex(html, r'<body[^>]*>\s*<nav aria-label="Main"')
                # aria-label pins the main nav: the list page has a second
                # nav for pagination.
                nav = re.search(r'<nav aria-label="Main".*?</nav>', html, re.S)
                # The home link holds the logo image, so labels are the link's
                # text with tags stripped.
                links = [(attrs, re.sub(r"<[^>]*>", "", inner))
                         for attrs, inner in re.findall(r"<a ([^>]*)>(.*?)</a>", nav.group(), re.S)]
                self.assertEqual(
                    [(re.search(r'href="([^"]*)"', attrs).group(1), label)
                     for attrs, label in links],
                    [("/", "SaiPrice"), ("/listings/", "Residential"),
                     ("/districts/", "Districts"), ("/offices/", "Offices"),
                     ("/health/", "Health")],
                )
                self.assertEqual(
                    [label for attrs, label in links if 'aria-current="page"' in attrs],
                    [expected],
                )

    def test_health_link_is_hidden_from_non_staff(self):
        for user in (None, User.objects.create_user("visitor")):
            with self.subTest(user=user):
                if user:
                    self.client.force_login(user)
                html = self.client.get("/listings/").content.decode()
                nav = re.search(r'<nav aria-label="Main".*?</nav>', html, re.S).group()
                self.assertNotIn("/health/", nav)
                self.assertIn("Districts", nav)


class DesktopShellWidthTests(TestCase):
    def test_nav_main_and_footer_drop_max_width_from_lg(self):
        html = self.client.get("/listings/").content.decode()
        nav = re.search(r'<nav aria-label="Main"[^>]*>\s*<div class="([^"]*)"', html)
        main = re.search(r'<main class="([^"]*)"', html)
        footer = re.search(r'<footer[^>]*>\s*<div class="([^"]*)"', html)
        for name, match in (("nav", nav), ("main", main), ("footer", footer)):
            with self.subTest(container=name):
                self.assertIsNotNone(match, name)
                classes = match.group(1).split()
                self.assertIn("max-w-2xl", classes)
                self.assertIn("lg:max-w-none", classes)

    def test_404_content_sits_in_a_centred_column_from_lg(self):
        response = self.client.get("/no-such-page/")
        self.assertEqual(response.status_code, 404)
        main = re.search(r"<main[^>]*>(.*)</main>", response.content.decode(), re.S).group(1)
        class_lists = [c.split() for c in re.findall(r'class="([^"]*)"', main)]
        self.assertTrue(any({"lg:mx-auto", "lg:max-w-2xl"} <= set(c) for c in class_lists))


class DistrictPricesViewTests(TestCase):
    def test_date_is_the_last_sighting_not_today(self):
        _fill("Quận 7", TY)
        seen = timezone.now() - timedelta(days=3)
        Listing.objects.update(last_seen_at=seen)

        self.assertContains(self.client.get("/districts/"), f"up to {seen:%d/%m/%Y}.")

    def test_empty_database_says_so_and_draws_no_bar(self):
        response = self.client.get("/districts/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No apartment listings")
        self.assertNotContains(response, 'style="width')

    def test_shows_a_district_with_its_median_per_m2(self):
        _fill("Quận 7", TY)

        response = self.client.get("/districts/")

        self.assertContains(response, "Quận 7")
        self.assertContains(response, "55.0")
        self.assertContains(response, "triệu/m²")
        self.assertContains(response, 'style="width: 46%"')
        self.assertContains(response, 'style="width: 8%"')
        self.assertContains(response, "middle half 28 to 83")
        self.assertContains(response, "55,000,000 VND per m²")

    def test_band_past_the_axis_gets_the_arrow_and_loses_its_rounded_end(self):
        _fill("Quận 7", TY)  # p75 82.5 on a 60 axis

        html = self.client.get("/districts/").content.decode()

        self.assertIn('class="bg-accent border-l-2 border-paper"', html)
        self.assertIn('class="absolute left-full ml-0.5 h-2 w-2 text-accent"', html)

    def test_headline_compares_the_dearest_and_cheapest_district(self):
        _fill("Quận 7", TY)
        _fill("Quận 2", 2 * TY)

        self.assertEqual(
            compare_sentence(self.client.get("/districts/").content.decode()),
            "Quận 2 asks about 2.0 times as much per m² as Quận 7.",
        )

    def test_one_district_gets_no_headline(self):
        _fill("Quận 7", TY)

        self.assertNotContains(self.client.get("/districts/"), "times as much")

    def _sentence(self, **params):
        return compare_sentence(self.client.get("/districts/", params).content.decode())

    def test_compare_keeps_the_readers_order(self):
        _fill("Quận 7", TY)  # 55
        _fill("Quận 2", 2 * TY)  # 110
        _fill("Quận 4", 1_500_000_000)  # 82.5

        cases = (
            ("Quận 4", "Quận 7", "Quận 4 asks about 1.5 times as much per m² as Quận 7."),
            ("Quận 7", "Quận 4", "Quận 7 asks about 0.67 times as much per m² as Quận 4."),
        )
        for a, b, sentence in cases:
            with self.subTest(a=a, b=b):
                self.assertEqual(self._sentence(a=a, b=b), sentence)

    def test_compare_keeps_both_picks_selected(self):
        _fill("Quận 7", TY)
        _fill("Quận 2", 2 * TY)
        _fill("Quận 4", 1_500_000_000)

        html = self.client.get("/districts/", {"a": "Quận 4", "b": "Quận 7"}).content.decode()

        self.assertRegex(html, r'(?s)name="a".*?<option value="Quận 4" selected>')
        self.assertRegex(html, r'(?s)name="b".*?<option value="Quận 7" selected>')

    def test_compare_the_same_district_twice_asks_for_two(self):
        _fill("Quận 7", TY)
        _fill("Quận 2", 2 * TY)

        self.assertEqual(
            self._sentence(a="Quận 7", b="Quận 7"),
            "Quận 7 and Quận 7 are the same district. Pick two different ones.",
        )

    def test_compare_an_unknown_district_falls_back_to_the_extremes(self):
        _fill("Quận 7", TY)
        _fill("Quận 2", 2 * TY)

        self.assertEqual(
            self._sentence(a="<script>", b="Nowhere"),
            "Quận 2 asks about 2.0 times as much per m² as Quận 7.",
        )

    def test_states_the_price_floor_beside_the_other_filters(self):
        _fill("Quận 7", TY)

        html = " ".join(self.client.get("/districts/").content.decode().split())

        self.assertIn("under 10 triệu/m²", html)
        self.assertIn("last 30 days", html)

    def test_says_asking_price_never_fair_price(self):
        _fill("Quận 7", TY)

        html = self.client.get("/districts/").content.decode().lower()

        self.assertIn("asking price", html)
        self.assertNotIn("fair price", html)

    def test_thin_district_shows_its_count_and_no_median(self):
        _fill("Quận 9", TY, n=9)

        response = self.client.get("/districts/")

        self.assertContains(response, "Quận 9")
        self.assertContains(response, "Under 10 listings")
        self.assertNotContains(response, "50.0")
        self.assertNotContains(response, 'style="width')

    def test_scraped_district_name_is_escaped(self):
        _fill('"><script>x</script>', TY)

        response = self.client.get("/districts/")

        self.assertNotContains(response, "<script>x")
        self.assertContains(response, "&lt;script&gt;x")

    def test_home_page_links_here(self):
        self.assertContains(self.client.get("/listings/"), 'href="/districts/"')


class PublicSourcesTests(TestCase):
    """Only PUBLIC_SOURCES reach a visitor's listing views. homedy never
    delists, so its rows would sit on the list forever; they still feed
    /districts/."""

    def setUp(self):
        self.alon = _make_listing(
            source_site="alonhadat", source_id="pub1", title="Alonhadat row",
            url="https://alonhadat.com.vn/pub1.html", district="Quận 7",
            is_anomaly=True,
        )
        self.homedy = _make_listing(
            source_site="homedy", source_id="pub2", title="Homedy row",
            url="https://homedy.com/pub2-es2", district="Huyện Củ Chi",
            is_anomaly=True,
        )

    def test_list_page_hides_homedy(self):
        response = self.client.get("/listings/")
        self.assertContains(response, "Alonhadat row")
        self.assertNotContains(response, "Homedy row")

    def test_district_filter_offers_no_homedy_only_district(self):
        response = self.client.get("/listings/")
        self.assertEqual(list(response.context["districts"]), ["Quận 7"])

    def test_detail_page_of_a_homedy_row_is_404(self):
        self.assertEqual(self.client.get(f"/listing/{self.alon.pk}/").status_code, 200)
        self.assertEqual(self.client.get(f"/listing/{self.homedy.pk}/").status_code, 404)

    def test_districts_page_still_counts_homedy(self):
        _fill("Quận 5", TY, source_site="homedy")
        self.assertContains(self.client.get("/districts/"), "Quận 5")


HOSTILE_Q = '"><script>alert(1)</script>'
FILTERS = {
    "district": "Quận 7", "property_type": "apartment",
    "min_price": "1", "max_price": "9000000000", "q": "Listing",
}


def _bulk_listings(n, prefix):
    now = timezone.now()
    Listing.objects.bulk_create(
        Listing(
            source_site="alonhadat", source_id=f"{prefix}{i}",
            url=f"https://alonhadat.com.vn/{prefix}{i}.html", title=f"Listing {i}",
            property_type="apartment", listing_intent="sale", last_seen_at=now,
            district="Quận 7", price=Decimal("2000000000"),
            # q also searches address_raw, so a hostile q still matches every row.
            address_raw=f"{HOSTILE_Q} {i}",
        )
        for i in range(n)
    )


def _pagination_bar(response):
    match = re.search(
        r'<nav aria-label="Pagination".*?</nav>', response.content.decode(), re.S
    )
    return match.group() if match else None


def _page_items(bar):
    # Numbers are link or span text; the "…" is the jump input's placeholder.
    return [n or dots for n, dots in re.findall(r'>(\d+)</(?:a|span)>|placeholder="(…)"', bar)]


def _query(href):
    return parse_qs(unescape(href).lstrip("?"))


class PaginationBarTests(TestCase):
    """41 pages: 810 rows at paginate_by 20, the same shape as the real data."""

    @classmethod
    def setUpTestData(cls):
        _bulk_listings(810, "pb")

    def test_page_items_on_first_middle_and_last_page(self):
        expected = {
            1: ["1", "2", "3", "…", "39", "40", "41"],
            20: ["1", "…", "19", "20", "21", "…", "41"],
            41: ["1", "2", "3", "…", "39", "40", "41"],
        }
        for page, items in expected.items():
            with self.subTest(page=page):
                bar = _pagination_bar(self.client.get("/listings/", {"page": page}))
                self.assertEqual(_page_items(bar), items)

    def test_current_page_is_a_still_underlined_span_not_a_link(self):
        bar = _pagination_bar(self.client.get("/listings/", {"page": 20}))
        current = re.search(r'<span aria-current="page" class="([^"]*)">20</span>', bar)
        self.assertIsNotNone(current)
        self.assertIn("text-accent", current.group(1))
        self.assertIn("after:h-0.5", current.group(1))
        self.assertNotIn("after:scale-x-0", current.group(1))
        self.assertNotIn(20, [
            int(_query(href)["page"][0]) for href in re.findall(r'href="([^"]*)"', bar)
        ])

    def test_unavailable_previous_and_next_keep_their_slot_as_muted_text(self):
        first = _pagination_bar(self.client.get("/listings/", {"page": 1}))
        self.assertNotIn('rel="prev"', first)
        self.assertRegex(first, r'<span class="[^"]*text-muted[^"]*">.*?Previous')
        self.assertRegex(first, r'<a rel="next" href="\?page=2"')
        last = _pagination_bar(self.client.get("/listings/", {"page": 41}))
        self.assertNotIn('rel="next"', last)
        self.assertRegex(last, r'<span class="[^"]*text-muted[^"]*">.*?Next')
        self.assertRegex(last, r'<a rel="prev" href="\?page=40"')

    def test_every_link_keeps_the_active_filters(self):
        bar = _pagination_bar(self.client.get("/listings/", {**FILTERS, "page": 20}))
        hrefs = re.findall(r'href="([^"]*)"', bar)
        self.assertEqual(len(hrefs), 6)  # previous, 1, 19, 21, 41, next
        for href in hrefs:
            with self.subTest(href=href):
                query = _query(href)
                self.assertEqual(len(query.pop("page")), 1)
                self.assertEqual(query, {k: [v] for k, v in FILTERS.items()})

    def test_jump_forms_carry_the_filters_but_not_the_page(self):
        bar = _pagination_bar(self.client.get("/listings/", {**FILTERS, "page": 20}))
        self.assertNotIn("<details", bar)
        hidden = re.findall(r'<input type="hidden" name="([^"]*)" value="([^"]*)">', bar)
        self.assertEqual(sorted(hidden), sorted(list(FILTERS.items()) * 2))
        jumps = re.findall(r'<input type="text" name="page"[^>]*>', bar)
        self.assertEqual(len(jumps), 2)
        pattern = "|".join(str(n) for n in range(1, 42))
        for jump in jumps:
            for attr in (f'pattern="{pattern}"', "required", 'placeholder="…"',
                         'aria-label="Jump to page (1–41)"', 'enterkeyhint="go"',
                         'autocomplete="off"'):
                self.assertIn(attr, jump)
            self.assertNotIn("inputmode", jump)  # iOS's numeric keypad has no Enter key
        self.assertEqual(bar.count(">Pages 1–41 only</span>"), 2)

    def test_hostile_q_is_escaped_in_hrefs_and_hidden_inputs(self):
        response = self.client.get("/listings/", {"q": HOSTILE_Q, "page": 20})
        self.assertNotContains(response, "<script>alert(1)</script>")
        bar = _pagination_bar(response)
        for href in re.findall(r'href="([^"]*)"', bar):
            self.assertEqual(_query(href)["q"], [HOSTILE_Q])
        values = re.findall(r'<input type="hidden" name="q" value="([^"]*)">', bar)
        self.assertEqual(values, ["&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;"] * 2)

    def test_hostile_parameter_name_is_escaped(self):
        # Hidden inputs reflect every parameter name, not just the five filters.
        response = self.client.get("/listings/", {HOSTILE_Q: "x", "page": 20})
        self.assertNotContains(response, "<script>alert(1)</script>")
        bar = _pagination_bar(response)
        for href in re.findall(r'href="([^"]*)"', bar):
            self.assertEqual(_query(href)[HOSTILE_Q], ["x"])

    def test_the_ellipsis_centers_near_the_ends_the_current_page_in_the_middle(self):
        self.assertEqual(self.client.get("/listings/", {"page": 2}).context["page_center"], ["…"])
        self.assertEqual(self.client.get("/listings/", {"page": 20}).context["page_center"], [20])

    def test_header_shows_the_page_number_and_no_flagged_link(self):
        response = self.client.get("/listings/", {"page": 20})
        # Same line as the result count, which sits under the heading.
        self.assertRegex(
            response.content.decode(),
            r"</h1>\s*<p[^>]*>\s*<span>810 results</span>\s*<span>Page 20 of 41</span>\s*</p>",
        )
        self.assertNotContains(response, "Flagged listings")

    def test_page_past_the_end_is_still_404(self):
        self.assertEqual(self.client.get("/listings/", {"page": 42}).status_code, 404)


class PageSlotsTests(TestCase):
    def test_three_items_each_side_on_every_page(self):
        for last in (8, 9, 41):
            for page in range(1, last + 1):
                with self.subTest(last=last, page=page):
                    left, center, right = _page_slots(page, last, "…")
                    self.assertEqual((len(left), len(center), len(right)), (3, 1, 3))
                    numbers = [n for n in left + center + right if n != "…"]
                    self.assertEqual(numbers, sorted(set(numbers)))
                    self.assertIn(page, numbers)
                    self.assertEqual((numbers[0], numbers[-1]), (1, last))
                    items = left + center + right
                    for i, item in enumerate(items):
                        if item == "…":
                            # A "…" always stands for at least two hidden pages.
                            before, after = items[i - 1], items[i + 1]
                            if after == "…":
                                after = items[i + 2]
                            self.assertGreaterEqual(after - before, 3)

    def test_the_ellipsis_takes_the_center_near_either_end(self):
        for page in (1, 2, 3, 39, 40, 41):
            with self.subTest(page=page):
                self.assertEqual(_page_slots(page, 41, "…"), ([1, 2, 3], ["…"], [39, 40, 41]))
        self.assertEqual(_page_slots(4, 41, "…"), ([1, 2, 3], [4], [5, "…", 41]))
        self.assertEqual(_page_slots(20, 41, "…"), ([1, "…", 19], [20], [21, "…", 41]))
        self.assertEqual(_page_slots(38, 41, "…"), ([1, "…", 37], [38], [39, 40, 41]))

    def test_seven_pages_or_fewer_show_every_number_in_the_center(self):
        self.assertEqual(_page_slots(2, 7, "…"), ([], [1, 2, 3, 4, 5, 6, 7], []))


class SmallPaginationBarTests(TestCase):
    def test_seven_pages_or_fewer_show_every_number_and_no_jump(self):
        _bulk_listings(130, "sm")
        bar = _pagination_bar(self.client.get("/listings/", {"page": 2}))
        self.assertEqual(_page_items(bar), ["1", "2", "3", "4", "5", "6", "7"])
        self.assertNotIn('name="page"', bar)

    def test_single_page_renders_no_bar(self):
        _bulk_listings(5, "one")
        response = self.client.get("/listings/")
        self.assertIsNone(_pagination_bar(response))
        self.assertNotContains(response, "Page 1 of 1")


class FooterAndLegalPagesTests(TestCase):
    FOOTER_LINKS = ('href="/terms/"', 'href="/privacy/"', 'href="mailto:saipricesupport@gmail.com"')

    def test_legal_pages_render_for_anonymous_visitors_inside_base(self):
        for path, h1 in (("/terms/", "Terms and Conditions"), ("/privacy/", "Privacy Policy")):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, f"<h1 class=\"text-2xl tracking-wide\">{h1}</h1>")
                self.assertContains(response, '<nav aria-label="Main"')
                self.assertContains(response, 'lang="en"')

    def test_every_page_shows_the_footer(self):
        _login_staff(self.client)
        listing = _make_listing()
        for path in ("/listings/", f"/listing/{listing.pk}/", "/offices/",
                     "/districts/", "/health/", "/terms/", "/privacy/"):
            with self.subTest(path=path):
                html = self.client.get(path).content.decode()
                footer = re.search(r"<footer.*?</footer>", html, re.S)
                self.assertIsNotNone(footer)
                for link in self.FOOTER_LINKS:
                    self.assertIn(link, footer.group())
                self.assertIn("Contact and support:", footer.group())
                self.assertIn(">Terms and Conditions</a>", footer.group())
                self.assertIn(">Privacy Policy</a>", footer.group())

    def test_legal_pages_have_no_generator_credit_or_escaped_markup(self):
        for path in ("/terms/", "/privacy/"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertNotContains(response, "termsfeed")
                self.assertNotContains(response, "created with the help of")
                self.assertNotContains(response, 'class=\\"')

    def test_terms_wording_fixes(self):
        html = self.client.get("/terms/").content.decode()
        self.assertIn(
            "neither the Company nor any of the Company's providers make any "
            "representation or warranty", html
        )
        self.assertIn("refers to: Vietnam", html)
        self.assertNotIn("refers to:  Vietnam", html)


def _text_langs(html):
    """(text, inherited lang) for every text node, in document order."""
    class Parser(HTMLParser):
        VOID = {"meta", "link", "img", "input", "br", "hr", "source", "wbr"}

        def __init__(self):
            super().__init__()
            self.stack, self.texts = [], []

        def handle_starttag(self, tag, attrs):
            if tag not in self.VOID:
                inherited = self.stack[-1] if self.stack else None
                self.stack.append(dict(attrs).get("lang", inherited))

        def handle_endtag(self, tag):
            if tag not in self.VOID:
                self.stack.pop()

        def handle_data(self, data):
            if data.strip():
                self.texts.append((data.strip(), self.stack[-1] if self.stack else None))

    parser = Parser()
    parser.feed(html)
    return parser.texts


class PageLanguageTests(TestCase):
    def _html(self, path):
        return self.client.get(path).content.decode()

    def test_every_page_declares_english_once_on_the_html_element(self):
        _login_staff(self.client)
        listing = _make_listing()
        for path in ("/listings/", f"/listing/{listing.pk}/", "/districts/",
                     "/offices/", "/health/", "/terms/", "/privacy/", "/no-such-page/"):
            with self.subTest(path=path):
                html = self._html(path)
                self.assertIn('<html lang="en" class="scroll-smooth', html)
                self.assertEqual(html.count('lang="en"'), 1)

    def test_card_title_is_vietnamese_on_the_list(self):
        listing = _make_listing(
            title="Bán căn hộ Quận 7", is_anomaly=True,
            anomaly_reason={"low_photos": {"triggered": True, "value": 1}},
        )
        self.assertRegex(
            self._html("/listings/"),
            rf'<a href="/listing/{listing.pk}/"[^>]*lang="vi"[^>]*>Bán căn hộ Quận 7</a>',
        )

    def test_negotiable_price_is_vietnamese_on_card_and_detail(self):
        listing = _make_listing(price=None)
        self.assertRegex(self._html("/listings/"), r'<span[^>]*lang="vi"[^>]*>Thỏa thuận</span>')
        self.assertRegex(
            self._html(f"/listing/{listing.pk}/"), r'<p[^>]*lang="vi"[^>]*>Thỏa thuận</p>'
        )

    def test_priced_listing_price_is_not_marked(self):
        listing = _make_listing(price=8_000_000_000)
        for path in ("/listings/", f"/listing/{listing.pk}/"):
            with self.subTest(path=path):
                self.assertIn(("8 tỷ", "en"), _text_langs(self._html(path)))

    def test_detail_title_and_address_are_vietnamese(self):
        listing = _make_listing(
            title="Nhà phố Phú Mỹ Hưng",
            description="Nhà đẹp, sổ hồng riêng.",
            address_raw="12 Nguyễn Văn Linh, Phường Tân Phong, Quận 7, TP.HCM",
        )
        html = self._html(f"/listing/{listing.pk}/")
        self.assertRegex(html, r'<h1[^>]*lang="vi"[^>]*>Nhà phố Phú Mỹ Hưng</h1>')
        self.assertNotIn("Nhà đẹp, sổ hồng riêng.", html)
        self.assertRegex(
            html, r'<dd[^>]*lang="vi"[^>]*>12 Nguyễn Văn Linh, Phường Tân Phong, Quận 7, TP.HCM</dd>'
        )

    def test_empty_address_dash_is_not_marked(self):
        listing = _make_listing(address_raw=None)
        texts = _text_langs(self._html(f"/listing/{listing.pk}/"))
        label = [text for text, _ in texts].index("Address")
        self.assertEqual(texts[label + 1], ("-", "en"))

    def test_office_placeholder_phrases_are_vietnamese(self):
        from listings.tests.test_office_analytics import _save
        _save(1, rent=12)
        html = self._html("/offices/")
        self.assertIn('<span lang="vi">Liên hệ</span>', html)
        self.assertIn('<span lang="vi">Đang cập nhật</span>', html)


class DistrictOrderTests(SimpleTestCase):
    def test_numbers_then_named_quan_then_city_then_huyen_then_the_rest(self):
        names = [
            "No district", "Huyện Nhà Bè", "Quận 10", "Thành phố Thủ Đức",
            "Quận Tân Bình", "Quận 2", "Huyện Bình Chánh", "Quận 1", "Quận Bình Thạnh",
        ]
        self.assertEqual(
            sorted(names, key=district_order),
            [
                "Quận 1", "Quận 2", "Quận 10", "Quận Bình Thạnh", "Quận Tân Bình",
                "Thành phố Thủ Đức", "Huyện Bình Chánh", "Huyện Nhà Bè", "No district",
            ],
        )


class AnomalyExplainerTests(TestCase):
    def test_explainer_figures_match_the_scoring_constants(self):
        from listings.management.commands import score_listings as s
        from listings.ml.dataset import MAX_AREA_SQM, MAX_BEDROOMS

        listing = _make_listing(source_id="ex1", url="https://alonhadat.com.vn/ex1.html")
        html = " ".join(self.client.get(f"/listing/{listing.pk}/").content.decode().split())

        self.assertIn("What is the anomaly check?", html)
        for phrase in (
            f"among the {100 - s.PRICE_GAP_PERCENTILE}% furthest below",
            f"among the {100 - s.PRICE_GAP_PERCENTILE}% furthest above",
            f"fewer than {s.LOW_PHOTOS_THRESHOLD} photos",
            f"more than {s.STALE_LISTING_THRESHOLD_DAYS} days ago",
            f"area over {MAX_AREA_SQM} m²",
            f"more than {MAX_BEDROOMS} bedrooms",
            f"at least {s.PRICE_GAP_MIN_SAMPLE} listings",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, html)
