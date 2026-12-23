from datetime import date, datetime, timedelta

from django import template
from django.utils import timezone

from tracker.diapers import DIAPER_LABELS, DIAPER_MARKS, diaper_bits

register = template.Library()


def _day_phrase(day, today) -> str:
    if day == today:
        return 'Today'
    if day == today - timedelta(days=1):
        return 'Yesterday'
    return f'{day.strftime("%a %b")} {day.day}'


def _clock(local: datetime) -> str:
    hour = str(int(local.strftime('%I')))
    return f'{hour}:{local.strftime("%M")} {local.strftime("%p")}'


@register.filter
def local_day(instant):
    if not isinstance(instant, datetime):
        return instant
    return timezone.localtime(instant).date()


@register.filter
def day_heading(day):
    if isinstance(day, datetime):
        day = timezone.localtime(day).date()
    if not isinstance(day, date):
        return day
    today = timezone.localtime(timezone.now()).date()
    dated = f'{day.strftime("%a %b")} {day.day}'
    phrase = _day_phrase(day, today)
    if phrase in ('Today', 'Yesterday'):
        return f'{phrase}, {dated}'
    return dated


@register.filter
def when_label(instant):
    if not isinstance(instant, datetime):
        return ''
    local = timezone.localtime(instant)
    today = timezone.localtime(timezone.now()).date()
    phrase = _day_phrase(local.date(), today)
    clock = _clock(local)
    if phrase in ('Today', 'Yesterday'):
        return f'{phrase} {clock}'
    return f'{phrase} · {clock}'


@register.filter
def diaper_label(value):
    if value is None or value == '':
        return ''
    return DIAPER_LABELS.get(str(value), str(value))


@register.filter
def diaper_mark(value):
    return DIAPER_MARKS.get(str(value or ''), '')


@register.simple_tag
def diaper_choices():
    return [
        {'value': key, 'label': label, 'mark': DIAPER_MARKS[key]}
        for key, label in DIAPER_LABELS.items()
    ]


@register.filter
def diaper_detail(event):
    return ' · '.join(diaper_bits(event))


@register.filter
def ago(delta):
    if delta is None:
        return '—'
    total = max(int(delta.total_seconds()), 0)
    minutes, _secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'{hours}h {minutes}m'
    return f'{minutes}m'
