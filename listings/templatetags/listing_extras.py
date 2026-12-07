from django import template

register = template.Library()


@register.filter
def rule_label(code):
    return str(code).replace("_", " ").capitalize()
