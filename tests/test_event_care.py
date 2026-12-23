"""Care fields, choices, and open-sleep / feeding-segment constraints."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.utils import IntegrityError

from tests.factories import CaregiverFactory
from tracker.audit import json_value
from tracker.extra_models import FeedingSegment
from tracker.models import BabyProfile, Event, Household

pytestmark = pytest.mark.django_db
UTC = timezone.utc
T0 = datetime(2026, 6, 15, 15, tzinfo=UTC)

EVENT_COPY_COLUMNS = """
    id, version, created_at, updated_at, created_by_id,
    updated_by_id, household_id, baby_id, occurred_at,
    recorded_at, source_system, source_activity_id, kind,
    diaper_type, notes, feed_state, feed_source, feed_ended_at,
    left_seconds, right_seconds, start_side, end_side,
    totals_overridden, attributed_name, attributed_to_id,
    import_fingerprint, photo_names, archive, sleep_active
"""


def _constraint_name(exc: IntegrityError) -> str:
    cause = exc.__cause__
    return getattr(getattr(cause, 'diag', None), 'constraint_name', '') or ''


def _raw_insert_event_copy(source_id, **overrides) -> None:
    defaults = {
        'kind': 'kind',
        'diaper_type': 'diaper_type',
        'feed_state': 'feed_state',
        'feed_source': 'feed_source',
        'feed_ended_at': 'feed_ended_at',
        'left_seconds': 'left_seconds',
        'right_seconds': 'right_seconds',
        'start_side': 'start_side',
        'end_side': 'end_side',
        'sleep_active': 'sleep_active',
    }
    params = []
    select_exprs = {}
    for col, fallback in defaults.items():
        if col in overrides:
            select_exprs[col] = '%s'
            params.append(overrides[col])
        else:
            select_exprs[col] = fallback
    params.append(source_id)
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            INSERT INTO tracker_event ({EVENT_COPY_COLUMNS})
            SELECT gen_random_uuid(), 1, NOW(), NOW(), created_by_id,
                   updated_by_id, household_id, baby_id, occurred_at,
                   recorded_at, '', '', {select_exprs['kind']},
                   {select_exprs['diaper_type']}, notes,
                   {select_exprs['feed_state']}, {select_exprs['feed_source']},
                   {select_exprs['feed_ended_at']}, {select_exprs['left_seconds']},
                   {select_exprs['right_seconds']}, {select_exprs['start_side']},
                   {select_exprs['end_side']}, totals_overridden,
                   attributed_name, attributed_to_id, import_fingerprint,
                   photo_names, archive, {select_exprs['sleep_active']}
            FROM tracker_event WHERE id = %s
            """,  # nosec B608
            params,
        )


def _baby(actor, household=None, name='Synthetic baby'):
    if household is None:
        household = Household(name='Synthetic household', timezone='UTC')
        household.save(actor=actor)
    baby = BabyProfile(household=household, name=name)
    baby.save(actor=actor)
    return baby


def _event(actor, baby, **kwargs):
    event = Event(baby=baby, occurred_at=kwargs.pop('occurred_at', T0), **kwargs)
    event.save(actor=actor)
    return event


def test_care_fields_choices_and_validation():
    user = CaregiverFactory()
    baby = _baby(user)
    plain = _event(user, baby)
    assert plain.kind == Event.Kind.EVENT
    assert plain.diaper_type == '' and plain.notes == ''
    assert plain.sleep_active is False and plain.archive is None
    assert plain.photo_names == []

    diaper = _event(
        user,
        baby,
        kind=Event.Kind.DIAPER,
        diaper_type=Event.DiaperType.BOTH,
        notes='synthetic note',
        archive={'texture': 'solid'},
        photo_names=['one.jpg'],
    )
    diaper.refresh_from_db()
    assert diaper.diaper_type == Event.DiaperType.BOTH
    assert diaper.archive == {'texture': 'solid'}
    assert diaper.photo_names == ['one.jpg']
    history = list(diaper.history())
    assert history[-1].changes['archive']['after'] == {'texture': 'solid'}
    assert history[-1].changes['photo_names']['after'] == ['one.jpg']

    for kind in ('feed', 'bottle', 'pump', 'sleep', 'solids', 'baby_first'):
        assert _event(user, baby, kind=kind).kind == kind

    invalid_fields = (
        {'kind': 'not-a-kind'},
        {'kind': Event.Kind.DIAPER, 'diaper_type': 'Wet'},
        {'kind': Event.Kind.FEED, 'feed_state': 'Active'},
        {'kind': Event.Kind.FEED, 'feed_source': 'Stopwatch'},
        {'kind': Event.Kind.FEED, 'start_side': 'lefty'},
        {'kind': Event.Kind.FEED, 'end_side': 'RIGHT'},
    )
    for kwargs in invalid_fields:
        with pytest.raises(ValidationError):
            Event(baby=baby, occurred_at=T0, **kwargs).save(actor=user)

    with pytest.raises(ValidationError, match='Duration cannot be negative'):
        Event(baby=baby, occurred_at=T0, kind=Event.Kind.FEED, left_seconds=-1).save(
            actor=user
        )
    with pytest.raises(ValidationError, match='Duration cannot be negative'):
        Event(baby=baby, occurred_at=T0, kind=Event.Kind.FEED, right_seconds=-1).save(
            actor=user
        )
    with pytest.raises(ValidationError, match='Feed end cannot be before start'):
        Event(
            baby=baby,
            occurred_at=T0,
            kind=Event.Kind.FEED,
            feed_ended_at=T0 - timedelta(minutes=1),
        ).save(actor=user)


def test_event_db_check_constraints():
    user = CaregiverFactory()
    base = _event(user, _baby(user), kind=Event.Kind.FEED)
    cases = [
        ({'diaper_type': 'Wet'}, 'event_diaper_type_valid'),
        ({'feed_state': 'Active'}, 'event_feed_state_valid'),
        ({'feed_source': 'Stopwatch'}, 'event_feed_source_valid'),
        ({'start_side': 'lefty'}, 'event_start_side_valid'),
        ({'end_side': 'RIGHT'}, 'event_end_side_valid'),
        ({'left_seconds': -1}, 'event_left_seconds_nonneg'),
        ({'right_seconds': -1}, 'event_right_seconds_nonneg'),
        (
            {'feed_ended_at': T0 - timedelta(seconds=1)},
            'event_feed_end_not_before_start',
        ),
    ]
    for overrides, expected in cases:
        with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
            _raw_insert_event_copy(base.pk, **overrides)
        assert _constraint_name(exc_info.value) == expected


def test_one_open_sleep_per_baby():
    user = CaregiverFactory()
    baby = _baby(user)
    sibling = _baby(user, baby.household, name='Synthetic sibling')
    first = _event(user, baby, kind=Event.Kind.SLEEP, sleep_active=True)
    with pytest.raises(ValidationError):
        _event(user, baby, kind=Event.Kind.SLEEP, sleep_active=True)
    _event(user, baby, kind=Event.Kind.SLEEP, sleep_active=False)
    _event(user, sibling, kind=Event.Kind.SLEEP, sleep_active=True)
    first.delete(actor=user)
    replacement = _event(user, baby, kind=Event.Kind.SLEEP, sleep_active=True)
    with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
        _raw_insert_event_copy(replacement.pk, kind='sleep', sleep_active=True)
    assert _constraint_name(exc_info.value) == 'one_open_sleep_per_baby'


def test_one_open_feed_per_baby():
    user = CaregiverFactory()
    baby = _baby(user)
    sibling = _baby(user, baby.household, name='Synthetic sibling')
    first = _event(
        user,
        baby,
        kind=Event.Kind.FEED,
        feed_state=Event.FeedState.ACTIVE,
        feed_source=Event.FeedSource.TIMER,
    )
    for state in (Event.FeedState.ACTIVE, Event.FeedState.PAUSED):
        with pytest.raises(ValidationError):
            _event(
                user,
                baby,
                kind=Event.Kind.FEED,
                feed_state=state,
                feed_source=Event.FeedSource.TIMER,
            )
    _event(
        user,
        baby,
        kind=Event.Kind.FEED,
        feed_state=Event.FeedState.FINISHED,
        feed_source=Event.FeedSource.MANUAL,
    )
    _event(
        user,
        sibling,
        kind=Event.Kind.FEED,
        feed_state=Event.FeedState.ACTIVE,
        feed_source=Event.FeedSource.TIMER,
    )
    first.delete(actor=user)
    replacement = _event(
        user,
        baby,
        kind=Event.Kind.FEED,
        feed_state=Event.FeedState.PAUSED,
        feed_source=Event.FeedSource.TIMER,
    )
    for state in (Event.FeedState.ACTIVE, Event.FeedState.PAUSED):
        with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
            _raw_insert_event_copy(replacement.pk, kind='feed', feed_state=state)
        assert _constraint_name(exc_info.value) == 'one_open_feed_per_baby'


def test_attributed_to_allows_user_deletion():
    actor = CaregiverFactory(username='synth_care_actor')
    attributed = CaregiverFactory(username='synth_care_attributed')
    event = _event(
        actor,
        _baby(actor),
        kind=Event.Kind.DIAPER,
        diaper_type=Event.DiaperType.WET,
        attributed_to=attributed,
        attributed_name='Original Caregiver',
    )
    attributed.delete()
    event.refresh_from_db()
    assert event.attributed_to_id is None
    assert event.attributed_name == 'Original Caregiver'
    assert event.history().count() == 1


def test_feeding_segment_constraints():
    user = CaregiverFactory()
    baby = _baby(user)
    diaper = _event(
        user, baby, kind=Event.Kind.DIAPER, diaper_type=Event.DiaperType.WET
    )
    manual_feed = _event(
        user, baby, kind=Event.Kind.FEED, feed_source=Event.FeedSource.MANUAL
    )
    deleted_feed = _event(
        user, baby, kind=Event.Kind.FEED, feed_source=Event.FeedSource.TIMER
    )
    deleted_feed.delete(actor=user)
    feed = _event(
        user,
        baby,
        kind=Event.Kind.FEED,
        feed_state=Event.FeedState.ACTIVE,
        feed_source=Event.FeedSource.TIMER,
        start_side=Event.Side.LEFT,
    )

    for invalid_session in (diaper, manual_feed, deleted_feed):
        with pytest.raises(ValidationError):
            FeedingSegment.objects.create(
                session=invalid_session, side=Event.Side.LEFT, started_at=T0
            )
    with pytest.raises(ValidationError):
        FeedingSegment.objects.create(session=feed, side='invalid', started_at=T0)
    naive = datetime(2026, 6, 15, 15)
    with pytest.raises(ValidationError):
        FeedingSegment.objects.create(
            session=feed, side=Event.Side.LEFT, started_at=naive
        )
    with pytest.raises(ValidationError):
        FeedingSegment.objects.create(
            session=feed, side=Event.Side.LEFT, started_at=T0, ended_at=naive
        )

    open_segment = FeedingSegment.objects.create(
        session=feed, side=Event.Side.LEFT, started_at=T0
    )
    with pytest.raises(ValidationError):
        FeedingSegment.objects.create(
            session=feed, side=Event.Side.RIGHT, started_at=T0
        )
    with pytest.raises(ValidationError):
        FeedingSegment.objects.create(
            session=feed, side='right', started_at=T0, ended_at=T0 - timedelta(1)
        )

    # Verify the DB constraints directly via raw SQL.
    raw_cases = [
        (Event.Side.RIGHT, T0, None, 'one_open_segment_per_session'),
        ('invalid', T0, T0 + timedelta(minutes=1), 'segment_side_valid'),
        ('right', T0, T0 - timedelta(seconds=1), 'segment_end_not_before_start'),
    ]
    for side, start, end, expected in raw_cases:
        with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO tracker_feedingsegment
                        (id, session_id, side, started_at, ended_at)
                    VALUES (gen_random_uuid(), %s, %s, %s, %s)
                    """,
                    [feed.pk, side, start, end],
                )
        assert _constraint_name(exc_info.value) == expected

    open_segment.ended_at = T0 + timedelta(minutes=8)
    open_segment.save()
    FeedingSegment.objects.create(
        session=feed, side=Event.Side.RIGHT, started_at=T0 + timedelta(minutes=8)
    )
    assert feed.segments.count() == 2


def test_audit_json_value_handles_nested_structures():
    sample_id = uuid4()
    payload = {
        'when': T0,
        'items': (sample_id, {'ok': True}),
    }
    assert json_value(payload) == {
        'when': T0.isoformat(),
        'items': [str(sample_id), {'ok': True}],
    }
    with pytest.raises(ValueError, match='naive datetime'):
        json_value({'nested': [datetime(2026, 6, 15, 15)]})
