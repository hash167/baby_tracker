"""Nara import upload, preview, commit, rollback, roles, and isolation."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings

from tests.factories import SYNTHETIC_PASSWORD
from tests.helpers import add_member, login, make_household
from tracker.extra_models import ImportBatch, Role
from tracker.models import Event
from tracker.nara import commit_batch, stage_text

pytestmark = pytest.mark.django_db
FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'nara' / 'synthetic_basic.csv'


def _csv_upload(name='synthetic_basic.csv', content=None, content_type='text/csv'):
    payload = FIXTURE.read_bytes() if content is None else content
    return SimpleUploadedFile(name, payload, content_type=content_type)


def _member(household, actor, role, username):
    user, membership = add_member(household, role, actor=actor, username=username)
    return user, membership


def _parent_client(client, *, username='synth_import_parent'):
    household, baby, admin = make_household()
    parent, _membership = _member(household, admin, Role.PARENT, username)
    login(client, parent)
    return household, baby, parent


def test_parent_uploads_previews_commits_and_rolls_back(client):
    household, baby, parent = _parent_client(client)
    home = client.get('/import/')
    assert home.status_code == 200
    body = home.content.decode()
    assert 'Stage preview' in body
    assert 'href="/import/"' in body
    assert Event.objects.count() == 0

    staged = client.post('/import/upload/', {'export': _csv_upload()})
    assert staged.status_code == 302
    batch = ImportBatch.objects.get(household=household)
    assert staged['Location'] == f'/import/{batch.pk}/'
    assert batch.status == ImportBatch.Status.STAGED
    assert batch.baby_id == baby.pk
    assert Event.objects.count() == 0

    preview = client.get(f'/import/{batch.pk}/')
    assert preview.status_code == 200
    preview_body = preview.content.decode()
    assert 'Preview' in preview_body
    assert 'unknown_enum' in preview_body
    assert 'Caregiver One' in preview_body
    assert 'Download original CSV' in preview_body

    download = client.get(f'/import/{batch.pk}/file/')
    assert download.status_code == 200
    assert download['Cache-Control'] == 'no-store'
    assert download.content == FIXTURE.read_bytes()
    assert 'attachment' in download['Content-Disposition']
    assert 'synthetic_basic.csv' in download['Content-Disposition']

    committed = client.post(f'/import/{batch.pk}/commit/')
    assert committed.status_code == 302
    assert committed['Location'] == f'/import/{batch.pk}/'
    batch.refresh_from_db()
    assert batch.status == ImportBatch.Status.COMMITTED
    assert Event.objects.filter(
        household=household, source_activity_id='act-feed-1'
    ).exists()
    feed = Event.objects.get(source_activity_id='act-feed-1')
    assert feed.created_by_id == parent.pk

    rollback_page = client.get(f'/import/{batch.pk}/rollback/')
    assert rollback_page.status_code == 200
    rolled = client.post(f'/import/{batch.pk}/rollback/')
    assert rolled.status_code == 302
    batch.refresh_from_db()
    assert batch.status == ImportBatch.Status.ROLLED_BACK
    assert not Event.objects.filter(source_activity_id='act-feed-1').exists()


def test_preview_saves_name_map_and_changed_row_decision(client):
    household, baby, parent = _parent_client(client, username='synth_import_mapper')
    first = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text=FIXTURE.read_text(),
        filename='synthetic_basic.csv',
    )
    mapped = client.post(
        f'/import/{first.pk}/',
        {
            'map-Caregiver One': str(parent.pk),
            'map-Caregiver Two': 'not-a-member',
        },
    )
    assert mapped.status_code == 302
    first.refresh_from_db()
    assert first.name_map.get('Caregiver One') == str(parent.pk)
    assert first.name_map.get('Caregiver Two') == ''
    committed = client.post(f'/import/{first.pk}/commit/')
    assert committed.status_code == 302
    feed = Event.objects.get(source_activity_id='act-feed-1')
    assert feed.attributed_to_id == parent.pk

    changed = FIXTURE.read_text().replace('synthetic note', 'synthetic note changed')
    batch = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text=changed,
        filename='changed.csv',
    )
    row = batch.rows.get(source_activity_id='act-diaper-1')
    assert row.disposition == 'changed'
    saved = client.post(
        f'/import/{batch.pk}/',
        {f'decision-{row.pk}': 'apply'},
    )
    assert saved.status_code == 302
    row.refresh_from_db()
    assert row.decision == 'apply'
    applied = client.post(f'/import/{batch.pk}/commit/')
    assert applied.status_code == 302
    diaper = Event.objects.get(source_activity_id='act-diaper-1')
    assert diaper.notes == 'synthetic note changed'


def test_rollback_requires_choice_for_edited_records(client):
    household, baby, parent = _parent_client(client, username='synth_import_rollback')
    batch = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text=FIXTURE.read_text(),
    )
    commit_batch(batch, actor=parent, skip_errors=True)
    edited = Event.objects.get(source_activity_id='act-diaper-1')
    edited.notes = 'kept after import'
    edited.save(actor=parent, expected_version=edited.version)

    blocked = client.post(f'/import/{batch.pk}/rollback/')
    assert blocked.status_code == 400
    assert b'Choose keep or remove' in blocked.content
    batch.refresh_from_db()
    assert batch.status == ImportBatch.Status.COMMITTED

    kept = client.post(
        f'/import/{batch.pk}/rollback/',
        {f'choice-{edited.pk}': 'keep'},
    )
    assert kept.status_code == 302
    edited.refresh_from_db()
    assert edited.notes == 'kept after import'
    assert edited.deleted_at is None
    batch.refresh_from_db()
    assert batch.status == ImportBatch.Status.ROLLED_BACK


def test_caregiver_cannot_use_import_views(client):
    household, baby, admin = make_household()
    parent, _parent = _member(household, admin, Role.PARENT, 'synth_import_owner')
    caregiver, _care = _member(
        household, admin, Role.CAREGIVER, 'synth_import_caregiver'
    )
    batch = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text=FIXTURE.read_text(),
    )
    login(client, caregiver)
    home = client.get('/')
    assert b'href="/import/"' not in home.content
    assert client.get('/import/').status_code == 403
    assert client.post('/import/upload/', {'export': _csv_upload()}).status_code == 403
    assert client.get(f'/import/{batch.pk}/').status_code == 403
    assert client.post(f'/import/{batch.pk}/commit/').status_code == 403
    assert client.post(f'/import/{batch.pk}/abandon/').status_code == 403
    assert client.get(f'/import/{batch.pk}/rollback/').status_code == 403
    assert client.get(f'/import/{batch.pk}/file/').status_code == 403
    batch.refresh_from_db()
    assert batch.status == ImportBatch.Status.STAGED
    assert Event.objects.count() == 0


def test_admin_can_open_import_and_anonymous_is_sent_to_login(client):
    household, _baby, admin = make_household()
    admin_user, _membership = _member(
        household, admin, Role.ADMIN, 'synth_import_admin'
    )
    anon = client.get('/import/')
    assert anon.status_code == 302
    assert '/login/' in anon['Location']
    login(client, admin_user)
    assert client.get('/import/').status_code == 200
    assert b'href="/import/"' in client.get('/').content


def test_cross_household_batches_are_hidden(client):
    household_a, baby_a, admin_a = make_household()
    parent_a, _a = _member(household_a, admin_a, Role.PARENT, 'synth_import_a')
    household_b, baby_b, admin_b = make_household(baby_name='Other Synth')
    parent_b, _b = _member(household_b, admin_b, Role.PARENT, 'synth_import_b')
    batch_a = stage_text(
        actor=parent_a,
        household=household_a,
        baby=baby_a,
        text=FIXTURE.read_text(),
        filename='house-a.csv',
    )
    commit_batch(batch_a, actor=parent_a, skip_errors=True)
    batch_b = stage_text(
        actor=parent_b,
        household=household_b,
        baby=baby_b,
        text=FIXTURE.read_text(),
        filename='house-b.csv',
    )

    login(client, parent_b)
    home = client.get('/import/')
    assert home.status_code == 200
    listed = {batch.pk for batch in home.context['batches']}
    assert batch_b.pk in listed
    assert batch_a.pk not in listed
    assert client.get(f'/import/{batch_a.pk}/').status_code == 404
    assert client.post(f'/import/{batch_a.pk}/commit/').status_code == 404
    assert client.post(f'/import/{batch_a.pk}/rollback/').status_code == 404
    assert client.get(f'/import/{batch_a.pk}/file/').status_code == 404
    assert Event.objects.filter(
        household=household_a, source_activity_id='act-feed-1'
    ).exists()
    batch_a.refresh_from_db()
    assert batch_a.status == ImportBatch.Status.COMMITTED


def test_upload_rejects_bad_type_size_and_missing_csrf(client):
    _household, _baby, _parent = _parent_client(client, username='synth_import_checks')
    missing = client.post('/import/upload/', {})
    assert missing.status_code == 400
    assert b'Choose a CSV file.' in missing.content

    wrong_type = client.post(
        '/import/upload/',
        {'export': _csv_upload(name='notes.txt', content_type='text/plain')},
    )
    assert wrong_type.status_code == 400
    assert b'Upload a .csv file.' in wrong_type.content

    binary = client.post(
        '/import/upload/',
        {
            'export': _csv_upload(
                name='payload.csv',
                content=b'\xff\xfe not utf-8',
                content_type='text/csv',
            )
        },
    )
    assert binary.status_code == 400
    assert b'The file could not be read.' in binary.content

    with override_settings(IMPORT_MAX_BYTES=32):
        too_big = client.post('/import/upload/', {'export': _csv_upload()})
    assert too_big.status_code == 400
    assert b'That file is too large.' in too_big.content
    assert ImportBatch.objects.count() == 0

    csrf_client = Client(enforce_csrf_checks=True)
    login_page = csrf_client.get('/login/')
    token = csrf_client.cookies['csrftoken'].value
    signed_in = csrf_client.post(
        '/login/',
        {
            'username': 'synth_import_checks',
            'password': SYNTHETIC_PASSWORD,
            'next': '/',
            'csrfmiddlewaretoken': token,
        },
    )
    assert signed_in.status_code == 302
    blocked = csrf_client.post('/import/upload/', {'export': _csv_upload()})
    assert blocked.status_code == 403
    assert ImportBatch.objects.count() == 0
    assert login_page.status_code == 200


def test_abandon_leaves_timeline_unchanged(client):
    household, baby, parent = _parent_client(client, username='synth_import_abandon')
    batch = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text=FIXTURE.read_text(),
    )
    abandoned = client.post(f'/import/{batch.pk}/abandon/')
    assert abandoned.status_code == 302
    batch.refresh_from_db()
    assert batch.status == ImportBatch.Status.ABANDONED
    assert Event.objects.count() == 0
    preview = client.get(f'/import/{batch.pk}/')
    assert preview.status_code == 200
    assert b'abandoned' in preview.content
    assert b'Download original CSV' not in preview.content


def test_upload_accepts_utf8_bom(client):
    _household, _baby, _parent = _parent_client(client, username='synth_import_bom')
    bom = client.post(
        '/import/upload/',
        {'export': _csv_upload(content=b'\xef\xbb\xbf' + FIXTURE.read_bytes())},
    )
    assert bom.status_code == 302
    staged = ImportBatch.objects.get()
    assert staged.rows.filter(source_activity_id='act-diaper-1').exists()


def test_preview_ignores_foreign_or_invalid_decisions(client):
    household, baby, parent = _parent_client(client, username='synth_import_decisions')
    batch = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text=FIXTURE.read_text().replace('synthetic note', 'synthetic note changed'),
    )
    row = batch.rows.get(source_activity_id='act-diaper-1')
    response = client.post(
        f'/import/{batch.pk}/',
        {
            f'decision-{row.pk}': 'drop-table',
            'decision-not-a-uuid': 'apply',
            f'decision-{uuid.uuid4()}': 'apply',
        },
    )
    assert response.status_code == 302
    row.refresh_from_db()
    assert row.decision == 'pending'


def test_commit_saves_posted_choices_before_importing(client):
    household, baby, parent = _parent_client(
        client, username='synth_import_commit_choices'
    )
    first = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text=FIXTURE.read_text(),
    )
    commit_batch(first, actor=parent, skip_errors=True)
    changed = FIXTURE.read_text().replace('synthetic note', 'synthetic note changed')
    batch = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text=changed,
        filename='changed.csv',
    )
    row = batch.rows.get(source_activity_id='act-diaper-1')
    sleep_row = batch.rows.get(source_activity_id='act-sleep-1')
    assert row.disposition == 'changed'
    committed = client.post(
        f'/import/{batch.pk}/commit/',
        {
            f'decision-{row.pk}': 'apply',
            f'decision-{sleep_row.pk}': 'apply',
            'map-Caregiver Two': str(parent.pk),
        },
    )
    assert committed.status_code == 302
    batch.refresh_from_db()
    assert batch.status == ImportBatch.Status.COMMITTED
    assert batch.name_map.get('Caregiver Two') == str(parent.pk)
    diaper = Event.objects.get(source_activity_id='act-diaper-1')
    assert diaper.notes == 'synthetic note changed'
    sleep = Event.objects.get(source_activity_id='act-sleep-1')
    assert sleep.attributed_to_id == parent.pk


def test_preview_page_change_saves_choices_and_bounds_form_to_current_page(client):
    household, baby, parent = _parent_client(client, username='synth_import_page_save')
    rows_v1 = [
        'Type,Start Date/time,Time Zone,_activityKey,[Diaper] Status,Note,Created By Caregiver'
    ]
    rows_v2 = [
        'Type,Start Date/time,Time Zone,_activityKey,[Diaper] Status,Note,Created By Caregiver'
    ]
    for idx in range(105):
        rows_v1.append(
            f'Diaper,2026-06-15 16:{idx % 60:02d}:00,UTC,act-p-{idx:03d},Wet,v1-{idx},Caregiver One'
        )
        rows_v2.append(
            f'Diaper,2026-06-15 16:{idx % 60:02d}:00,UTC,act-p-{idx:03d},Wet,v2-{idx},Caregiver One'
        )
    first = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text='\n'.join(rows_v1) + '\n',
    )
    commit_batch(first, actor=parent)
    batch = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text='\n'.join(rows_v2) + '\n',
    )
    page1 = client.get(f'/import/{batch.pk}/')
    assert page1.status_code == 200
    body = page1.content.decode()
    assert 'Save and next rows' in body
    assert 'Changed records on other pages' not in body
    assert body.count('name="decision-') == 100

    first_row = batch.rows.order_by('record_type', 'row_number').first()
    moved = client.post(
        f'/import/{batch.pk}/',
        {
            f'decision-{first_row.pk}': 'apply',
            'map-Caregiver One': str(parent.pk),
            'next_page': '2',
        },
    )
    assert moved.status_code == 302
    assert moved['Location'] == f'/import/{batch.pk}/?page=2'
    first_row.refresh_from_db()
    batch.refresh_from_db()
    assert first_row.decision == 'apply'
    assert batch.name_map.get('Caregiver One') == str(parent.pk)


def test_rollback_rejects_non_committed_batches_and_persists_saved_choices(client):
    household, baby, parent = _parent_client(client, username='synth_import_rb_guard')
    staged = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text=FIXTURE.read_text(),
    )
    get_staged = client.get(f'/import/{staged.pk}/rollback/')
    assert get_staged.status_code == 400
    assert b'Only a committed batch can be rolled back.' in get_staged.content
    assert b'<form' not in get_staged.content

    commit_batch(staged, actor=parent, skip_errors=True)
    edited_a = Event.objects.get(source_activity_id='act-diaper-1')
    edited_a.notes = 'edited a'
    edited_a.save(actor=parent, expected_version=edited_a.version)
    edited_b = Event.objects.get(source_activity_id='act-feed-1')
    edited_b.notes = 'edited b'
    edited_b.save(actor=parent, expected_version=edited_b.version)

    saved = client.post(
        f'/import/{staged.pk}/rollback/',
        {f'choice-{edited_a.pk}': 'keep', 'action': 'save'},
    )
    assert saved.status_code == 302
    rolled = client.post(
        f'/import/{staged.pk}/rollback/',
        {f'choice-{edited_b.pk}': 'remove'},
    )
    assert rolled.status_code == 302
    edited_a.refresh_from_db()
    assert edited_a.deleted_at is None
    assert edited_a.notes == 'edited a'
    assert not Event.objects.filter(pk=edited_b.pk).exists()

    post_again = client.post(f'/import/{staged.pk}/rollback/')
    assert post_again.status_code == 400
    assert b'Only a committed batch can be rolled back.' in post_again.content


def test_import_home_paginates_and_filters_committed_batches(client):
    household, baby, parent = _parent_client(client, username='synth_import_home_page')
    committed = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text=FIXTURE.read_text(),
        filename='older-committed.csv',
    )
    commit_batch(committed, actor=parent, skip_errors=True)
    for idx in range(21):
        stage_text(
            actor=parent,
            household=household,
            baby=baby,
            text='Type,Start Date/time,Time Zone,_activityKey,[Diaper] Status\n'
            f'Diaper,2026-06-15 16:00:00,UTC,act-extra-{idx},Wet\n',
            filename=f'draft-{idx}.csv',
        )
    page2 = client.get('/import/?page=2')
    assert page2.status_code == 200
    assert any(b.pk == committed.pk for b in page2.context['batches'])

    only_committed = client.get('/import/?status=committed')
    assert only_committed.status_code == 200
    assert [b.pk for b in only_committed.context['batches']] == [committed.pk]

    bad_upload = client.post('/import/upload/', {})
    assert bad_upload.status_code == 400
    assert b'href="/import/?page=2"' in bad_upload.content


def test_commit_blocks_pending_changed_rows_and_non_staged_batches_with_preview_action(
    client,
):
    household, baby, parent = _parent_client(
        client, username='synth_import_commit_guard'
    )
    first = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text=FIXTURE.read_text(),
    )
    commit_batch(first, actor=parent, skip_errors=True)
    repeat_commit = client.post(f'/import/{first.pk}/commit/')
    assert repeat_commit.status_code == 400
    assert b'This batch is not staged.' in repeat_commit.content

    changed = FIXTURE.read_text().replace('synthetic note', 'needs explicit choice')
    batch = stage_text(
        actor=parent,
        household=household,
        baby=baby,
        text=changed,
    )
    blocked = client.post(f'/import/{batch.pk}/commit/')
    assert blocked.status_code == 400
    body = blocked.content.decode()
    assert 'Choose Keep existing or Apply update' in body
    assert f'action="/import/{batch.pk}/"' in body
