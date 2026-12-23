from datetime import datetime, timezone

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, models, transaction

from tests.factories import BabyFactory, CaregiverFactory
from tracker import extra_models as em
from tracker.models import BabyProfile, Event

pytestmark = pytest.mark.django_db


def _constraint_name(exc: IntegrityError) -> str:
    cause = exc.__cause__
    return getattr(getattr(cause, 'diag', None), 'constraint_name', '') or ''


def _hard_delete(queryset) -> None:
    models.QuerySet.delete(queryset)


def test_import_models_fk_and_constraints():
    baby = BabyFactory()
    batch = em.ImportBatch(baby=baby)
    batch.save(actor=baby.created_by)
    assert batch.household_id == baby.household_id
    assert batch.status == em.ImportBatch.Status.STAGED
    assert batch.history().count() == 1
    em.ImportFile.objects.create(batch=batch, content=b'synthetic,csv')
    em.ImportRow.objects.create(batch=batch, row_number=1, classification='ok')
    event = Event(baby=baby, occurred_at=datetime.now(timezone.utc), import_batch=batch)
    event.save(actor=baby.created_by)
    em.ImportLink.objects.create(
        batch=batch, event=event, action='created', imported_version=1
    )
    em.RequestKey.objects.create(
        actor=baby.created_by, scope='feed', key='once', event=event
    )
    assert event.import_batch_id == batch.pk and batch.events.get() == event
    for write in (
        lambda: em.ImportRow.objects.create(
            batch=batch, row_number=1, classification='ok'
        ),
        lambda: em.ImportLink.objects.create(
            batch=batch, event=event, action='updated', imported_version=2
        ),
        lambda: em.RequestKey.objects.create(
            actor=baby.created_by, scope='feed', key='once'
        ),
        lambda: em.ImportFile.objects.create(batch=batch, content=b'two'),
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            write()

    with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE tracker_importbatch SET status = 'invalid' WHERE id = %s",
                [batch.pk],
            )
    assert _constraint_name(exc_info.value) == 'import_batch_status_valid'

    with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
        em.ImportRow.objects.create(batch=batch, row_number=2, classification='bogus')
    assert _constraint_name(exc_info.value) == 'import_row_classification_valid'

    with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
        em.ImportRow.objects.create(batch=batch, row_number=0, classification='ok')
    assert _constraint_name(exc_info.value) == 'import_row_number_gte_1'

    other_event = Event(baby=baby, occurred_at=datetime.now(timezone.utc))
    other_event.save(actor=baby.created_by)
    with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
        em.ImportLink.objects.create(
            batch=batch, event=other_event, action='bogus', imported_version=1
        )
    assert _constraint_name(exc_info.value) == 'import_link_action_valid'

    with pytest.raises(IntegrityError) as exc_info, transaction.atomic():
        em.ImportLink.objects.create(
            batch=batch, event=other_event, action='created', imported_version=0
        )
    assert _constraint_name(exc_info.value) == 'import_link_version_gte_1'


def test_import_on_delete_policies():
    baby = BabyFactory()
    actor = CaregiverFactory(username='synth_import_actor')
    batch = em.ImportBatch(household=baby.household, baby=baby)
    batch.save(actor=actor)
    event = Event(baby=baby, occurred_at=datetime.now(timezone.utc), import_batch=batch)
    event.save(actor=actor)
    row = em.ImportRow.objects.create(
        batch=batch, row_number=1, classification='ok', event=event
    )
    link = em.ImportLink.objects.create(
        batch=batch, event=event, action='created', imported_version=1
    )
    req_key = em.RequestKey.objects.create(
        actor=actor, scope='feed', key='k1', event=event
    )

    # Deleting the user cascades RequestKey instead of raising ProtectedError.
    actor.delete()
    assert not em.RequestKey.objects.filter(pk=req_key.pk).exists()

    # Deleting an Event clears RequestKey.event / ImportRow.event and drops ImportLink.
    event_key = em.RequestKey.objects.create(
        actor=baby.created_by, scope='diaper', key='k2', event=event
    )
    _hard_delete(Event.all_objects.filter(pk=event.pk))
    event_key.refresh_from_db()
    row.refresh_from_db()
    assert event_key.event_id is None
    assert row.event_id is None
    assert not em.ImportLink.objects.filter(pk=link.pk).exists()

    # Deleting an ImportBatch referenced only by an Event clears Event.import_batch.
    batch_only = em.ImportBatch(household=baby.household, baby=baby)
    batch_only.save(actor=baby.created_by)
    linked_event = Event(
        baby=baby, occurred_at=datetime.now(timezone.utc), import_batch=batch_only
    )
    linked_event.save(actor=baby.created_by)
    _hard_delete(em.ImportBatch.all_objects.filter(pk=batch_only.pk))
    linked_event.refresh_from_db()
    assert linked_event.import_batch_id is None

    # Household and BabyProfile remain protected while ImportBatch exists.
    with pytest.raises(models.ProtectedError):
        _hard_delete(em.Household.all_objects.filter(pk=baby.household_id))
    with pytest.raises(models.ProtectedError):
        _hard_delete(BabyProfile.all_objects.filter(pk=baby.pk))


def test_import_batch_and_event_household_and_baby_validation():
    baby_a = BabyFactory()
    sibling_a = BabyProfile(household=baby_a.household, name='Sibling A')
    sibling_a.save(actor=baby_a.created_by)
    baby_b = BabyFactory()

    with pytest.raises(ValidationError, match='different household'):
        em.ImportBatch(household=baby_b.household, baby=baby_a).save(
            actor=baby_a.created_by
        )

    batch_a = em.ImportBatch(household=baby_a.household, baby=baby_a)
    batch_a.save(actor=baby_a.created_by)
    with pytest.raises(ValidationError, match='Household cannot be changed'):
        batch_a.household = baby_b.household
        batch_a.save(actor=baby_a.created_by)
    batch_a.refresh_from_db()
    with pytest.raises(ValidationError, match='Baby cannot be changed'):
        batch_a.baby = sibling_a
        batch_a.save(actor=baby_a.created_by)
    batch_a.refresh_from_db()

    with pytest.raises(ValidationError, match='different baby'):
        Event(
            baby=sibling_a,
            occurred_at=datetime.now(timezone.utc),
            import_batch=batch_a,
        ).save(actor=baby_a.created_by)
    with pytest.raises(ValidationError, match='different household'):
        Event(
            baby=baby_b,
            occurred_at=datetime.now(timezone.utc),
            import_batch=batch_a,
        ).save(actor=baby_b.created_by)

    event = Event(
        baby=baby_a, occurred_at=datetime.now(timezone.utc), import_batch=batch_a
    )
    event.save(actor=baby_a.created_by)
    batch_a.delete(actor=baby_a.created_by)

    # Editing an unrelated field still works after the batch is soft-deleted.
    event.notes = 'kept after batch delete'
    event.save(actor=baby_a.created_by)

    # Newly attaching a soft-deleted batch is rejected.
    with pytest.raises(ValidationError, match='Import batch is deleted'):
        Event(
            baby=baby_a,
            occurred_at=datetime.now(timezone.utc),
            import_batch=batch_a,
        ).save(actor=baby_a.created_by)

    # Creating a batch for a soft-deleted baby is rejected.
    deleted_baby = BabyFactory()
    deleted_baby.delete(actor=deleted_baby.created_by)
    with pytest.raises(ValidationError, match='Baby is deleted'):
        em.ImportBatch(household=deleted_baby.household, baby=deleted_baby).save(
            actor=deleted_baby.created_by
        )
