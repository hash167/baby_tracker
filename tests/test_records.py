"""Household, baby, event, soft delete, and audit behavior on PostgreSQL."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, timedelta, timezone

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection, transaction
from django.db.utils import DatabaseError, IntegrityError
from django.test.utils import CaptureQueriesContext

from tests.factories import CaregiverFactory
from tracker.db import truncate_audit_history
from tracker.exceptions import DeletedRecord, RecordNotDeleted, VersionConflict
from tracker.models import AuditEntry, BabyProfile, Event, Household

pytestmark = pytest.mark.django_db

UTC = timezone.utc
MARKER = 'synthetic-not-telemetry'


def _users():
    return (
        CaregiverFactory(),
        CaregiverFactory(),
        CaregiverFactory(),
        CaregiverFactory(),
    )


def _household(actor, **kwargs):
    household = Household(
        name=kwargs.pop('name', 'Synthetic household'),
        timezone=kwargs.pop('timezone', 'America/Los_Angeles'),
    )
    household.save(actor=actor)
    return household


def _baby(actor, household, name='Synthetic baby'):
    baby = BabyProfile(household=household, name=name)
    baby.save(actor=actor)
    return baby


def _event(actor, baby, occurred_at, **kwargs):
    event = Event(
        baby=baby,
        occurred_at=occurred_at,
        recorded_at=kwargs.pop('recorded_at', None),
        source_system=kwargs.pop('source_system', ''),
        source_activity_id=kwargs.pop('source_activity_id', ''),
        household_id=kwargs.pop('household_id', None),
    )
    event.save(actor=actor)
    return event


def test_household_rejects_unknown_timezone_and_stores_nothing():
    user = CaregiverFactory()
    for zone in (
        'PST',
        'Not/AZone',
        'America/Los_Angeles ',
        '/etc/localtime',
        '../x',
        'zone.tab',
    ):
        household = Household(name='Synthetic household', timezone=zone)
        with pytest.raises(ValidationError):
            household.save(actor=user)
    assert Household.all_objects.count() == 0


def test_household_can_have_several_babies_with_separate_history():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    first = _baby(user, household, name='Synthetic One')
    second = _baby(user, household, name='Synthetic Two')

    assert list(household.babies.order_by('name').values_list('name', flat=True)) == [
        'Synthetic One',
        'Synthetic Two',
    ]
    first_ids = set(first.history().values_list('pk', flat=True))
    second_ids = set(second.history().values_list('pk', flat=True))
    assert first_ids
    assert first_ids.isdisjoint(second_ids)


@pytest.mark.parametrize(
    'kind',
    ['household', 'baby', 'event'],
)
def test_create_update_delete_and_restore_audit_each_actor(kind):
    creator, editor, deleter, restorer = _users()
    if kind == 'household':
        record = _household(creator, timezone='UTC')
        record.name = 'Synthetic household edited'
    elif kind == 'baby':
        record = _baby(creator, _household(creator, timezone='UTC'))
        record.name = 'Synthetic baby edited'
    else:
        baby = _baby(creator, _household(creator, timezone='UTC'), name=MARKER)
        record = _event(
            creator,
            baby,
            datetime(2026, 6, 15, 15, tzinfo=UTC),
        )
        record.occurred_at = datetime(2026, 6, 15, 16, tzinfo=UTC)

    record.save(actor=editor)
    record.delete(actor=deleter)
    model = type(record)
    assert not model.objects.filter(pk=record.pk).exists()
    assert model.all_objects.filter(pk=record.pk, deleted_at__isnull=False).exists()
    record.restore(actor=restorer)
    assert model.objects.filter(pk=record.pk).exists()

    history = list(record.history())
    assert [(entry.action, entry.actor_id) for entry in history] == [
        (AuditEntry.Action.CREATE, creator.pk),
        (AuditEntry.Action.UPDATE, editor.pk),
        (AuditEntry.Action.DELETE, deleter.pk),
        (AuditEntry.Action.RESTORE, restorer.pk),
    ]
    delete_entry = history[2]
    restore_entry = history[3]
    assert delete_entry.changes['deleted_at']['before'] is None
    assert delete_entry.changes['deleted_at']['after']
    assert restore_entry.changes['deleted_at']['before']
    assert restore_entry.changes['deleted_at']['after'] is None
    for entry in history:
        payload = json.dumps(entry.changes)
        assert creator.email not in payload
        assert creator.username not in payload
        assert MARKER not in str(entry)
        assert MARKER not in repr(entry)


def test_stale_version_raises_and_does_not_audit_or_overwrite():
    creator, editor, _deleter, _restorer = _users()
    baby = _baby(creator, _household(creator, timezone='UTC'), name=MARKER)
    event = _event(creator, baby, datetime(2026, 6, 15, 15, tzinfo=UTC))
    stale = Event.all_objects.get(pk=event.pk)
    event.occurred_at = datetime(2026, 6, 15, 16, tzinfo=UTC)
    event.save(actor=editor, expected_version=1)

    stale.occurred_at = datetime(2026, 6, 15, 17, tzinfo=UTC)
    with pytest.raises(VersionConflict) as caught:
        stale.save(actor=editor, expected_version=1)

    assert caught.value.expected_version == 1
    assert caught.value.current_version == 2
    assert MARKER not in str(caught.value)
    fresh = Event.objects.get(pk=event.pk)
    assert fresh.version == 2
    assert fresh.occurred_at == datetime(2026, 6, 15, 16, tzinfo=UTC)
    assert fresh.history().filter(action=AuditEntry.Action.UPDATE).count() == 1
    assert '2026-06-15T17:00:00' not in json.dumps(
        fresh.history().get(action=AuditEntry.Action.UPDATE).changes
    )


def test_event_save_accepts_household_id_as_a_uuid_string():
    user = CaregiverFactory()
    baby = _baby(user, _household(user, timezone='UTC'))
    event = Event(
        baby=baby,
        household_id=str(baby.household_id),
        occurred_at=datetime(2026, 6, 15, 15, tzinfo=UTC),
    )
    event.save(actor=user)
    event.refresh_from_db()
    assert event.household_id == baby.household_id
    assert event.version == 1


def test_assigning_the_same_household_id_as_a_string_is_a_noop():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    baby = _baby(user, household)
    baby.household_id = str(baby.household_id)
    baby.save(actor=user)
    baby.refresh_from_db()
    assert baby.household_id == household.pk
    assert baby.version == 1
    assert baby.history().filter(action=AuditEntry.Action.UPDATE).count() == 0


def test_assigning_the_same_baby_id_as_a_string_is_a_noop():
    user = CaregiverFactory()
    baby = _baby(user, _household(user, timezone='UTC'))
    event = _event(user, baby, datetime(2026, 6, 15, 15, tzinfo=UTC))
    event.baby_id = str(baby.pk)
    event.save(actor=user)
    event.refresh_from_db()
    assert event.baby_id == baby.pk
    assert event.version == 1
    assert event.history().filter(action=AuditEntry.Action.UPDATE).count() == 0


def test_save_without_changes_does_not_bump_version_or_audit():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    household.save(actor=user)
    household.refresh_from_db()
    assert household.version == 1
    assert household.history().count() == 1


def test_editing_an_event_accepts_a_string_id_for_a_soft_deleted_baby():
    user = CaregiverFactory()
    baby = _baby(user, _household(user, timezone='UTC'))
    event = _event(user, baby, datetime(2026, 6, 15, 15, tzinfo=UTC))
    baby.delete(actor=user)
    event.baby_id = str(baby.pk)
    event.occurred_at = datetime(2026, 6, 15, 16, tzinfo=UTC)
    event.save(actor=user)
    event.refresh_from_db()
    assert event.baby_id == baby.pk
    assert event.occurred_at == datetime(2026, 6, 15, 16, tzinfo=UTC)
    assert event.version == 2


def test_soft_deleted_baby_drops_out_of_default_relations_but_event_can_load_it():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    baby = _baby(user, household)
    event = _event(user, baby, datetime(2026, 6, 15, 15, tzinfo=UTC))
    baby.delete(actor=user)

    assert not household.babies.filter(pk=baby.pk).exists()
    assert not BabyProfile.objects.filter(pk=baby.pk).exists()
    assert BabyProfile.all_objects.filter(pk=baby.pk).exists()
    # Forward FKs use the unfiltered base manager, so the event keeps its baby.
    assert Event.objects.get(pk=event.pk).baby_id == baby.pk
    # Soft delete does not cascade.
    assert Event.objects.filter(pk=event.pk, deleted_at__isnull=True).exists()


def test_restore_of_active_row_and_update_of_deleted_row_fail():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    with pytest.raises(RecordNotDeleted):
        household.restore(actor=user)
    household.delete(actor=user)
    household.name = 'Synthetic other'
    with pytest.raises(DeletedRecord):
        household.save(actor=user)
    assert Household.all_objects.get(pk=household.pk).name == 'Synthetic household'


def test_recorded_at_is_server_set_and_frozen():
    user = CaregiverFactory()
    editor = CaregiverFactory()
    baby = _baby(user, _household(user, timezone='UTC'))
    occurred = datetime(2026, 6, 15, 15, tzinfo=UTC)
    supplied = datetime(2020, 1, 1, tzinfo=UTC)
    before = datetime.now(UTC)
    event = Event(baby=baby, occurred_at=occurred, recorded_at=supplied)
    event.save(actor=user)
    after = datetime.now(UTC)
    assert event.recorded_at is not None
    assert event.recorded_at != supplied
    assert before <= event.recorded_at <= after
    assert event.recorded_at.utcoffset() == timedelta(0)
    recorded = event.recorded_at

    event.occurred_at = occurred + timedelta(minutes=30)
    event.recorded_at = recorded + timedelta(days=2)
    event.save(actor=editor)
    event.refresh_from_db()
    assert event.recorded_at == recorded
    assert event.occurred_at == occurred + timedelta(minutes=30)


def test_naive_occurred_at_is_rejected():
    user = CaregiverFactory()
    baby = _baby(user, _household(user, timezone='UTC'))
    event = Event(baby=baby, occurred_at=datetime(2026, 6, 15, 15, 0))
    with pytest.raises(ValidationError):
        event.save(actor=user)
    assert Event.all_objects.count() == 0


def test_direct_writes_that_skip_audit_are_rejected():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    with pytest.raises(TypeError):
        Household.objects.create(name='Other', timezone='UTC')
    with pytest.raises(RuntimeError):
        Household.objects.filter(pk=household.pk).update(name='Other')
    with pytest.raises(RuntimeError):
        Household.objects.filter(pk=household.pk).delete()
    with pytest.raises(RuntimeError):
        Household.objects.bulk_create(
            [Household(name='Other', timezone='UTC', created_by=user, updated_by=user)]
        )
    household.refresh_from_db()
    assert household.name == 'Synthetic household'
    assert household.version == 1

    async def rejected_async_writes():
        queryset = Household.objects.filter(pk=household.pk)
        with pytest.raises(RuntimeError):
            await queryset.aupdate(name='Other')
        with pytest.raises(RuntimeError):
            await queryset.adelete()
        with pytest.raises(RuntimeError):
            await Household.objects.abulk_create(
                [
                    Household(
                        name='Other',
                        timezone='UTC',
                        created_by=user,
                        updated_by=user,
                    )
                ]
            )
        with pytest.raises(RuntimeError):
            await Household.objects.abulk_update([household], ['name'])
        audit = AuditEntry.objects.filter(object_id=str(household.pk))
        with pytest.raises(RuntimeError, match='append-only'):
            await audit.aupdate(action=AuditEntry.Action.DELETE)
        with pytest.raises(RuntimeError, match='append-only'):
            await audit.adelete()
        with pytest.raises(RuntimeError, match='append-only'):
            await AuditEntry.objects.abulk_update([audit_entry], ['action'])
        with pytest.raises(RuntimeError, match='append-only'):
            await AuditEntry.objects.abulk_create([audit_entry])
        with pytest.raises(RuntimeError, match='append-only'):
            await AuditEntry.objects.acreate(
                content_type_id=audit_entry.content_type_id,
                object_id=audit_entry.object_id,
                actor_id=audit_entry.actor_id,
                action=AuditEntry.Action.UPDATE,
                changes={},
                seq=audit_entry.seq,
            )

    audit_entry = household.history().get()
    asyncio.run(rejected_async_writes())
    household.refresh_from_db()
    assert household.name == 'Synthetic household'
    assert household.version == 1


def test_failed_insert_can_be_retried():
    user = CaregiverFactory()
    household = Household(name='Synthetic household', timezone='UTC')
    calls = {'count': 0}
    real_record = AuditEntry.record

    def fail_once(*args, **kwargs):
        calls['count'] += 1
        if calls['count'] == 1:
            raise RuntimeError('audit write failed')
        return real_record(*args, **kwargs)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(AuditEntry, 'record', fail_once)
    try:
        with pytest.raises(RuntimeError, match='audit write failed'):
            household.save(actor=user)
        assert household._state.adding is True
        assert not Household.all_objects.filter(name='Synthetic household').exists()
        household.save(actor=user)
    finally:
        monkeypatch.undo()

    household.refresh_from_db()
    assert household._state.adding is False
    assert Household.objects.filter(pk=household.pk).count() == 1
    assert household.history().filter(action=AuditEntry.Action.CREATE).count() == 1


def test_delete_and_restore_ignore_an_unsaved_baby_reassignment():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    baby = _baby(user, household)
    other = _baby(user, household, name='Synthetic other baby')
    event = _event(user, baby, datetime(2026, 6, 15, 15, tzinfo=UTC))
    other.delete(actor=user)

    event.baby = other
    event.delete(actor=user)
    stored = Event.all_objects.get(pk=event.pk)
    assert stored.deleted_at is not None
    assert stored.baby_id == baby.pk

    event.baby_id = other.pk
    event.restore(actor=user)
    stored = Event.objects.get(pk=event.pk)
    assert stored.deleted_at is None
    assert stored.baby_id == baby.pk


def test_failed_audit_rolls_back_the_update():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')

    def boom(*args, **kwargs):
        raise RuntimeError('audit write failed')

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(AuditEntry, 'record', boom)
    try:
        household.name = 'Should not stick'
        with pytest.raises(RuntimeError, match='audit write failed'):
            household.save(actor=user)
    finally:
        monkeypatch.undo()

    household.refresh_from_db()
    assert household.name == 'Synthetic household'
    assert household.version == 1
    assert household.history().count() == 1


def test_import_reference_is_optional_and_unique_per_household():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    other = _household(user, timezone='UTC', name='Other synthetic household')
    baby = _baby(user, household)
    other_baby = _baby(user, other)
    occurred = datetime(2026, 6, 15, 15, tzinfo=UTC)
    _event(user, baby, occurred)
    _event(user, baby, occurred + timedelta(minutes=1))
    first = _event(
        user,
        baby,
        occurred,
        source_system='synthetic-source',
        source_activity_id='activity-1',
    )
    second = Event(
        baby=other_baby,
        occurred_at=occurred,
        source_system='synthetic-source',
        source_activity_id='activity-1',
    )
    second.save(actor=user)

    duplicate = Event(
        baby=baby,
        occurred_at=occurred,
        source_system='synthetic-source',
        source_activity_id='activity-1',
    )
    with pytest.raises(ValidationError) as caught:
        duplicate.save(actor=user)
    assert 'activity-1' not in str(caught.value)
    assert Event.objects.filter(pk=first.pk).exists()
    assert Event.objects.filter(pk=second.pk).exists()

    missing_system = Event(
        baby=baby,
        occurred_at=occurred,
        source_system='',
        source_activity_id='activity-2',
    )
    with pytest.raises(ValidationError):
        missing_system.save(actor=user)


def test_soft_deleted_import_reference_stays_reserved():
    user = CaregiverFactory()
    baby = _baby(user, _household(user, timezone='UTC'))
    event = _event(
        user,
        baby,
        datetime(2026, 6, 15, 15, tzinfo=UTC),
        source_system='synthetic-source',
        source_activity_id='activity-kept',
    )
    event.delete(actor=user)
    duplicate = Event(
        baby=baby,
        household_id=baby.household_id,
        occurred_at=datetime(2026, 6, 15, 16, tzinfo=UTC),
        recorded_at=datetime(2026, 6, 15, 16, tzinfo=UTC),
        source_system='synthetic-source',
        source_activity_id='activity-kept',
        created_by=user,
        updated_by=user,
    )
    with pytest.raises(ValidationError, match='import reference'):
        duplicate.full_clean()
    with pytest.raises(ValidationError):
        duplicate.save(actor=user)
    assert Event.all_objects.filter(source_activity_id='activity-kept').count() == 1


def test_database_rejects_a_duplicate_import_reference():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    baby = _baby(user, household)
    event = _event(
        user,
        baby,
        datetime(2026, 6, 15, 15, tzinfo=UTC),
        source_system='synthetic-source',
        source_activity_id='activity-db',
    )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO tracker_event (
                        id, version, created_at, updated_at, deleted_at,
                        created_by_id, updated_by_id, household_id, baby_id,
                        occurred_at, recorded_at, source_system, source_activity_id
                    )
                    SELECT gen_random_uuid(), version, created_at, updated_at,
                           deleted_at, created_by_id, updated_by_id,
                           household_id, baby_id, occurred_at, recorded_at,
                           source_system, source_activity_id
                    FROM tracker_event
                    WHERE id = %s
                    """,
                    [event.pk],
                )
    assert Event.objects.filter(source_activity_id='activity-db').count() == 1


def test_version_check_constraint_rejects_zero():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    'UPDATE tracker_household SET version = 0 WHERE id = %s',
                    [household.pk],
                )
    assert Household.objects.get(pk=household.pk).version == 1


def test_update_sql_locks_the_row_and_predicates_on_version():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    household.name = 'Synthetic household renamed'
    with CaptureQueriesContext(connection) as captured:
        household.save(actor=user, expected_version=1)
    selects = [
        query['sql'] for query in captured.captured_queries if 'SELECT' in query['sql']
    ]
    updates = [
        query['sql']
        for query in captured.captured_queries
        if query['sql'].startswith('UPDATE')
    ]
    assert any('FOR UPDATE' in sql for sql in selects)
    assert len(updates) == 1
    assert updates[0].lower().count('version') >= 2
    assert not any('FOR SHARE' in query['sql'] for query in captured.captured_queries)


def test_event_insert_share_locks_parents_and_routine_update_does_not():
    user = CaregiverFactory()
    baby = _baby(user, _household(user, timezone='UTC'))
    with CaptureQueriesContext(connection) as captured:
        event = _event(user, baby, datetime(2026, 6, 15, 15, tzinfo=UTC))
    assert any('FOR SHARE' in query['sql'] for query in captured.captured_queries)

    event.occurred_at = datetime(2026, 6, 15, 16, tzinfo=UTC)
    with CaptureQueriesContext(connection) as captured:
        event.save(actor=user)
    assert not any('FOR SHARE' in query['sql'] for query in captured.captured_queries)


def test_audit_payload_is_queryable_in_the_database_and_not_logged(caplog):
    user = CaregiverFactory()
    caplog.set_level(logging.DEBUG)
    household = _household(user, timezone='UTC', name=MARKER)
    stored = household.history().get(action=AuditEntry.Action.CREATE)
    assert stored.changes['name']['before'] is None
    assert stored.changes['name']['after'] == MARKER

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT changes #>> '{name,after}',
                   jsonb_typeof(changes)
            FROM tracker_auditentry
            WHERE object_id = %s AND action = 'create'
            """,
            [str(household.pk)],
        )
        after, kind = cursor.fetchone()
    assert after == MARKER
    assert kind == 'object'

    leaked = [
        record.getMessage()
        for record in caplog.records
        if MARKER in record.getMessage()
        and not record.name.startswith('django.db.backends')
    ]
    assert leaked == []


def test_events_on_uses_utc_storage_and_local_day_bounds():
    user = CaregiverFactory()
    editor = CaregiverFactory()
    household = _household(user, timezone='America/Los_Angeles')
    baby = _baby(user, household, name=MARKER)

    def add(instant):
        return _event(user, baby, instant)

    june_late = add(datetime(2026, 6, 15, 6, 59, tzinfo=UTC))
    june_early = add(datetime(2026, 6, 15, 7, 1, tzinfo=UTC))
    spring_inside = add(datetime(2026, 3, 8, 9, 30, tzinfo=UTC))
    spring_end = add(datetime(2026, 3, 9, 6, 59, tzinfo=UTC))
    fall_first_fold = add(datetime(2026, 11, 1, 8, 30, tzinfo=UTC))
    fall_second_fold = add(datetime(2026, 11, 1, 9, 30, tzinfo=UTC))
    fall_next_day = add(datetime(2026, 11, 2, 8, 1, tzinfo=UTC))
    deleted = add(datetime(2026, 6, 14, 18, tzinfo=UTC))
    deleted.delete(actor=user)

    def ids_on(day):
        return set(household.events_on(day).values_list('pk', flat=True))

    assert ids_on(date(2026, 6, 14)) == {june_late.pk}
    assert june_early.pk in ids_on(date(2026, 6, 15))
    assert deleted.pk not in ids_on(date(2026, 6, 14))
    assert ids_on(date(2026, 3, 8)) == {spring_inside.pk, spring_end.pk}
    assert ids_on(date(2026, 11, 1)) == {fall_first_fold.pk, fall_second_fold.pk}
    assert fall_next_day.pk in ids_on(date(2026, 11, 2))

    crossed = datetime(2026, 6, 15, 6, 30, tzinfo=UTC)
    crossed_event = add(crossed)
    assert household.local_date(crossed_event.occurred_at) == date(2026, 6, 14)
    household.timezone = 'America/New_York'
    household.save(actor=editor)
    crossed_event.refresh_from_db()
    assert crossed_event.occurred_at == crossed
    household.refresh_from_db()
    assert household.local_date(crossed_event.occurred_at) == date(2026, 6, 15)


def test_event_cannot_move_to_another_household():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    other_household = _household(user, timezone='UTC', name='Other synthetic household')
    baby = _baby(user, household)
    sibling = _baby(user, household, name='Synthetic sibling')
    outsider = _baby(user, other_household, name='Synthetic outsider')
    event = _event(user, baby, datetime(2026, 6, 15, 15, tzinfo=UTC))

    event.baby = outsider
    with pytest.raises(ValidationError, match='different household'):
        event.save(actor=user)
    event.refresh_from_db()
    assert event.baby_id == baby.pk
    assert event.household_id == household.pk
    assert event.version == 1

    event.baby = outsider
    event.household = other_household
    with pytest.raises(ValidationError, match='Household cannot be changed'):
        event.save(actor=user)
    event.refresh_from_db()
    assert event.baby_id == baby.pk
    assert event.household_id == household.pk
    assert event.version == 1
    assert event.history().filter(action=AuditEntry.Action.UPDATE).count() == 0

    event.baby = sibling
    event.save(actor=user)
    event.refresh_from_db()
    assert event.baby_id == sibling.pk
    assert event.household_id == household.pk
    assert event.version == 2


def test_database_rejects_moving_an_event_to_another_household():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    other_household = _household(user, timezone='UTC', name='Other synthetic household')
    baby = _baby(user, household)
    outsider = _baby(user, other_household, name='Synthetic outsider')
    event = _event(user, baby, datetime(2026, 6, 15, 15, tzinfo=UTC))
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE tracker_event
                    SET baby_id = %s, household_id = %s
                    WHERE id = %s
                    """,
                    [outsider.pk, other_household.pk, event.pk],
                )
    event.refresh_from_db()
    assert event.baby_id == baby.pk
    assert event.household_id == household.pk


def test_baby_household_cannot_change_after_create():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    other = _household(user, timezone='UTC', name='Other synthetic household')
    baby = _baby(user, household)
    event = _event(user, baby, datetime(2026, 6, 15, 15, tzinfo=UTC))

    baby.household = other
    with pytest.raises(ValidationError, match='Household cannot be changed'):
        baby.save(actor=user)

    baby.refresh_from_db()
    event.refresh_from_db()
    assert baby.household_id == household.pk
    assert baby.version == 1
    assert event.household_id == household.pk
    assert baby.history().filter(action=AuditEntry.Action.UPDATE).count() == 0


def test_database_rejects_changing_baby_household():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    other = _household(user, timezone='UTC', name='Other synthetic household')
    baby = _baby(user, household)
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    'UPDATE tracker_babyprofile SET household_id = %s WHERE id = %s',
                    [other.pk, baby.pk],
                )
    baby.refresh_from_db()
    assert baby.household_id == household.pk


def test_soft_deleted_parent_is_rejected_for_new_rows_and_parent_changes():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    baby = _baby(user, household)
    other_baby = _baby(user, household, name='Synthetic other baby')
    event = _event(user, baby, datetime(2026, 6, 15, 15, tzinfo=UTC))

    household.delete(actor=user)
    blocked_baby = BabyProfile(household=household, name='Synthetic blocked')
    with pytest.raises(ValidationError, match='Household is deleted'):
        blocked_baby.save(actor=user)
    assert BabyProfile.all_objects.filter(name='Synthetic blocked').count() == 0

    # The household delete does not hide the existing baby. New events still
    # need an active household.
    blocked_event = Event(
        baby=baby,
        occurred_at=datetime(2026, 6, 15, 16, tzinfo=UTC),
    )
    with pytest.raises(ValidationError, match='Household is deleted'):
        blocked_event.save(actor=user)

    household.restore(actor=user)
    baby.delete(actor=user)
    blocked_under_baby = Event(
        baby=baby,
        occurred_at=datetime(2026, 6, 15, 17, tzinfo=UTC),
    )
    with pytest.raises(ValidationError, match='Baby is deleted'):
        blocked_under_baby.save(actor=user)

    event.baby_id = str(baby.pk)
    # baby_id did not change, so the existing event stays editable.
    event.occurred_at = datetime(2026, 6, 15, 18, tzinfo=UTC)
    event.save(actor=user)
    event.refresh_from_db()
    assert event.occurred_at == datetime(2026, 6, 15, 18, tzinfo=UTC)

    event.baby = other_baby
    event.save(actor=user)
    event.refresh_from_db()
    assert event.baby_id == other_baby.pk

    other_baby.delete(actor=user)
    event.baby = other_baby
    # Already pointing at other_baby, which is now deleted. Editing still works.
    event.occurred_at = datetime(2026, 6, 15, 19, tzinfo=UTC)
    event.save(actor=user)

    baby.restore(actor=user)
    event.baby = baby
    event.save(actor=user)
    other_baby_again = other_baby
    event.baby = other_baby_again
    with pytest.raises(ValidationError, match='Baby is deleted'):
        event.save(actor=user)
    event.refresh_from_db()
    assert event.baby_id == baby.pk


async def _reject_async_audit_inserts(entry):
    with pytest.raises(RuntimeError, match='append-only'):
        await AuditEntry.objects.abulk_create([entry])
    with pytest.raises(RuntimeError, match='append-only'):
        await AuditEntry.objects.acreate(
            content_type_id=entry.content_type_id,
            object_id=entry.object_id,
            actor_id=entry.actor_id,
            action=AuditEntry.Action.UPDATE,
            changes={},
            seq=entry.seq,
        )


def test_audit_entries_are_append_only():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    entry = household.history().get()
    entry.action = AuditEntry.Action.UPDATE
    with pytest.raises(RuntimeError, match='append-only'):
        entry.save()
    with pytest.raises(RuntimeError, match='append-only'):
        entry.delete()
    with pytest.raises(RuntimeError, match='append-only'):
        AuditEntry.objects.filter(pk=entry.pk).update(action=AuditEntry.Action.DELETE)
    with pytest.raises(RuntimeError, match='append-only'):
        AuditEntry.objects.filter(pk=entry.pk).delete()
    with pytest.raises(RuntimeError, match='append-only'):
        AuditEntry.objects.bulk_update([entry], ['action'])
    with pytest.raises(RuntimeError, match='append-only'):
        AuditEntry._base_manager.filter(pk=entry.pk).update(
            action=AuditEntry.Action.DELETE
        )
    with pytest.raises(RuntimeError, match='append-only'):
        AuditEntry._base_manager.filter(pk=entry.pk).delete()
    with pytest.raises(RuntimeError, match='append-only'):
        AuditEntry._base_manager.bulk_update([entry], ['action'])
    with pytest.raises(RuntimeError, match='append-only'):
        AuditEntry.objects.bulk_create([entry])
    with pytest.raises(RuntimeError, match='append-only'):
        AuditEntry.objects.create(
            content_type=entry.content_type,
            object_id=entry.object_id,
            actor_id=entry.actor_id,
            action=AuditEntry.Action.UPDATE,
            changes={},
            seq=entry.seq,
        )
    asyncio.run(_reject_async_audit_inserts(entry))
    entry.refresh_from_db()
    assert entry.action == AuditEntry.Action.CREATE
    assert household.history().count() == 1
    assert AuditEntry._base_manager is AuditEntry.objects

    with pytest.raises(DatabaseError):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    'UPDATE tracker_auditentry SET action = %s WHERE id = %s',
                    ['update', entry.pk],
                )
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    'DELETE FROM tracker_auditentry WHERE id = %s',
                    [entry.pk],
                )
    entry.refresh_from_db()
    assert entry.action == AuditEntry.Action.CREATE

    with pytest.raises(DatabaseError):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute('TRUNCATE tracker_auditentry')
    assert AuditEntry.objects.filter(pk=entry.pk).exists()

    with connection.cursor() as cursor:
        cursor.execute("SET baby_tracker.allow_audit_truncate = 'on'")
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute('TRUNCATE tracker_auditentry')
    assert AuditEntry.objects.filter(pk=entry.pk).exists()

    with pytest.raises(DatabaseError):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    'UPDATE tracker_auditentry SET action = %s WHERE id = %s',
                    ['update', entry.pk],
                )
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    'DELETE FROM tracker_auditentry WHERE id = %s',
                    [entry.pk],
                )

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT has_function_privilege(
                'public',
                'tracker_truncate_auditentry()',
                'execute'
            )
            """
        )
        assert cursor.fetchone()[0] is False
        cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')
    truncate_audit_history()
    assert not AuditEntry.objects.filter(pk=entry.pk).exists()


def test_deleting_a_user_keeps_audit_history():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    baby = _baby(user, household)
    event = _event(user, baby, datetime(2026, 6, 15, 15, tzinfo=UTC))
    household.name = 'Synthetic household edited'
    household.save(actor=user)
    actor_id = user.pk
    audit_actors = dict(AuditEntry.objects.values_list('pk', 'actor_id'))

    user.delete()

    household.refresh_from_db()
    baby.refresh_from_db()
    event.refresh_from_db()
    assert household.created_by_id is None
    assert household.updated_by_id is None
    assert baby.created_by_id is None
    assert baby.updated_by_id is None
    assert event.created_by_id is None
    assert event.updated_by_id is None
    assert not get_user_model().objects.filter(pk=actor_id).exists()
    assert dict(AuditEntry.objects.values_list('pk', 'actor_id')) == audit_actors
    assert set(audit_actors.values()) == {actor_id}
    entry = AuditEntry.objects.get(pk=next(iter(audit_actors)))
    assert entry.actor_id == actor_id
    assert entry.actor is None


def test_audit_entry_requires_an_actor_id():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    entry = household.history().get()
    missing_actor = AuditEntry(
        content_type=entry.content_type,
        object_id=entry.object_id,
        action=AuditEntry.Action.UPDATE,
        changes={},
    )
    with pytest.raises(ValidationError, match='Actor is required'):
        missing_actor.save()
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO tracker_auditentry (
                        id, content_type_id, object_id, actor_id,
                        action, at, changes, seq
                    )
                    VALUES (
                        gen_random_uuid(), %s, %s, NULL,
                        %s, NOW(), '{}'::jsonb, nextval('tracker_auditentry_seq')
                    )
                    """,
                    [entry.content_type_id, entry.object_id, 'update'],
                )
    assert AuditEntry.objects.filter(pk=entry.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_manage_py_flush_clears_audit_history():
    user = CaregiverFactory()
    _household(user, timezone='UTC')
    assert AuditEntry.objects.exists()
    call_command('flush', verbosity=0, interactive=False)
    assert AuditEntry.objects.count() == 0
    assert Household.all_objects.count() == 0


def test_audit_history_follows_the_sequence_when_timestamps_match():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    household.name = 'Synthetic household edited'
    household.save(actor=user)
    household.delete(actor=user)
    household.restore(actor=user)
    entries = list(household.history())
    assert [entry.action for entry in entries] == [
        AuditEntry.Action.CREATE,
        AuditEntry.Action.UPDATE,
        AuditEntry.Action.DELETE,
        AuditEntry.Action.RESTORE,
    ]
    assert [entry.seq for entry in entries] == sorted(entry.seq for entry in entries)
    same_time = entries[0].at
    tied_entry = AuditEntry(
        content_type=entries[0].content_type,
        object_id=entries[0].object_id,
        actor=user,
        action=AuditEntry.Action.UPDATE,
        at=same_time,
        changes={},
    )
    tied_entry.save()
    tied = list(household.history())
    assert tied[-1].pk == tied_entry.pk
    assert tied[-1].seq > entries[-1].seq
    assert [entry.seq for entry in tied] == sorted(entry.seq for entry in tied)


def test_database_rejects_event_household_that_does_not_match_baby():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    other = _household(user, timezone='UTC', name='Other synthetic household')
    baby = _baby(user, household)
    event = _event(user, baby, datetime(2026, 6, 15, 15, tzinfo=UTC))
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    'UPDATE tracker_event SET household_id = %s WHERE id = %s',
                    [other.pk, event.pk],
                )
    event.refresh_from_db()
    assert event.household_id == household.pk


def test_existing_rows_stay_editable_after_parent_soft_delete():
    user = CaregiverFactory()
    household = _household(user, timezone='UTC')
    baby = _baby(user, household)
    event = _event(user, baby, datetime(2026, 6, 15, 15, tzinfo=UTC))

    household.delete(actor=user)
    baby.name = 'Synthetic baby edited'
    baby.save(actor=user)
    event.occurred_at = datetime(2026, 6, 15, 16, tzinfo=UTC)
    event.save(actor=user)
    event.delete(actor=user)

    baby.refresh_from_db()
    assert baby.name == 'Synthetic baby edited'
    assert not Event.objects.filter(pk=event.pk).exists()
    assert Event.all_objects.filter(pk=event.pk, deleted_at__isnull=False).exists()
