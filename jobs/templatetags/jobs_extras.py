from django import template
from django.utils import timezone
from django.utils.formats import date_format

register = template.Library()


@register.filter
def duration(value, unit='m'):
    """Minutes (or seconds, with unit "s") as "42m" or "2h 05m"; '' if unknown."""
    if value in (None, ''):
        return ''
    minutes = round(int(value) / 60) if unit == 's' else int(value)
    hours, minutes = divmod(max(minutes, 0), 60)
    return f'{hours}h {minutes:02d}m' if hours else f'{minutes}m'


@register.filter
def clock(value):
    """A time as "2:45 PM" if it is today, else "Thu 2:45 PM"; '' if None."""
    if not value:
        return ''
    value = timezone.localtime(value)
    same_day = value.date() == timezone.localdate()
    return date_format(value, 'g:i A' if same_day else 'D g:i A')
