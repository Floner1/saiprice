from decimal import ROUND_HALF_UP, Decimal

from django import template

from listings.ml.dataset import MAX_AREA_SQM, MAX_BEDROOMS
from listings.models import PREDICTED_TYPES
from listings.views import STATUS_CHOICES

register = template.Library()


@register.filter
def rule_label(code):
    """The card's words for a rule, so a reader who clicks "Below estimate" finds it here too."""
    return dict(STATUS_CHOICES).get(code) or str(code).replace("_", " ").capitalize()


@register.filter
def no_estimate(property_type):
    """"No estimate for land" for a type the model never prices, "" for one it does."""
    if property_type in PREDICTED_TYPES:
        return ""
    return f"No estimate for {'land' if property_type == 'land' else f'{property_type}s'}"


@register.filter
def estimate_text(listing):
    """The detail page's estimate line. Scoring skips a row past either cap, so it is not pending."""
    if text := no_estimate(listing.property_type):
        return text
    if (listing.area_sqm or 0) > MAX_AREA_SQM or (listing.bedrooms or 0) > MAX_BEDROOMS:
        return "No estimate for a property this large"
    return listing.predicted_price_display or "pending"


@register.filter
def price_change(change):
    """A price_history change as "down 4%", "up 4%" or "down less than 1%"."""
    pct = abs(change) * 100
    size = "less than 1" if pct < Decimal("0.5") else pct.quantize(Decimal(1), ROUND_HALF_UP)
    return f"{'down' if change < 0 else 'up'} {size}%"
