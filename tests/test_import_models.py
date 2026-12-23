from datetime import datetime, timezone

import pytest
from django.db import IntegrityError, connection, transaction

from tests.factories import BabyFactory
from tracker import extra_models as em
from tracker.models import Event

pytestmark = pytest.mark.django_db


def test_import_models_fk_and_constraints():
    baby = BabyFactory()
    batch = em.ImportBatch(household=baby.household, baby=baby)
    batch.save(actor=baby.created_by)
    assert batch.status == em.ImportBatch.Status.STAGED and batch.history().count() == 1
    em.ImportFile.objects.create(batch=batch, content=b'synthetic,csv')
    em.ImportRow.objects.create(batch=batch, row_number=1, classification='ok')
    occurred = datetime(2026, 6, 15, 15, tzinfo=timezone.utc)
    event = Event(baby=baby, occurred_at=occurred, import_batch=batch)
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
    with pytest.raises(IntegrityError), transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute('DELETE FROM tracker_importbatch WHERE id = %s', [batch.pk])
