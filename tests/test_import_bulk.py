"""Bulk import commit and decision updates stay a small number of queries."""

from __future__ import annotations

import csv
import io
import time
from datetime import datetime, timedelta

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext

from tests.helpers import make_household
from tracker.extra_models import ImportLink, ImportRow
from tracker.models import AuditEntry, Event
from tracker.nara import commit_batch, set_decisions, stage_text

pytestmark = pytest.mark.django_db

COLUMNS = (
    'Type',
    'Profile Name',
    'Start Date/time',
    'Created By Caregiver',
    'Note',
    'Time Zone',
    '_activityKey',
    '[Diaper] Status',
    '[Sleep] End Date/time',
)
ROW_COUNT = 750


def _csv(rows) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=COLUMNS)
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def _diaper(index: int, note: str) -> dict:
    start = datetime(2026, 6, 1, 8, 0, 0) + timedelta(minutes=index)
    return {
        'Type': 'Diaper',
        'Profile Name': 'Synth Baby',
        'Start Date/time': start.strftime('%Y-%m-%d %H:%M:%S'),
        'Created By Caregiver': 'Synth Care',
        'Note': note,
        'Time Zone': 'UTC',
        '_activityKey': f'act-bulk-{index}',
        '[Diaper] Status': 'Wet' if index % 2 == 0 else 'Dirty',
        '[Sleep] End Date/time': '',
    }


def _sleep(activity_id: str, end: str) -> dict:
    return {
        'Type': 'Sleep',
        'Profile Name': 'Synth Baby',
        'Start Date/time': '2026-06-02 01:00:00',
        'Created By Caregiver': 'Synth Care',
        'Note': '',
        'Time Zone': 'UTC',
        '_activityKey': activity_id,
        '[Diaper] Status': '',
        '[Sleep] End Date/time': end,
    }


def test_bulk_commit_is_a_small_query_count(caplog):
    _household, baby, actor = make_household()
    rows = [_diaper(index, f'synthetic note {index}') for index in range(ROW_COUNT)]
    batch = stage_text(
        actor=actor,
        household=_household,
        baby=baby,
        text=_csv(rows),
        filename='synthetic-bulk.csv',
    )
    started = time.perf_counter()
    with CaptureQueriesContext(connection) as captured:
        commit_batch(batch, actor=actor, skip_errors=True)
    elapsed = time.perf_counter() - started
    events = Event.objects.filter(source_activity_id__startswith='act-bulk-')
    assert events.count() == ROW_COUNT
    assert events.filter(diaper_type='wet').count() == ROW_COUNT // 2
    assert events.filter(diaper_type='dirty').count() == ROW_COUNT // 2
    ids = [str(pk) for pk in events.values_list('pk', flat=True)]
    assert (
        AuditEntry.objects.filter(
            object_id__in=ids, action=AuditEntry.Action.CREATE
        ).count()
        == ROW_COUNT
    )
    assert ImportLink.objects.filter(batch=batch).count() == ROW_COUNT
    assert 'synthetic note 0' not in caplog.text
    # 750 individual saves would be thousands of queries. Two batches of 500
    # plus the batch bookkeeping stay well under one query per row.
    assert len(captured) < 40, f'queries={len(captured)} seconds={elapsed:.3f}'

    again = stage_text(
        actor=actor,
        household=_household,
        baby=baby,
        text=_csv(rows),
    )
    assert again.rows.filter(disposition='already').count() == ROW_COUNT
    before = Event.objects.count()
    commit_batch(again, actor=actor, skip_errors=True)
    assert Event.objects.count() == before

    changed_rows = []
    for index in range(40):
        row = _diaper(index, f'synthetic note {index} changed')
        changed_rows.append(row)
    changed_rows.extend(
        _diaper(index, f'synthetic note {index}') for index in range(40, ROW_COUNT)
    )
    follow = stage_text(
        actor=actor,
        household=_household,
        baby=baby,
        text=_csv(changed_rows),
    )
    assert follow.rows.filter(disposition='changed').count() == 40
    apply_ids = []
    for index, row in enumerate(
        follow.rows.filter(disposition='changed').order_by('source_activity_id')
    ):
        if index < 25:
            apply_ids.append(str(row.pk))
    set_decisions(follow, {row_id: 'apply' for row_id in apply_ids})
    commit_batch(follow, actor=actor, skip_errors=True)
    applied = Event.objects.filter(notes__endswith='changed')
    assert applied.count() == 25
    kept = Event.objects.filter(
        source_activity_id__startswith='act-bulk-',
    ).exclude(notes__endswith='changed')
    assert kept.count() == ROW_COUNT - 25
    updated_ids = [str(pk) for pk in applied.values_list('pk', flat=True)]
    assert (
        AuditEntry.objects.filter(
            object_id__in=updated_ids, action=AuditEntry.Action.UPDATE
        ).count()
        == 25
    )


def test_two_open_sleeps_in_one_commit_are_rejected():
    household, baby, actor = make_household()
    text = _csv(
        [
            _sleep('act-open-1', ''),
            _sleep('act-open-2', ''),
        ]
    )
    batch = stage_text(actor=actor, household=household, baby=baby, text=text)
    with pytest.raises(ValidationError):
        commit_batch(batch, actor=actor, skip_errors=True)
    assert Event.objects.count() == 0
    batch.refresh_from_db()
    assert batch.status == 'staged'


def test_set_decisions_updates_only_submitted_rows():
    household, baby, actor = make_household()
    rows = [_diaper(index, 'synthetic') for index in range(30)]
    first = stage_text(actor=actor, household=household, baby=baby, text=_csv(rows))
    commit_batch(first, actor=actor, skip_errors=True)
    second = stage_text(
        actor=actor,
        household=household,
        baby=baby,
        text=_csv([_diaper(index, 'synthetic changed') for index in range(30)]),
    )
    chosen = list(second.rows.filter(disposition='changed').order_by('row_number')[:3])
    assert len(chosen) == 3
    with CaptureQueriesContext(connection) as captured:
        set_decisions(
            second,
            {
                str(chosen[0].pk): 'apply',
                str(chosen[1].pk): 'apply',
                chosen[2].source_activity_id: 'keep',
            },
        )
    assert len(captured) <= 4
    fresh = {row.pk: row.decision for row in ImportRow.objects.filter(batch=second)}
    assert fresh[chosen[0].pk] == 'apply'
    assert fresh[chosen[1].pk] == 'apply'
    assert fresh[chosen[2].pk] == 'keep'
    untouched = [pk for pk in fresh if pk not in {row.pk for row in chosen}]
    assert untouched
    assert all(fresh[pk] == 'pending' for pk in untouched)
