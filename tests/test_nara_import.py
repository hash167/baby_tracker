"""Nara CSV preview, commit, rollback, audit integrity, and household isolation."""

from __future__ import annotations

import uuid
from datetime import timedelta
from io import StringIO
from pathlib import Path

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.utils import timezone

from tests.helpers import add_member, make_household
from tracker.extra_models import ImportBatch, ImportLink, ImportRow, Role
from tracker.models import AuditEntry, BabyProfile, Event
from tracker.nara import (
    RollbackNeedsDecision,
    commit_batch,
    parse_csv,
    purge_expired,
    rollback_batch,
    set_decisions,
    set_name_map,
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
    unknown = Event.objects.get(source_activity_id='act-unknown-diaper')
    assert unknown.kind == Event.Kind.UNKNOWN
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

    skipped = _stage(actor, household, baby)
    assert skipped.rows.filter(disposition='reimport').exists()
    commit_batch(skipped, actor=actor, skip_errors=True)
    assert not Event.objects.filter(source_activity_id='act-feed-1').exists()

    restored = _stage(actor, household, baby)
    for row in restored.rows.filter(disposition='reimport'):
        row.decision = 'apply'
        row.save(update_fields=['decision'])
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


def test_imported_sleeps_without_end_stay_inactive():
    household, baby, actor = make_household()
    text = (
        'Type,Profile Name,Start Date/time,Created By Caregiver,Note,Time Zone,'
        '_activityKey,[Sleep] End Date/time\n'
        'Sleep,Synth Baby,2026-06-02 01:00:00,Synth Care,,UTC,act-open-1,\n'
        'Sleep,Synth Baby,2026-06-02 02:00:00,Synth Care,,UTC,act-open-2,\n'
    )
    batch = _stage(actor, household, baby, text=text, filename='open-sleeps.csv')
    commit_batch(batch, actor=actor, skip_errors=True)
    sleeps = Event.objects.filter(kind=Event.Kind.SLEEP)
    assert sleeps.count() == 2
    assert not sleeps.filter(sleep_active=True).exists()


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

    from django.core.management.base import CommandError

    with pytest.raises(CommandError, match='--actor'):
        call_command(
            'backfill_import_durations',
            '--batch',
            str(batch.pk),
            stdout=StringIO(),
        )

    out = StringIO()
    call_command(
        'backfill_import_durations',
        '--batch',
        str(batch.pk),
        '--actor',
        actor.username,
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
    rows = ImportRow.objects.filter(batch=batch)
    assert rows.exists()
    assert all(row.raw == {} and row.mapped == {} for row in rows)
    assert purge_expired() == 0

    staged = _stage(actor, household, baby)
    staged.purge_after = timezone.now() - timedelta(days=1)
    staged.save(actor=actor, expected_version=staged.version)
    assert purge_expired() == 1
    staged.refresh_from_db()
    assert staged.status == ImportBatch.Status.ABANDONED
    with pytest.raises(ValidationError, match='not staged'):
        commit_batch(staged, actor=actor, skip_errors=True)

    committed = _stage(actor, household, baby)
    commit_batch(committed, actor=actor, skip_errors=True)
    committed.refresh_from_db()
    committed.purge_after = timezone.now() - timedelta(days=1)
    committed.save(actor=actor, expected_version=committed.version)
    assert purge_expired() == 1
    committed.refresh_from_db()
    with pytest.raises(ValidationError, match='purged'):
        rollback_batch(committed, actor=actor)
    feed = Event.objects.get(source_activity_id='act-feed-1')
    assert feed.deleted_at is None


def test_parser_rejects_nonfinite_values_and_bad_zones():
    text = (
        'Type,Start Date/time,Start Date/time (Epoch),Time Zone,_activityKey,'
        '[Breastfeed] Left Duration (Seconds),[Bottle Feed] Volume,'
        '[Bottle Feed] Volume Unit\n'
        'Breastfeed,2026-06-15 16:00:00,1781539200000,UTC,act-nan,nan,,\n'
        'Bottle Feed,2026-06-15 17:00:00,999999999999999999,UTC,act-epoch,,90,ML\n'
        'Diaper,2026-06-15 15:00:00,1781535600000,../etc,act-zone,,,\n'
        'Bottle Feed,2026-06-15 17:10:00,1781543400000,UTC,act-inf,,inf,ML\n'
    )
    rows = parse_csv(text.splitlines())
    by_id = {row.activity_id: row for row in rows if row.activity_id}
    assert by_id['act-nan'].mapped['left_seconds'] is None
    assert any(item['code'] == 'bad_duration' for item in by_id['act-nan'].warnings)
    assert any(item['code'] == 'invalid_epoch' for item in by_id['act-epoch'].warnings)
    assert any(
        item['code'] == 'unknown_timezone' for item in by_id['act-zone'].warnings
    )
    assert any(item['code'] == 'bad_measurement' for item in by_id['act-inf'].warnings)

    medical = parse_csv(FIXTURE.read_text().splitlines())
    med = next(row for row in medical if row.activity_id == 'act-med-1')
    assert not any(item['code'] == 'unknown_unit' for item in med.warnings)

    bom = '\ufeff' + FIXTURE.read_text()
    bom_rows = parse_csv(bom.splitlines())
    assert any(row.activity_id == 'act-diaper-1' for row in bom_rows)

    unknown_csv = (
        'Type,Start Date/time,Time Zone,_activityKey,Note\n'
        'Weird,2026-06-15 17:00:00,UTC,act-weird,kept\n'
    )
    unknown_row = parse_csv(unknown_csv.splitlines())[0]
    assert unknown_row.mapped['archive']['original_type'] == 'Weird'


def test_commit_does_not_overwrite_without_apply_or_move_sibling_events():
    household, baby, actor = make_household()
    sibling = BabyProfile(household=household, name='Sibling')
    sibling.save(actor=actor)
    first = _stage(actor, household, baby)
    second = _stage(actor, household, baby)
    commit_batch(first, actor=actor, skip_errors=True)
    feed = Event.objects.get(baby=baby, source_activity_id='act-feed-1')
    original_version = feed.version
    commit_batch(second, actor=actor, skip_errors=True)
    feed.refresh_from_db()
    assert feed.version == original_version
    assert feed.baby_id == baby.pk

    sibling_batch = _stage(actor, household, sibling)
    commit_batch(sibling_batch, actor=actor, skip_errors=True)
    feed.refresh_from_db()
    assert feed.baby_id == baby.pk
    assert (
        Event.objects.filter(baby=sibling, source_activity_id='act-feed-1').count() == 0
    )


def test_rollback_reverts_updated_rows_instead_of_deleting_them():
    household, baby, actor = make_household()
    first = _stage(actor, household, baby)
    commit_batch(first, actor=actor, skip_errors=True)
    changed = FIXTURE.read_text().replace('synthetic note', 'synthetic note changed')
    follow = _stage(actor, household, baby, text=changed)
    row = follow.rows.get(source_activity_id='act-diaper-1')
    row.decision = 'apply'
    row.save(update_fields=['decision'])
    commit_batch(follow, actor=actor, skip_errors=True)
    diaper = Event.objects.get(source_activity_id='act-diaper-1')
    assert diaper.notes == 'synthetic note changed'
    rollback_batch(follow, actor=actor)
    diaper.refresh_from_db()
    assert diaper.deleted_at is None
    assert diaper.notes == 'synthetic note'


def test_imported_pump_archive_matches_sheet_fields():
    household, baby, actor = make_household()
    batch = stage_text(
        actor=actor,
        household=household,
        baby=baby,
        text=REAL_HEADERS.read_text(),
        filename='synthetic_real_headers.csv',
    )
    commit_batch(batch, actor=actor, skip_errors=True)
    pump = Event.objects.get(source_activity_id='act-pump')
    assert pump.archive['left_ml'] == 40
    assert pump.archive['right_ml'] == 80
    assert pump.archive['duration_seconds'] == 600
    assert pump.archive['ended_at']


def test_name_map_rejects_users_outside_the_household():
    household, baby, actor = make_household()
    member, membership = add_member(
        household, Role.PARENT, actor=actor, username='synth_active_caregiver'
    )
    _other_household, _other_baby, outsider = make_household()
    batch = _stage(actor, household, baby)
    with pytest.raises(ValidationError, match='household'):
        set_name_map(batch, {'Caregiver One': outsider.pk}, actor=actor)
    set_name_map(batch, {'Caregiver One': member.pk}, actor=actor)
    batch.refresh_from_db()
    assert batch.name_map['Caregiver One'] == str(member.pk)

    # Deactivating a mapped member before commit must be caught at commit time.
    membership.is_active = False
    membership.save(actor=actor, expected_version=membership.version)
    with pytest.raises(ValidationError, match='household'):
        commit_batch(batch, actor=actor, skip_errors=True)

    # Reactivating allows commit, and post-commit set_name_map is refused.
    membership.is_active = True
    membership.save(actor=actor, expected_version=membership.version)
    commit_batch(batch, actor=actor, skip_errors=True)
    batch.refresh_from_db()
    with pytest.raises(ValidationError, match='staged'):
        set_name_map(batch, {'Caregiver One': member.pk}, actor=actor)


def test_truncated_csv_cannot_be_committed_and_unknown_status_and_long_text_are_tracked():
    household, baby, actor = make_household()
    broken_csv = (
        'Type,Start Date/time,Time Zone,_activityKey,Diaper Status\n'
        'Diaper,2026-06-15 16:00:00,UTC,act-ok,Wet\n'
        'Diaper,"bad"quote,UTC,act-bad,Wet\n'
        'Diaper,2026-06-15 16:05:00,UTC,act-dropped,Dirty\n'
    )
    truncated = _stage(actor, household, baby, text=broken_csv)
    assert truncated.summary.get('truncated') is True
    with pytest.raises(ValidationError, match='syntax error'):
        commit_batch(truncated, actor=actor, skip_errors=True)

    status_v1 = (
        'Type,Start Date/time,Time Zone,_activityKey,[Diaper] Status\n'
        'Diaper,2026-06-15 16:00:00,UTC,act-unknown-status,Sparkly\n'
    )
    status_v2 = (
        'Type,Start Date/time,Time Zone,_activityKey,[Diaper] Status\n'
        'Diaper,2026-06-15 16:00:00,UTC,act-unknown-status,Glittery\n'
    )
    first = _stage(actor, household, baby, text=status_v1)
    commit_batch(first, actor=actor)
    follow = _stage(actor, household, baby, text=status_v2)
    changed_row = follow.rows.get(source_activity_id='act-unknown-status')
    assert changed_row.disposition == 'changed'

    long_note = 'n' * 2005
    long_caregiver = 'c' * 205
    long_csv = (
        'Type,Start Date/time,Time Zone,_activityKey,Diaper Status,Note,Created By Caregiver\n'
        f'Diaper,2026-06-15 16:00:00,UTC,act-long,Wet,{long_note},{long_caregiver}\n'
    )
    parsed = parse_csv(long_csv.splitlines())[0]
    codes = {item['code'] for item in parsed.warnings}
    assert 'note_truncated' in codes
    assert 'caregiver_name_truncated' in codes


def test_set_decisions_handles_uuid_activity_keys():
    household, baby, actor = make_household()
    activity_uuid = str(uuid.uuid4())
    csv_v1 = (
        'Type,Start Date/time,Time Zone,_activityKey,Diaper Status,Note\n'
        f'Diaper,2026-06-15 16:00:00,UTC,{activity_uuid},Wet,first note\n'
    )
    csv_v2 = (
        'Type,Start Date/time,Time Zone,_activityKey,Diaper Status,Note\n'
        f'Diaper,2026-06-15 16:00:00,UTC,{activity_uuid},Wet,second note\n'
    )
    first = _stage(actor, household, baby, text=csv_v1)
    commit_batch(first, actor=actor)
    follow = _stage(actor, household, baby, text=csv_v2)
    row = follow.rows.get(source_activity_id=activity_uuid)
    assert row.disposition == 'changed'
    set_decisions(follow, {activity_uuid: 'apply'})
    row.refresh_from_db()
    assert row.decision == 'apply'
    commit_batch(follow, actor=actor)
    diaper = Event.objects.get(source_activity_id=activity_uuid)
    assert diaper.notes == 'second note'


def test_parse_csv_stops_after_csv_error_and_error_row_does_not_block_later_valid_key():
    broken_mid = (
        'Type,Start Date/time,Time Zone,_activityKey,Diaper Status\n'
        'Diaper,2026-06-15 16:00:00,UTC,act-before,Wet\n'
        'Diaper,"bad"quote,UTC,act-bad,Wet\n'
        'Diaper,2026-06-15 16:05:00,UTC,act-after,Dirty\n'
    )
    parsed = parse_csv(broken_mid.splitlines())
    ids = [row.activity_id for row in parsed]
    assert 'act-before' in ids
    assert 'act-after' not in ids
    assert parsed[-1].classification == ImportRow.Classification.ERROR

    household, baby, actor = make_household()
    dup_after_error = (
        'Type,Start Date/time,Time Zone,_activityKey,Diaper Status\n'
        'Diaper,not-a-date,UTC,act-retry,Wet\n'
        'Diaper,2026-06-15 16:10:00,UTC,act-retry,Wet\n'
    )
    batch = _stage(actor, household, baby, text=dup_after_error)
    rows = list(batch.rows.order_by('row_number'))
    assert rows[0].classification == ImportRow.Classification.ERROR
    assert rows[0].disposition == 'blocked'
    assert rows[1].disposition == 'new'
    assert not any(item.get('code') == 'duplicate_in_file' for item in rows[1].warnings)
    commit_batch(batch, actor=actor, skip_errors=True)
    assert Event.objects.filter(baby=baby, source_activity_id='act-retry').count() == 1


def test_cross_baby_mismatch_is_flagged_during_staging_and_blocked_without_skip():
    household, baby, actor = make_household()
    sibling = BabyProfile(household=household, name='Other Baby')
    sibling.save(actor=actor)
    csv_text = (
        'Type,Start Date/time,Time Zone,_activityKey,Diaper Status\n'
        'Diaper,2026-06-15 16:00:00,UTC,act-cross-baby,Wet\n'
    )
    first = _stage(actor, household, baby, text=csv_text)
    commit_batch(first, actor=actor)
    staged_for_sibling = _stage(actor, household, sibling, text=csv_text)
    row = staged_for_sibling.rows.get(source_activity_id='act-cross-baby')
    assert row.classification == ImportRow.Classification.ERROR
    assert row.disposition == 'blocked'
    assert any(item.get('code') == 'different_baby' for item in row.warnings)
    with pytest.raises(ValidationError):
        commit_batch(staged_for_sibling, actor=actor, skip_errors=False)


def test_backfill_command_accepts_operator_actor():
    household, baby, actor = make_household()
    operator, _membership = add_member(
        household, Role.ADMIN, actor=actor, username='synth_backfill_op'
    )
    batch = stage_text(
        actor=actor,
        household=household,
        baby=baby,
        text=REAL_HEADERS.read_text(),
        filename='synthetic_real_headers.csv',
    )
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

    out = StringIO()
    call_command(
        'backfill_import_durations',
        '--batch',
        str(batch.pk),
        '--actor',
        operator.username,
        stdout=out,
    )
    assert 'failed=0' in out.getvalue()
    feed.refresh_from_db()
    assert feed.left_seconds == 600
    latest = (
        feed.history().filter(action=AuditEntry.Action.UPDATE).order_by('-seq').first()
    )
    assert latest is not None
    assert latest.actor_id == operator.pk


def test_rollback_handles_soft_deleted_updated_event_and_backfill_fills_pump_ml():
    household, baby, actor = make_household()
    first = _stage(actor, household, baby)
    commit_batch(first, actor=actor, skip_errors=True)
    changed = FIXTURE.read_text().replace('synthetic note', 'updated before delete')
    follow = _stage(actor, household, baby, text=changed)
    set_decisions(follow, {'act-diaper-1': 'apply'})
    commit_batch(follow, actor=actor, skip_errors=True)
    diaper = Event.objects.get(source_activity_id='act-diaper-1')
    diaper.delete(actor=actor, expected_version=diaper.version)

    rollback_batch(follow, actor=actor, decisions={str(diaper.pk): 'remove'})
    diaper = Event.all_objects.get(pk=diaper.pk)
    assert diaper.deleted_at is None
    assert diaper.notes == 'synthetic note'
    follow.refresh_from_db()
    assert follow.status == ImportBatch.Status.ROLLED_BACK

    pump_batch = stage_text(
        actor=actor,
        household=household,
        baby=baby,
        text=REAL_HEADERS.read_text(),
        filename='synthetic_real_headers.csv',
    )
    commit_batch(pump_batch, actor=actor, skip_errors=True)
    pump = Event.objects.get(source_activity_id='act-pump')
    archive = dict(pump.archive or {})
    archive.pop('left_ml', None)
    archive.pop('right_ml', None)
    archive.pop('mode', None)
    pump.archive = archive
    pump.save(actor=actor, expected_version=pump.version)
    link = pump.import_links.get()
    link.imported_version = pump.version
    link.save(update_fields=['imported_version'])

    out = StringIO()
    call_command(
        'backfill_import_durations',
        '--batch',
        str(pump_batch.pk),
        '--actor',
        actor.username,
        stdout=out,
    )
    pump.refresh_from_db()
    assert pump.archive['left_ml'] == 40
    assert pump.archive['right_ml'] == 80
    assert pump.archive['mode'] == 'sides'
