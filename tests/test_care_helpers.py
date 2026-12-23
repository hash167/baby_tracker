"""Clock, diaper, and quick-log helpers. Synthetic data only."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models
from django.utils import timezone as dj_timezone

from tests.helpers import make_household
from tracker.clock import ensure_aware, reject_if_too_far_future, require_key
from tracker.days import local_date, local_day_bounds
from tracker.diapers import (
    create_diaper,
    diaper_bits,
    flags_for,
    type_from_flags,
    update_diaper,
)
from tracker.exceptions import VersionConflict
from tracker.models import AuditEntry, BabyProfile, Event
from tracker.quicklog import create_pump, create_sleep, end_after

pytestmark = pytest.mark.django_db
UTC = timezone.utc
WHEN = datetime(2026, 6, 15, 15, tzinfo=UTC)


def test_clock_and_local_day_helpers():
    assert require_key('  abc  ') == 'abc'
    with pytest.raises(ValidationError, match='Missing idempotency key'):
        require_key('')
    with pytest.raises(ValidationError, match='too long'):
        require_key('k' * 81)
    naive = datetime(2026, 6, 15, 15)
    for bad_time in (naive, WHEN.date(), '2026-06-15T15:00:00Z', None):
        with pytest.raises(ValidationError):
            ensure_aware(bad_time, 'occurred_at')
    with pytest.raises(ValidationError):
        reject_if_too_far_future(naive, now=WHEN)
    reject_if_too_far_future(WHEN + timedelta(seconds=30), now=WHEN)
    with pytest.raises(ValidationError):
        reject_if_too_far_future(WHEN + timedelta(hours=1), now=WHEN)
    start, end = local_day_bounds(WHEN.date(), 'UTC')
    assert start <= WHEN < end and local_date(WHEN, 'UTC') == WHEN.date()


def test_diaper_create_replay_update_and_audit(caplog):
    household, baby, actor = make_household()
    sibling = BabyProfile(household=household, name='Sibling')
    sibling.save(actor=actor)
    note = 'NoteTokenZz91'
    kwargs = dict(actor=actor, baby=baby, occurred_at=WHEN, notes=note)
    event, replay = create_diaper(
        **kwargs, diaper_type='both', idempotency_key='d1', texture='solid', now=WHEN
    )
    again, replayed = create_diaper(
        **kwargs, diaper_type='wet', idempotency_key='d1', now=WHEN
    )
    assert replay is False and replayed is True and again.pk == event.pk
    assert event.archive['dirty_texture'] == 'solid'
    assert (
        flags_for('both')['dirty']
        and type_from_flags(wet=True, dirty=0, dry=0) == 'wet'
    )
    with pytest.raises(ValidationError, match='Dry cannot be combined'):
        type_from_flags(wet=True, dirty=False, dry=True)
    with pytest.raises(ValidationError, match='Dry cannot be combined'):
        type_from_flags(wet=False, dirty=True, dry=True)

    assert diaper_bits(event) == ['Solid']
    event.archive = 'unexpected'
    assert diaper_bits(event) == []
    event.refresh_from_db()

    history = list(event.history())
    assert history[0].actor_id == actor.pk and history[0].seq is not None
    assert history[0].action == AuditEntry.Action.CREATE
    updated = update_diaper(
        actor=actor,
        event=event,
        diaper_type='dirty',
        occurred_at=WHEN,
        notes=note,
        expected_version=event.version,
        texture='runny',
        replace_detail=True,
        now=WHEN,
    )
    assert updated.diaper_type == 'dirty' and updated.history().count() == 2

    with pytest.raises(ValidationError, match='different baby'):
        create_diaper(
            actor=actor,
            baby=sibling,
            diaper_type='wet',
            occurred_at=WHEN,
            notes='',
            idempotency_key='d1',
            now=WHEN,
        )

    with pytest.raises(ValidationError):
        create_diaper(**kwargs, diaper_type='nope', idempotency_key='bad', now=WHEN)
    with pytest.raises(ValidationError):
        create_diaper(
            actor=actor,
            baby=baby,
            diaper_type='dry',
            occurred_at=dj_timezone.now() + timedelta(hours=3),
            notes='',
            idempotency_key='future',
        )

    purged, _ = create_diaper(
        actor=actor,
        baby=baby,
        diaper_type='wet',
        occurred_at=WHEN,
        notes='',
        idempotency_key='d-purged',
        now=WHEN,
    )
    models.QuerySet.delete(Event.all_objects.filter(pk=purged.pk))
    with pytest.raises(ValidationError, match='deleted entry'):
        create_diaper(
            actor=actor,
            baby=baby,
            diaper_type='wet',
            occurred_at=WHEN,
            notes='',
            idempotency_key='d-purged',
            now=WHEN,
        )

    with patch.object(Event, 'save', side_effect=IntegrityError('other constraint')):
        with pytest.raises(IntegrityError, match='other constraint'):
            create_diaper(
                actor=actor,
                baby=baby,
                diaper_type='wet',
                occurred_at=WHEN,
                notes='',
                idempotency_key='d-db-err',
                now=WHEN,
            )

    pump, _ = create_pump(
        actor=actor,
        baby=baby,
        volume='10',
        occurred_at=WHEN,
        idempotency_key='p-not-diaper',
        now=WHEN,
    )
    with pytest.raises(ValidationError, match='not a diaper entry'):
        update_diaper(
            actor=actor,
            event=pump,
            diaper_type='wet',
            occurred_at=WHEN,
            notes='',
            expected_version=pump.version,
            now=WHEN,
        )

    # Non-dict archive does not crash replace_detail=True.
    legacy = Event(
        baby=baby,
        kind=Event.Kind.DIAPER,
        diaper_type='dirty',
        occurred_at=WHEN,
        archive=['legacy'],
    )
    legacy.save(actor=actor)
    legacy = update_diaper(
        actor=actor,
        event=legacy,
        diaper_type='wet',
        occurred_at=WHEN,
        notes='',
        expected_version=legacy.version,
        replace_detail=True,
        now=WHEN,
    )
    assert legacy.archive is None

    # Clearing diaper details preserves unrelated archive keys.
    extra = Event(
        baby=baby,
        kind=Event.Kind.DIAPER,
        diaper_type='dirty',
        occurred_at=WHEN,
        archive={
            'legacy_key': 'keep',
            'dirty_texture': 'solid',
            'dirty_color': 'brown',
        },
    )
    extra.save(actor=actor)
    extra = update_diaper(
        actor=actor,
        event=extra,
        diaper_type='wet',
        occurred_at=WHEN,
        notes='',
        expected_version=extra.version,
        replace_detail=True,
        now=WHEN,
    )
    assert extra.archive == {'legacy_key': 'keep'}

    # Switching away from dirty with replace_detail=False clears dirty details.
    dirty_to_wet, _ = create_diaper(
        actor=actor,
        baby=baby,
        diaper_type='dirty',
        occurred_at=WHEN,
        notes='',
        idempotency_key='d-dirty-to-wet',
        texture='solid',
        color='brown',
        now=WHEN,
    )
    dirty_to_wet = update_diaper(
        actor=actor,
        event=dirty_to_wet,
        diaper_type='wet',
        occurred_at=WHEN,
        notes='',
        expected_version=dirty_to_wet.version,
        replace_detail=False,
        now=WHEN,
    )
    assert dirty_to_wet.archive is None

    # Failed save restores in-memory fields on the passed-in event.
    before = (
        dirty_to_wet.diaper_type,
        dirty_to_wet.occurred_at,
        dirty_to_wet.notes,
        dirty_to_wet.archive,
    )
    with pytest.raises(VersionConflict):
        update_diaper(
            actor=actor,
            event=dirty_to_wet,
            diaper_type='dirty',
            occurred_at=WHEN + timedelta(seconds=10),
            notes='changed',
            expected_version=dirty_to_wet.version + 99,
            texture='runny',
            replace_detail=True,
            now=WHEN,
        )
    assert (
        dirty_to_wet.diaper_type,
        dirty_to_wet.occurred_at,
        dirty_to_wet.notes,
        dirty_to_wet.archive,
    ) == before

    assert Event.objects.filter(kind=Event.Kind.DIAPER).count() == 4
    assert note not in caplog.text


def test_quicklog_pump_sleep_and_end_after():
    household, baby, actor = make_household()
    sibling = BabyProfile(household=household, name='Sibling')
    sibling.save(actor=actor)
    pump, replay = create_pump(
        actor=actor,
        baby=baby,
        volume='80',
        occurred_at=WHEN,
        idempotency_key='p1',
        now=WHEN,
    )
    again, replayed = create_pump(
        actor=actor,
        baby=baby,
        volume='10',
        occurred_at=WHEN,
        idempotency_key='p1',
        now=WHEN,
    )
    assert replay is False and replayed is True and again.pk == pump.pk
    assert pump.archive['volume_ml'] == 80
    with pytest.raises(ValidationError, match='different baby'):
        create_pump(
            actor=actor,
            baby=sibling,
            volume='10',
            occurred_at=WHEN,
            idempotency_key='p1',
            now=WHEN,
        )

    blank, _ = create_pump(
        actor=actor,
        baby=baby,
        volume='',
        occurred_at=WHEN,
        idempotency_key='p2',
        now=WHEN,
    )
    assert blank.archive['volume_ml'] is None
    for bad_volume in ('-1', 'nan', 'inf', '-inf'):
        with pytest.raises(ValidationError):
            create_pump(
                actor=actor,
                baby=baby,
                volume=bad_volume,
                occurred_at=WHEN,
                idempotency_key=f'p-bad-{bad_volume}',
                now=WHEN,
            )

    sleep, _ = create_sleep(
        actor=actor,
        baby=baby,
        occurred_at=WHEN,
        ended_at=WHEN + timedelta(minutes=40),
        idempotency_key='s1',
        notes='nap',
        now=WHEN + timedelta(minutes=40),
    )
    assert sleep.sleep_active is False and sleep.archive['duration_seconds'] == 2400
    assert sleep.history().get().actor_id == actor.pk

    models.QuerySet.delete(Event.all_objects.filter(pk=sleep.pk))
    with pytest.raises(ValidationError, match='deleted entry'):
        create_sleep(
            actor=actor,
            baby=baby,
            occurred_at=WHEN,
            ended_at=WHEN + timedelta(minutes=40),
            idempotency_key='s1',
            now=WHEN + timedelta(minutes=40),
        )

    with patch.object(Event, 'save', side_effect=IntegrityError('sleep db error')):
        with pytest.raises(IntegrityError, match='sleep db error'):
            create_sleep(
                actor=actor,
                baby=baby,
                occurred_at=WHEN,
                ended_at=None,
                idempotency_key='s-db-err',
                now=WHEN,
            )

    assert end_after(WHEN, '15') == WHEN + timedelta(minutes=15)
    assert end_after(WHEN, '') is None
    for bad_minutes in ('-1', 'nan', 'inf', '-inf', '1e20'):
        with pytest.raises(ValidationError):
            end_after(WHEN, bad_minutes)
    with pytest.raises(ValidationError):
        create_sleep(
            actor=actor,
            baby=baby,
            occurred_at=WHEN,
            ended_at=WHEN - timedelta(minutes=1),
            idempotency_key='s2',
            now=WHEN,
        )
