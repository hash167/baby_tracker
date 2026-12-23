"""Nara CSV preview, commit, rollback, audit integrity, and household isolation."""

from __future__ import annotations

from datetime import timedelta
from io import StringIO
from pathlib import Path

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.utils import timezone

from tests.helpers import make_household
from tracker.extra_models import ImportBatch, ImportLink, ImportRow
from tracker.models import AuditEntry, Event
from tracker.nara import (
    RollbackNeedsDecision,
    commit_batch,
    parse_csv,
    purge_expired,
    rollback_batch,
    stage_text,
)

pytestmark = pytest.mark.django_db
FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'nara' / 'synthetic_basic.csv'
REAL_HEADERS = (
    Path(__file__).resolve().parent / 'fixtures' / 'nara' / 'synthetic_real_headers.csv'
)


def _stage(actor, household, baby, text=None, filename='synthetic_basic.csv'):
    return stage_text(
        actor=actor,
        household=household,
        baby=baby,
        text=text if text is not None else FIXTURE.read_text(),
        filename=filename,
    )


def _assert_audit_integrity(record, *, actor, action):
    entries = list(record.history())
    assert entries
    match = [entry for entry in entries if entry.action == action]
    assert match
    for entry in match:
        assert entry.actor_id == actor.pk
        assert entry.seq is not None
        assert entry.seq >= 1
    seqs = list(AuditEntry.objects.order_by('seq').values_list('seq', flat=True))
    assert seqs == sorted(seqs)
    assert len(seqs) == len(set(seqs))
    assert all(seq is not None and seq >= 1 for seq in seqs)
    assert all(
        actor_id is not None
        for actor_id in AuditEntry.objects.values_list('actor_id', flat=True)
    )
    return match[-1]


def test_parser_preview_flags_warnings_without_logging_notes(caplog):
    rows = parse_csv(FIXTURE.read_text().splitlines())
    by_id = {row.activity_id: row for row in rows if row.activity_id}
    assert by_id['act-diaper-1'].mapped['diaper_type'] == 'wet'
    assert by_id['act-feed-1'].mapped['left_seconds'] == 600
    assert by_id['act-feed-1'].mapped['right_seconds'] == 300
    assert (
        by_id['act-unknown-diaper'].classification == ImportRow.Classification.WARNING
    )
    assert any(
        item['code'] == 'unknown_enum' for item in by_id['act-unknown-diaper'].warnings
    )
    assert by_id['act-feed-zero'].mapped['left_seconds'] == 0
    assert by_id['act-feed-zero'].mapped['right_seconds'] is None

    real_rows = parse_csv(REAL_HEADERS.read_text().splitlines())
    real = {row.activity_id: row for row in real_rows if row.activity_id}
    assert real['act-nontimer'].mapped['manual_entry'] is True
    assert real['act-bottle-milk'].mapped['archive']['volume_ml'] == 90
    assert real['act-dirty-wet'].mapped['diaper_type'] == 'both'

    broken = FIXTURE.read_text() + 'Diaper,"unterminated,UTC,act-bad,Wet\n'
    with caplog.at_level('WARNING'):
        parsed = parse_csv(broken.splitlines())
    malformed = [
        row for row in parsed if row.classification == 'error' and not row.activity_id
    ]
    assert malformed
    assert 'synthetic note' not in caplog.text
    assert 'unterminated' not in caplog.text


def test_stage_preview_does_not_create_events():
    household, baby, actor = make_household()
    batch = _stage(actor, household, baby)
    assert batch.status == ImportBatch.Status.STAGED
    assert batch.rows.count() == 8
    assert Event.objects.count() == 0
    assert batch.rows.filter(disposition='new').count() >= 6
    profile = batch.rows.get(record_type='Profile')
    assert profile.disposition == 'profile'
    _assert_audit_integrity(batch, actor=actor, action=AuditEntry.Action.CREATE)


def test_commit_creates_events_and_audit_rows():
    household, baby, actor = make_household()
    batch = _stage(actor, household, baby)
    committed = commit_batch(batch, actor=actor, skip_errors=True)
    assert committed.status == ImportBatch.Status.COMMITTED

    feed = Event.objects.get(source_activity_id='act-feed-1')
    assert feed.kind == Event.Kind.FEED
    assert feed.feed_source == Event.FeedSource.IMPORT
    assert feed.left_seconds == 600
    assert feed.right_seconds == 300
    assert feed.household_id == household.pk
    assert feed.baby_id == baby.pk
    assert feed.import_batch_id == batch.pk
    assert feed.attributed_name == 'Caregiver One'
    assert feed.attributed_to_id is None

    diaper = Event.objects.get(source_activity_id='act-diaper-1')
    assert diaper.diaper_type == Event.DiaperType.WET
    unknown = Event.objects.get(source_activity_id='act-unknown-diaper')
    assert unknown.kind == Event.Kind.UNKNOWN
    assert unknown.diaper_type == ''
    assert Event.objects.filter(kind=Event.Kind.SLEEP).exists()
    assert Event.objects.filter(kind=Event.Kind.GROWTH).exists()
    assert Event.objects.filter(kind=Event.Kind.MEDICAL).exists()
    assert ImportLink.objects.filter(batch=batch).count() == Event.objects.count()
    assert ImportRow.objects.filter(batch=batch, event__isnull=False).count() == (
        Event.objects.count()
    )

    create_audit = _assert_audit_integrity(
        feed, actor=actor, action=AuditEntry.Action.CREATE
    )
    assert create_audit.changes
    _assert_audit_integrity(batch, actor=actor, action=AuditEntry.Action.UPDATE)


def test_reimport_is_idempotent_and_changed_rows_need_apply():
    household, baby, actor = make_household()
    first = _stage(actor, household, baby)
    commit_batch(first, actor=actor, skip_errors=True)
    before = Event.objects.count()

    again = _stage(actor, household, baby)
    assert again.rows.filter(disposition='already').exists()
    commit_batch(again, actor=actor, skip_errors=True)
    assert Event.objects.count() == before

    edited = Event.objects.get(source_activity_id='act-diaper-1')
    edited.notes = 'local edit'
    edited.save(actor=actor, expected_version=edited.version)
    same = _stage(actor, household, baby)
    diaper_row = same.rows.get(source_activity_id='act-diaper-1')
    assert diaper_row.disposition == 'already'
    commit_batch(same, actor=actor, skip_errors=True)
    edited.refresh_from_db()
    assert edited.notes == 'local edit'

    changed_text = FIXTURE.read_text().replace(
        'synthetic note', 'synthetic note changed'
    )
    follow = _stage(actor, household, baby, text=changed_text)
    follow_row = follow.rows.get(source_activity_id='act-diaper-1')
    assert follow_row.disposition == 'changed'
    commit_batch(follow, actor=actor, skip_errors=True)
    edited.refresh_from_db()
    assert edited.notes == 'local edit'

    apply_batch = _stage(actor, household, baby, text=changed_text)
    apply_row = apply_batch.rows.get(source_activity_id='act-diaper-1')
    apply_row.decision = 'apply'
    apply_row.save(update_fields=['decision'])
    commit_batch(apply_batch, actor=actor, skip_errors=True)
    edited.refresh_from_db()
    assert edited.notes == 'synthetic note changed'
    update_audit = _assert_audit_integrity(
        edited, actor=actor, action=AuditEntry.Action.UPDATE
    )
    assert update_audit.seq > 1


def test_rollback_soft_deletes_created_rows_and_keeps_manual_events():
    household, baby, actor = make_household()
    batch = _stage(actor, household, baby)
    commit_batch(batch, actor=actor, skip_errors=True)
    feed = Event.objects.get(source_activity_id='act-feed-1')
    create_seq = feed.history().get(action=AuditEntry.Action.CREATE).seq

    from tracker.diapers import create_diaper

    manual, _replay = create_diaper(
        actor=actor,
        baby=baby,
        diaper_type='dry',
        occurred_at=timezone.now(),
        notes='manual',
        idempotency_key='manual-beside-import',
    )

    rolled = rollback_batch(batch, actor=actor)
    assert rolled.status == ImportBatch.Status.ROLLED_BACK
    assert not Event.objects.filter(source_activity_id='act-feed-1').exists()
    deleted = Event.all_objects.get(pk=feed.pk)
    assert deleted.deleted_at is not None
    assert Event.objects.filter(pk=manual.pk).exists()
    delete_audit = _assert_audit_integrity(
        deleted, actor=actor, action=AuditEntry.Action.DELETE
    )
    assert delete_audit.seq > create_seq
    _assert_audit_integrity(rolled, actor=actor, action=AuditEntry.Action.UPDATE)

    restored = _stage(actor, household, baby)
    assert restored.rows.filter(disposition='reimport').exists()
    commit_batch(restored, actor=actor, skip_errors=True)
    assert Event.objects.filter(source_activity_id='act-feed-1').count() == 1
    live = Event.objects.get(source_activity_id='act-feed-1')
    restore_audit = _assert_audit_integrity(
        live, actor=actor, action=AuditEntry.Action.RESTORE
    )
    assert restore_audit.actor_id == actor.pk


def test_rollback_asks_when_imported_rows_were_edited():
    household, baby, actor = make_household()
    batch = _stage(actor, household, baby)
    commit_batch(batch, actor=actor, skip_errors=True)
    edited = Event.objects.get(source_activity_id='act-diaper-1')
    edited.notes = 'kept after import'
    edited.save(actor=actor, expected_version=edited.version)

    with pytest.raises(RollbackNeedsDecision) as caught:
        rollback_batch(batch, actor=actor)
    assert any(event.pk == edited.pk for event in caught.value.events)
    rolled = rollback_batch(
        batch,
        actor=actor,
        decisions={str(edited.pk): 'keep'},
    )
    assert rolled.status == ImportBatch.Status.ROLLED_BACK
    edited.refresh_from_db()
    assert edited.notes == 'kept after import'
    assert edited.deleted_at is None


def test_cross_household_import_isolation():
    household_a, baby_a, actor_a = make_household()
    household_b, baby_b, actor_b = make_household()
    batch_a = _stage(actor_a, household_a, baby_a)
    commit_batch(batch_a, actor=actor_a, skip_errors=True)
    batch_b = _stage(actor_b, household_b, baby_b)
    assert not batch_b.rows.filter(disposition='already').exists()
    commit_batch(batch_b, actor=actor_b, skip_errors=True)

    feed_a = Event.objects.get(household=household_a, source_activity_id='act-feed-1')
    feed_b = Event.objects.get(household=household_b, source_activity_id='act-feed-1')
    assert feed_a.pk != feed_b.pk
    assert feed_a.baby_id == baby_a.pk
    assert feed_b.baby_id == baby_b.pk
    assert (
        Event.objects.filter(household=household_a).count()
        == Event.objects.filter(household=household_b).count()
    )

    rollback_batch(batch_a, actor=actor_a)
    assert not Event.objects.filter(
        household=household_a, source_activity_id='act-feed-1'
    ).exists()
    feed_b.refresh_from_db()
    assert feed_b.deleted_at is None
    assert Event.objects.filter(household=household_b).exists()
    assert ImportBatch.objects.filter(household=household_b, pk=batch_b.pk).exists()

    with pytest.raises(ValidationError, match='different household'):
        stage_text(
            actor=actor_a,
            household=household_a,
            baby=baby_b,
            text=FIXTURE.read_text(),
        )


def test_commit_rejects_two_open_sleeps_and_leaves_batch_staged():
    household, baby, actor = make_household()
    text = (
        'Type,Profile Name,Start Date/time,Created By Caregiver,Note,Time Zone,'
        '_activityKey,[Sleep] End Date/time\n'
        'Sleep,Synth Baby,2026-06-02 01:00:00,Synth Care,,UTC,act-open-1,\n'
        'Sleep,Synth Baby,2026-06-02 02:00:00,Synth Care,,UTC,act-open-2,\n'
    )
    batch = _stage(actor, household, baby, text=text, filename='open-sleeps.csv')
    with pytest.raises(ValidationError):
        commit_batch(batch, actor=actor, skip_errors=True)
    assert Event.objects.count() == 0
    batch.refresh_from_db()
    assert batch.status == ImportBatch.Status.STAGED
    assert not Event.all_objects.exists()


def test_purge_and_backfill_commands(tmp_path):
    del tmp_path
    household, baby, actor = make_household()
    batch = stage_text(
        actor=actor,
        household=household,
        baby=baby,
        text=REAL_HEADERS.read_text(),
        filename='synthetic_real_headers.csv',
    )
    from tracker.extra_models import ImportFile
    from tracker.nara import stored_bytes

    ImportFile.objects.create(batch=batch, content=REAL_HEADERS.read_bytes())
    batch.stored_name = 'postgres'
    batch.save(actor=actor, expected_version=batch.version)
    commit_batch(batch, actor=actor, skip_errors=True)

    feed = Event.objects.get(source_activity_id='act-nontimer')
    feed.feed_source = Event.FeedSource.IMPORT
    feed.left_seconds = None
    feed.right_seconds = None
    feed.start_side = ''
    feed.end_side = ''
    feed.save(actor=actor, expected_version=feed.version)
    link = feed.import_links.get()
    link.imported_version = feed.version
    link.save(update_fields=['imported_version'])

    dry = StringIO()
    call_command(
        'backfill_import_durations',
        '--dry-run',
        '--batch',
        str(batch.pk),
        stdout=dry,
    )
    assert 'dry_run=1' in dry.getvalue()
    assert 'updated=' in dry.getvalue()
    assert 'Synth' not in dry.getvalue()
    feed.refresh_from_db()
    assert feed.left_seconds is None

    out = StringIO()
    call_command(
        'backfill_import_durations',
        '--batch',
        str(batch.pk),
        stdout=out,
    )
    text = out.getvalue()
    assert 'updated=' in text
    assert 'Synth' not in text
    assert '600' not in text
    feed.refresh_from_db()
    assert feed.left_seconds == 600
    assert feed.right_seconds == 300
    _assert_audit_integrity(feed, actor=actor, action=AuditEntry.Action.UPDATE)

    batch.refresh_from_db()
    batch.purge_after = timezone.now() - timedelta(days=1)
    batch.save(actor=actor, expected_version=batch.version)
    purged = StringIO()
    call_command('purge_import_files', stdout=purged)
    assert 'purged 1' in purged.getvalue()
    batch.refresh_from_db()
    assert batch.stored_name == ''
    assert batch.purged_at is not None
    assert stored_bytes(batch) is None
    assert not ImportFile.objects.filter(batch=batch).exists()
    assert ImportRow.objects.filter(batch=batch).exists()
    assert purge_expired() == 0
