"""Clear an open timer before a soft delete.

The partial unique indexes ignore deleted rows. Clearing the open flag as
well means a restore cannot collide with a timer started after the delete.

Event writes go through `Event.save(actor=...)` so append-only audit rows
keep `actor_id` and `seq`. Open feed segments close through
`FeedingSegment.save()` so the PR #62 check constraints still run.
"""

from __future__ import annotations

from django.utils import timezone

from tracker.extra_models import FeedingSegment
from tracker.feeds import OPEN_STATES, segment_seconds
from tracker.models import Event
from tracker.pumps import OPEN as PUMP_OPEN
from tracker.pumps import pump_elapsed


def clear_open_timer(event, *, actor, expected_version):
    """Return `(event, wrote)`. `wrote` is true when a save bumped the version."""
    now = timezone.now()
    if event.kind == Event.Kind.SLEEP and event.sleep_active:
        end = now if now >= event.occurred_at else event.occurred_at
        elapsed = max(int((end - event.occurred_at).total_seconds()), 0)
        event.sleep_active = False
        archive = dict(event.archive or {})
        archive['duration_seconds'] = elapsed
        archive['ended_at'] = end.isoformat()
        archive['stopped_on_delete'] = True
        event.archive = archive
        event.save(actor=actor, expected_version=expected_version)
        event.refresh_from_db()
        return event, True
    if event.kind == Event.Kind.FEED and event.feed_state in OPEN_STATES:
        end = now if now >= event.occurred_at else event.occurred_at
        _close_open_segment(event, end)
        left, right = segment_seconds(event, now=end)
        event.feed_state = Event.FeedState.FINISHED
        event.feed_ended_at = end
        event.left_seconds = left
        event.right_seconds = right
        archive = dict(event.archive or {})
        archive['stopped_on_delete'] = True
        event.archive = archive
        event.save(actor=actor, expected_version=expected_version)
        event.refresh_from_db()
        return event, True
    if event.kind == Event.Kind.PUMP and event.feed_state in PUMP_OPEN:
        end = now if now >= event.occurred_at else event.occurred_at
        left, right, total, _running = pump_elapsed(event, now=end)
        archive = dict(event.archive or {})
        archive['left_seconds'] = left
        archive['right_seconds'] = right
        archive['total_seconds'] = total
        archive['running'] = ''
        archive['running_since'] = None
        archive['stopped_on_delete'] = True
        event.archive = archive
        event.left_seconds = left
        event.right_seconds = right
        event.feed_state = Event.FeedState.FINISHED
        event.feed_ended_at = end
        event.save(actor=actor, expected_version=expected_version)
        event.refresh_from_db()
        return event, True
    return event, False


def _close_open_segment(session, when):
    segment = (
        FeedingSegment.objects.select_for_update()
        .filter(session=session, ended_at__isnull=True)
        .first()
    )
    if segment is None:
        return None
    if when < segment.started_at:
        when = segment.started_at
    segment.ended_at = when
    segment.save()
    return segment
