"""Care fields, choices, and open-sleep / feeding-segment constraints."""

from datetime import datetime, timedelta, timezone

import pytest
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.utils import IntegrityError

from tests.factories import CaregiverFactory
from tracker.extra_models import FeedingSegment
from tracker.models import BabyProfile, Event, Household

pytestmark = pytest.mark.django_db
UTC = timezone.utc
T0 = datetime(2026, 6, 15, 15, tzinfo=UTC)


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
    )
    diaper.refresh_from_db()
    assert diaper.diaper_type == Event.DiaperType.BOTH
    assert diaper.archive == {'texture': 'solid'}
    kinds = 'feed bottle pump sleep solids baby_first'.split()
    for kind in kinds:
        assert _event(user, baby, kind=kind).kind == kind

    with pytest.raises(ValidationError):
        Event(baby=baby, occurred_at=T0, kind='not-a-kind').save(actor=user)
    with pytest.raises(ValidationError, match='Duration cannot be negative'):
        Event(baby=baby, occurred_at=T0, kind=Event.Kind.FEED, left_seconds=-1).save(
            actor=user
        )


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
    with pytest.raises(IntegrityError), transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO tracker_event (
                    id, version, created_at, updated_at, created_by_id,
                    updated_by_id, household_id, baby_id, occurred_at,
                    recorded_at, source_system, source_activity_id, kind,
                    sleep_active
                )
                SELECT gen_random_uuid(), 1, NOW(), NOW(), created_by_id,
                       updated_by_id, household_id, baby_id, occurred_at,
                       recorded_at, '', '', 'sleep', TRUE
                FROM tracker_event WHERE id = %s
                """,
                [replacement.pk],
            )


def test_feeding_segment_constraints():
    user = CaregiverFactory()
    feed = _event(user, _baby(user), kind=Event.Kind.FEED, start_side=Event.Side.LEFT)
    open_segment = FeedingSegment.objects.create(
        session=feed, side=Event.Side.LEFT, started_at=T0
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        FeedingSegment.objects.create(
            session=feed, side=Event.Side.RIGHT, started_at=T0
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        FeedingSegment.objects.create(
            session=feed, side='right', started_at=T0, ended_at=T0 - timedelta(1)
        )
    open_segment.ended_at = T0 + timedelta(minutes=8)
    open_segment.save()
    FeedingSegment.objects.create(
        session=feed, side=Event.Side.RIGHT, started_at=T0 + timedelta(minutes=8)
    )
    assert feed.segments.count() == 2
