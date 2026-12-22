import re
from datetime import date
from decimal import Decimal, InvalidOperation

from bs4 import BeautifulSoup

from ..currency import parse_vnd, parse_vnd_unit
from ..parsers import ParsedListing, RequiredFieldMissing, _parse_area, _parse_int, mask_phones

BASE_URL = "https://alonhadat.com.vn"

# Confirmed from the live homepage nav 2026-07-10; robots.txt permits /can-ban-*
# (only /publish/*, /nha-dat/can-mua/*, /nha-dat/can-thue/* are disallowed).
# sale roots added one at a time, same rollout rule the batdongsan
# crawler used. House and villa added 2026-10-19 (page 1 of each probed live:
# 20 HCMC cards, 0 parse skips). Project land added 2026-12-22, checked on a
# saved page 1: 20 cards, 0 skips, 900 listings over 45 pages. The site
# answers 429 after about 40 search pages and apartments use all of them, so
# run_scraper.ps1 gives land its own day through --types. Still to add:
# /can-ban-dat-tho-cu-dat-o, /can-ban-dat-nong-lam-nghiep and cho-thue-* mirrors.
CATEGORY_ROOTS = {
    "/can-ban-can-ho-chung-cu/ho-chi-minh": ("apartment", "sale"),
    "/can-ban-nha/ho-chi-minh": ("house", "sale"),
    "/can-ban-biet-thu-nha-lien-ke/ho-chi-minh": ("villa", "sale"),
    "/can-ban-dat-nen-lien-ke-dat-du-an/ho-chi-minh": ("land", "sale"),
}

# Breadcrumb category slug -> (property_type, listing_intent), full sale
# taxonomy read live from the homepage nav 2026-07-10; every slug has an
# exact /cho-thue-* rent mirror (also confirmed live), generated below.
# Slugs outside the tracked scope (van-phong, kho-xuong, phong-tro, ...)
# are deliberately unmapped: parse_ldp_extras returns property_type None
# and the caller keeps the value it already has.
BREADCRUMB_CATEGORIES = {
    "/can-ban-nha": ("house", "sale"),
    "/can-ban-nha-trong-hem": ("house", "sale"),
    "/can-ban-nha-mat-tien": ("house", "sale"),
    "/can-ban-biet-thu-nha-lien-ke": ("villa", "sale"),
    "/can-ban-can-ho-chung-cu": ("apartment", "sale"),
    "/can-ban-dat-tho-cu-dat-o": ("land", "sale"),
    "/can-ban-dat-nen-lien-ke-dat-du-an": ("land", "sale"),
    "/can-ban-dat-nong-lam-nghiep": ("land", "sale"),
}
BREADCRUMB_CATEGORIES.update(
    {
        slug.replace("/can-ban-", "/cho-thue-"): (property_type, "rent")
        for slug, (property_type, _) in list(BREADCRUMB_CATEGORIES.items())
    }
)


# A dead LDP URL can return 200 with article.property present while the page
# title reads literally "Trang chủ" and no real listing content is served
# (observed 2026-07-28, 4 of a 5-URL sample). article.property alone is not
# proof of content, so the title is checked too -- otherwise the shell parses
# as a valid zero-photo LDP and gets flagged low_photos.
SOFT_GONE_TITLE = "Trang chủ"


def parse_ldp_extras(html):
    soup = BeautifulSoup(html, "html.parser")
    category = None
    for crumb in soup.select("[itemtype*='Breadcrumb'] a[href]"):
        category = BREADCRUMB_CATEGORIES.get(crumb["href"].rstrip("/"))
        if category:
            break
    # images is [] (not None) only when the LDP's structural anchor
    # (article.property, present on every real LDP regardless of gallery
    # state) parsed but the gallery is empty: null means "no real LDP seen
    # yet" and triggers a re-visit on the next crawl pass, [] means
    # "visited, no photos". Guarding on the gallery selector itself would
    # make a markup redesign indistinguishable from zero photos -- the
    # enrichment gate would mark every visit done and low_photos would
    # mass-flag the source. The page-level anchor is deliberate over the
    # gallery container (batdongsan's convention): whether a photo-less
    # alonhadat LDP keeps an empty container is unconfirmed, and a
    # container guard would retry those rows forever.
    images = None
    soft_gone = False
    anchor = soup.select_one("article.property")
    if anchor:
        name = anchor.select_one("[itemprop='name']")
        soft_gone = name is not None and name.get_text(strip=True) == SOFT_GONE_TITLE
    if anchor and not soft_gone:
        images = []
        for img in soup.select("article.property section.images ul.image-list img"):
            src = img.get("src")
            if src:
                url = f"{BASE_URL}{src}" if src.startswith("/") else src
                if url not in images:
                    images.append(url)
    return {
        "property_type": category[0] if category else None,
        "listing_intent": category[1] if category else None,
        "images": images,
        "soft_gone": soft_gone,
    }


def page_url(root, page):
    return f"{BASE_URL}{root}" if page == 1 else f"{BASE_URL}{root}/trang-{page}"


def parse_srp(html, property_type, listing_intent):
    soup = BeautifulSoup(html, "html.parser")
    listings, skips = [], []
    for card in soup.select("article.property-item"):
        try:
            listings.append(_parse_card(card, property_type, listing_intent))
        except RequiredFieldMissing as exc:
            link = card.select_one("a[itemprop='url']")
            ref = (link.get("href") if link else None) or card.get_text(strip=True)[:80]
            skips.append((ref, exc.field))
    return listings, skips


def _parse_price(card):
    # Returns (price, price_unit). The unit comes from the visible text even
    # when the price itself comes from the microdata content attribute.
    tag = card.select_one("[itemprop='price']")
    if tag is None:
        return None, None
    text = tag.get_text(strip=True)
    if tag.has_attr("content"):
        try:
            # or None: content="0" is how a no-price card would render, not a price
            price = Decimal(tag["content"]) or None
            return price, parse_vnd_unit(text) if price else None
        except InvalidOperation:
            pass
    price = parse_vnd(text)
    return price, parse_vnd_unit(text) if price else None


def _parse_posted_date(card):
    tag = card.select_one("[itemprop='datePosted']")
    if not tag or not tag.has_attr("datetime"):
        return None
    try:
        return date.fromisoformat(tag["datetime"])
    except ValueError:
        return None


def _parse_card(card, property_type, listing_intent):
    link = card.select_one("a[itemprop='url']")
    href = link.get("href") if link else None
    id_match = re.search(r"-(\d+)\.html$", href or "")
    source_id = id_match.group(1) if id_match else None
    url = f"{BASE_URL}{href}" if href and href.startswith("/") else href
    title_tag = card.select_one("[itemprop='name']")
    title = mask_phones(title_tag.get_text(strip=True)) if title_tag else None

    for field_name, value in (("source_id", source_id), ("url", url), ("title", title)):
        if not value:
            raise RequiredFieldMissing(field_name)

    price, price_unit = _parse_price(card)
    area_tag = card.select_one("[itemprop='floorSize'] [itemprop='value']")
    area_sqm = _parse_area(area_tag.get_text(strip=True)) if area_tag else None
    price_per_sqm = (price / area_sqm).quantize(Decimal("1")) if price and area_sqm else None

    bedroom_tag = card.select_one("[itemprop='numberOfBedrooms'] [itemprop='value']")

    vipstar = card.select_one("div[class*='vipstar']")
    vip_type = None
    if vipstar:
        vip_type = next((c for c in vipstar.get("class", []) if c.startswith("vip-")), None)

    # 2025 admin reform: the new-format address (microdata) has no district
    # level, so district comes from the "(cũ)" old-format line via the same
    # second-to-last comma-segment rule as batdongsan; ward is the current
    # official one from addressLocality. Mixed epochs, best available each.
    new_addr_parts = [
        s.get_text(strip=True) for s in card.select(".new-address [itemprop]")
    ]
    address_raw = mask_phones(", ".join(new_addr_parts)) or None
    ward_tag = card.select_one(".new-address [itemprop='addressLocality']")
    ward = ward_tag.get_text(strip=True) if ward_tag else None
    old_addr = card.select_one(".old-address span")
    district = None
    if old_addr:
        parts = [p.strip() for p in old_addr.get_text(strip=True).split(",")]
        district = parts[-2] if len(parts) >= 2 else None

    specs = {}
    for key, selector in (
        ("street_width", ".street-width"),
        ("floors", ".floors"),
        ("size", ".size span"),
    ):
        tag = card.select_one(selector)
        if tag:
            specs[key] = tag.get_text(strip=True)

    # property_type here is the crawled category, provisional only: vip
    # cards can be cross-category injections (seen live 2026-07-10). The
    # crawl confirms it from the listing's own LDP breadcrumb on first
    # insert via parse_ldp_extras, and never overwrites it from the SRP
    # category on later passes.
    fields = {
        "url": url,
        "title": title,
        "property_type": property_type,
        "listing_intent": listing_intent,
        "vip_type": vip_type,
        "price": price,
        "price_unit": price_unit,
        "price_per_sqm": price_per_sqm,
        "area_sqm": area_sqm,
        "bedrooms": _parse_int(bedroom_tag.get_text(strip=True)) if bedroom_tag else None,
        "address_raw": address_raw,
        "district": district,
        "ward": ward,
        "specs_raw": specs or None,
        "posted_date": _parse_posted_date(card),
    }

    return ParsedListing(
        source_site="alonhadat",
        source_id=source_id,
        agent_source_id=link.get("data-memberid") or None,
        expired=False,
        fields=fields,
    )
