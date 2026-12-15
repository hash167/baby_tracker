"""Clear an open timer before a soft delete.

The partial unique indexes ignore deleted rows. Clearing the open flag as
well means a restore cannot collide with a timer started after the delete.
"""

from __future__ import annotations

from django.utils import timezone

from tracker.extra_models import FeedingSegment
from tracker.feeds import segment_seconds
from tracker.models import Event
from tracker.pumps import pump_elapsed

OPEN_FEED = (Event.FeedState.ACTIVE, Event.FeedState.PAUSED)


def clear_open_timer(event, *, actor, expected_version):
    """Return `(event, wrote)`. `wrote` is true when a save bumped the version."""
    now = timezone.now()
    if event.kind == Event.Kind.SLEEP and event.sleep_active:
        elapsed = max(int((now - event.occurred_at).total_seconds()), 0)
        event.sleep_active = False
        event.archive = {
            'duration_seconds': elapsed,
            'ended_at': now.isoformat(),
        }
        event.save(actor=actor, expected_version=expected_version)
        event.refresh_from_db()
        return event, True
    if event.kind == Event.Kind.FEED and event.feed_state in OPEN_FEED:
        FeedingSegment.objects.filter(session=event, ended_at__isnull=True).update(
            ended_at=now
        )
        left, right = segment_seconds(event, now=now)
        event.feed_state = Event.FeedState.FINISHED
        event.feed_ended_at = now
        event.left_seconds = left
        event.right_seconds = right
        event.save(actor=actor, expected_version=expected_version)
        event.refresh_from_db()
        return event, True
    if event.kind == Event.Kind.PUMP and event.feed_state in OPEN_FEED:
        left, right, total, _running = pump_elapsed(event, now=now)
        archive = dict(event.archive or {})
        archive['left_seconds'] = left
        archive['right_seconds'] = right
        archive['total_seconds'] = total
        archive['running'] = ''
        archive['running_since'] = None
        event.archive = archive
        event.left_seconds = left
        event.right_seconds = right
        event.feed_state = Event.FeedState.FINISHED
        event.feed_ended_at = now
        event.save(actor=actor, expected_version=expected_version)
        event.refresh_from_db()
        return event, True
    return event, False
