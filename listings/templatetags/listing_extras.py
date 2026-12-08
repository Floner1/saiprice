from django import template

from listings.views import STATUS_CHOICES

register = template.Library()


@register.filter
def rule_label(code):
    """The card's words for a rule, so a reader who clicks "Below estimate" finds it here too."""
    return dict(STATUS_CHOICES).get(code) or str(code).replace("_", " ").capitalize()
