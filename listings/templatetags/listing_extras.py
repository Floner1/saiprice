from decimal import ROUND_HALF_UP, Decimal

from django import template

from listings.views import STATUS_CHOICES

register = template.Library()


@register.filter
def rule_label(code):
    """The card's words for a rule, so a reader who clicks "Below estimate" finds it here too."""
    return dict(STATUS_CHOICES).get(code) or str(code).replace("_", " ").capitalize()


@register.filter
def price_change(change):
    """A price_history change as "down 4%", "up 4%" or "down less than 1%"."""
    pct = abs(change) * 100
    size = "less than 1" if pct < Decimal("0.5") else pct.quantize(Decimal(1), ROUND_HALF_UP)
    return f"{'down' if change < 0 else 'up'} {size}%"
