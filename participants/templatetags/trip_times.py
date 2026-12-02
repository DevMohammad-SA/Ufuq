"""Trip clock display only: never alter stored times or frozen snapshots."""
from datetime import time

from django import template
from django.utils.dateparse import parse_time

register = template.Library()


@register.filter
def trip_time_12h(value):
    """Render an ISO clock/time as 12-hour Arabic; keep nonzero precision."""
    if isinstance(value, str):
        try:
            value = parse_time(value)
        except (ValueError, TypeError):
            return ""
    if not isinstance(value, time):
        return ""
    hour = value.hour % 12 or 12
    seconds = f":{value.second:02d}" if value.second or value.microsecond else ""
    fraction = f".{value.microsecond:06d}".rstrip("0") if value.microsecond else ""
    period = "ص" if value.hour < 12 else "م"
    return f"{hour}:{value.minute:02d}{seconds}{fraction} {period}"
