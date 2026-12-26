"""Bottle, solids, combo sheets, Feed menu, audit actor, and isolation."""

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from tests.helpers import add_member, login, make_household
from tracker.bottles import last_bottle_ml
from tracker.extra_models import Role
from tracker.feed_sheets import save_bottle_sheet, save_combo, save_solids
from tracker.models import Event

pytestmark = pytest.mark.django_db


def _parent(client, *, username='synth_feed_sheet_parent'):
    household, baby, admin = make_household(timezone='UTC')
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username=username
    )
    login(client, parent)
    return household, baby, parent


def test_bottle_solids_and_combo_helpers_audit_and_replay():
    _household, baby, actor = make_household()
    when = timezone.now() - timedelta(minutes=30)
    first, replay = save_bottle_sheet(
        actor=actor,
        baby=baby,
        bottle_type='formula',
        volume='90',
        unit='ml',
        occurred_at=when,
        notes='',
        idempotency_key='bottle-1',
        now=when,
    )
    assert replay is False
    assert first.kind == Event.Kind.BOTTLE
    assert first.history().get().actor_id == actor.pk
    assert last_bottle_ml(baby) == 90
    again, replayed = save_bottle_sheet(
        actor=actor,
        baby=baby,
        bottle_type='breast_milk',
        volume='10',
        unit='ml',
        occurred_at=when,
        notes='',
        idempotency_key='bottle-1',
        now=when,
    )
    assert replayed is True and again.pk == first.pk
    edited, _replay = save_bottle_sheet(
        actor=actor,
        baby=baby,
        bottle_type='mixed',
        volume='3',
        unit='floz',
        occurred_at=when,
        notes='edited bottle',
        idempotency_key='bottle-edit',
        event_id=first.pk,
        expected_version=first.version,
        now=when,
    )
    assert edited.notes == 'edited bottle'
    assert edited.archive['bottle_type'] == 'mixed'
    assert edited.archive['volume']['unit'] == 'floz'
    solids, _replay = save_solids(
        actor=actor,
        baby=baby,
        foods='peas and rice',
        amount='2 tbsp',
        reaction='ate well',
        occurred_at=when,
        notes='',
        idempotency_key='solids-1',
        now=when,
    )
    assert solids.kind == Event.Kind.SOLIDS
    assert solids.archive['foods'] == 'peas and rice'
    assert solids.history().get().actor_id == actor.pk
    revised, _replay = save_solids(
        actor=actor,
        baby=baby,
        foods='banana',
        amount='1 tbsp',
        reaction='',
        occurred_at=when,
        notes='solids edit',
        idempotency_key='solids-edit',
        event_id=solids.pk,
        expected_version=solids.version,
        now=when,
    )
    assert revised.archive['foods'] == 'banana'
    assert revised.notes == 'solids edit'
    feed, bottle, combo_replayed = save_combo(
        actor=actor,
        baby=baby,
        occurred_at=when - timedelta(hours=1),
        left_seconds=300,
        right_seconds=0,
        bottle_type='breast_milk',
        volume='60',
        unit='ml',
        notes='combo',
        idempotency_key='combo-1',
        now=when,
    )
    assert combo_replayed is False
    assert feed.archive['combo_id'] == bottle.archive['combo_id']
    assert feed.left_seconds == 300
    assert bottle.archive['volume_ml'] == 60
    assert feed.history().filter(action='create').get().actor_id == actor.pk
    assert bottle.history().filter(action='create').get().actor_id == actor.pk
    assert feed.history().filter(action='update').get().actor_id == actor.pk
    replay_feed, replay_bottle, combo_replayed_again = save_combo(
        actor=actor,
        baby=baby,
        occurred_at=when,
        left_seconds=60,
        right_seconds=0,
        bottle_type='formula',
        volume='10',
        unit='ml',
        notes='',
        idempotency_key='combo-1',
        now=when,
    )
    assert combo_replayed_again is True
    assert replay_feed.pk == feed.pk
    assert replay_bottle.pk == bottle.pk
    with pytest.raises(ValidationError):
        save_bottle_sheet(
            actor=actor,
            baby=baby,
            bottle_type='formula',
            volume='nan',
            unit='ml',
            occurred_at=when,
            notes='',
            idempotency_key='bottle-nan',
            now=when,
        )


def test_feed_menu_and_sheet_routes_audit_and_cross_household(client):
    _household, baby, parent = _parent(client)
    menu = client.get('/feeds/sheet/')
    assert menu.status_code == 200
    body = menu.content.decode()
    assert 'Breastfeed' in body and 'Bottle Feed' in body
    assert 'Solids' in body and 'Combo Feed' in body
    bottle_sheet = client.get('/feeds/sheet/?kind=bottle')
    assert bottle_sheet.status_code == 200
    assert b'Bottle Feed' in bottle_sheet.content
    when = timezone.now().strftime('%Y-%m-%dT%H:%M')
    saved_bottle = client.post(
        '/feeds/',
        {
            'kind': 'bottle',
            'action': 'save',
            'bottle_type': 'formula',
            'volume': '80',
            'unit': 'ml',
            'occurred_at': when,
            'notes': 'http bottle',
            'idempotency_key': 'http-bottle',
        },
        HTTP_HX_REQUEST='true',
    )
    assert saved_bottle.status_code == 200
    assert 'Saved Bottle' in saved_bottle.content.decode()
    bottle = Event.objects.get(baby=baby, kind=Event.Kind.BOTTLE)
    assert bottle.notes == 'http bottle'
    assert bottle.history().get().actor_id == parent.pk
    edited = client.post(
        '/feeds/',
        {
            'kind': 'bottle',
            'action': 'save',
            'event_id': str(bottle.pk),
            'version': bottle.version,
            'bottle_type': 'breast_milk',
            'volume': '90',
            'unit': 'ml',
            'occurred_at': when,
            'notes': 'edited http bottle',
            'idempotency_key': 'http-bottle-edit',
        },
        HTTP_HX_REQUEST='true',
    )
    assert edited.status_code == 200
    bottle.refresh_from_db()
    assert bottle.notes == 'edited http bottle'
    saved_solids = client.post(
        '/feeds/',
        {
            'kind': 'solids',
            'action': 'save',
            'foods': 'oatmeal',
            'amount': '2 tbsp',
            'reaction': 'ok',
            'occurred_at': when,
            'notes': 'http solids',
            'idempotency_key': 'http-solids',
        },
        HTTP_HX_REQUEST='true',
    )
    assert saved_solids.status_code == 200
    assert 'Saved Solids' in saved_solids.content.decode()
    solids = Event.objects.get(baby=baby, kind=Event.Kind.SOLIDS)
    assert solids.archive['foods'] == 'oatmeal'
    edited_solids = client.post(
        '/feeds/',
        {
            'kind': 'solids',
            'action': 'save',
            'event_id': str(solids.pk),
            'version': solids.version,
            'foods': 'pear',
            'amount': '1 tbsp',
            'reaction': '',
            'occurred_at': when,
            'notes': 'edited solids',
            'idempotency_key': 'http-solids-edit',
        },
        HTTP_HX_REQUEST='true',
    )
    assert edited_solids.status_code == 200
    solids.refresh_from_db()
    assert solids.archive['foods'] == 'pear'
    saved_combo = client.post(
        '/feeds/',
        {
            'kind': 'combo',
            'action': 'save',
            'left_minutes': '5',
            'right_minutes': '0',
            'bottle_type': 'formula',
            'volume': '50',
            'unit': 'ml',
            'occurred_at': when,
            'notes': 'http combo',
            'idempotency_key': 'http-combo',
        },
        HTTP_HX_REQUEST='true',
    )
    assert saved_combo.status_code == 200
    assert 'Saved Combo feed' in saved_combo.content.decode()
    combo_feed = Event.objects.get(baby=baby, kind=Event.Kind.FEED, notes='http combo')
    combo_bottle = Event.objects.get(
        baby=baby, kind=Event.Kind.BOTTLE, notes='http combo'
    )
    assert combo_feed.archive['combo_id'] == combo_bottle.archive['combo_id']
    other, other_baby, other_admin = make_household(baby_name='Other Synth')
    outsider, _membership = add_member(
        other, Role.PARENT, actor=other_admin, username='synth_feed_sheet_outsider'
    )
    foreign, _replay = save_bottle_sheet(
        actor=outsider,
        baby=other_baby,
        bottle_type='formula',
        volume='40',
        unit='ml',
        occurred_at=timezone.now() - timedelta(minutes=5),
        notes='foreign bottle',
        idempotency_key='foreign-bottle',
    )
    login(client, parent)
    assert client.get(f'/feeds/sheet/?event={foreign.pk}').status_code == 404
    stolen = client.post(
        '/feeds/',
        {
            'kind': 'bottle',
            'action': 'save',
            'event_id': str(foreign.pk),
            'version': foreign.version,
            'bottle_type': 'formula',
            'volume': '1',
            'unit': 'ml',
            'occurred_at': when,
            'notes': 'stolen',
            'idempotency_key': 'steal-bottle',
        },
        HTTP_HX_REQUEST='true',
    )
    assert stolen.status_code == 400
    foreign.refresh_from_db()
    assert foreign.notes == 'foreign bottle'
    activity = client.get('/')
    assert b'data-open-feed' in activity.content
    assert b'>Feed</button>' in activity.content
    history = client.get('/history/')
    assert b'data-open-feed' in history.content
    opened = client.get(f'/feeds/sheet/?event={bottle.pk}')
    assert opened.status_code == 200
    assert b'Bottle Feed' in opened.content


def test_bottle_sheet_keeps_decimal_last_amount_and_plain_save_redirects(client):
    _household, baby, parent = _parent(client)
    when = timezone.now() - timedelta(minutes=10)
    save_bottle_sheet(
        actor=parent,
        baby=baby,
        bottle_type='formula',
        volume='90.5',
        unit='ml',
        occurred_at=when,
        notes='',
        idempotency_key='last-decimal-bottle',
        now=when,
    )
    sheet = client.get('/feeds/sheet/?kind=bottle')
    assert sheet.status_code == 200
    html = sheet.content.decode()
    assert 'Use last amount: 90.5 mL?' in html
    assert 'data-use-last="90.5"' in html
    saved = client.post(
        '/feeds/',
        {
            'kind': 'bottle',
            'action': 'save',
            'bottle_type': 'formula',
            'volume': '90.5',
            'unit': 'ml',
            'occurred_at': when.strftime('%Y-%m-%dT%H:%M'),
            'notes': 'plain bottle',
            'idempotency_key': 'plain-bottle-save',
        },
    )
    assert saved.status_code == 302
    assert saved['Location'].endswith('/history/')
    assert Event.objects.filter(baby=baby, notes='plain bottle').exists()


def test_feed_sheets_volume_bounds_edit_replay_combo_echo_and_404(client):
    _household, baby, parent = _parent(client)
    when = timezone.now() - timedelta(minutes=20)

    for bad_volume, unit in (('1e307', 'floz'), ('2001', 'ml'), ('100', 'floz')):
        with pytest.raises(ValidationError, match='2000'):
            save_bottle_sheet(
                actor=parent,
                baby=baby,
                bottle_type='formula',
                volume=bad_volume,
                unit=unit,
                occurred_at=when,
                notes='',
                idempotency_key=f'bad-vol-{bad_volume}-{unit}',
                now=when,
            )

    bottle, _r = save_bottle_sheet(
        actor=parent,
        baby=baby,
        bottle_type='formula',
        volume='90',
        unit='ml',
        occurred_at=when,
        notes='orig',
        idempotency_key='b-create-replay',
        now=when,
    )
    edited, replay = save_bottle_sheet(
        actor=parent,
        baby=baby,
        bottle_type='mixed',
        volume='100',
        unit='ml',
        occurred_at=when,
        notes='edited once',
        idempotency_key='b-edit-replay',
        event_id=bottle.pk,
        expected_version=bottle.version,
        now=when,
    )
    assert replay is False
    edited_again, replay = save_bottle_sheet(
        actor=parent,
        baby=baby,
        bottle_type='formula',
        volume='120',
        unit='ml',
        occurred_at=when,
        notes='should replay',
        idempotency_key='b-edit-replay',
        event_id=bottle.pk,
        expected_version=bottle.version,
        now=when,
    )
    assert replay is True and edited_again.pk == edited.pk
    edited.refresh_from_db()
    assert edited.notes == 'edited once'
    assert edited.archive['volume_ml'] == 100

    solids, _r = save_solids(
        actor=parent,
        baby=baby,
        foods='avocado',
        amount='1 tbsp',
        reaction='',
        occurred_at=when,
        notes='s-orig',
        idempotency_key='s-create-replay',
        now=when,
    )
    s_edit, replay = save_solids(
        actor=parent,
        baby=baby,
        foods='mango',
        amount='2 tbsp',
        reaction='',
        occurred_at=when,
        notes='s-edited',
        idempotency_key='s-edit-replay',
        event_id=solids.pk,
        expected_version=solids.version,
        now=when,
    )
    assert replay is False
    s_replay, replay = save_solids(
        actor=parent,
        baby=baby,
        foods='pear',
        amount='3 tbsp',
        reaction='',
        occurred_at=when,
        notes='s-should-replay',
        idempotency_key='s-edit-replay',
        event_id=solids.pk,
        expected_version=solids.version,
        now=when,
    )
    assert replay is True and s_replay.pk == s_edit.pk
    s_edit.refresh_from_db()
    assert s_edit.archive['foods'] == 'mango'

    # Combo sheet rejects ?event=<any event> with 404.
    assert client.get(f'/feeds/sheet/?kind=combo&event={bottle.pk}').status_code == 404
    assert client.get(f'/feeds/sheet/?kind=combo&event={solids.pk}').status_code == 404

    # Combo validation error echoes left_minutes, right_minutes, bottle_type, volume.
    bad_combo = client.post(
        '/feeds/',
        {
            'kind': 'combo',
            'action': 'save',
            'left_minutes': '7',
            'right_minutes': '4',
            'bottle_type': 'formula',
            'volume': '2500',
            'unit': 'ml',
            'occurred_at': when.strftime('%Y-%m-%dT%H:%M'),
            'notes': 'combo draft',
            'idempotency_key': 'bad-combo-echo',
        },
        HTTP_HX_REQUEST='true',
    )
    assert bad_combo.status_code == 400
    combo_html = bad_combo.content.decode()
    assert 'name="left_minutes" inputmode="numeric" value="7"' in combo_html
    assert 'name="right_minutes" inputmode="numeric" value="4"' in combo_html
    assert 'name="volume" inputmode="decimal" value="2500"' in combo_html
    assert 'value="formula" checked' in combo_html
    assert 'combo draft' in combo_html


def test_feed_sheets_preserve_archive_and_require_version(client):
    _household, baby, parent = _parent(client, username='synth_sheet_archive')
    when = timezone.now() - timedelta(minutes=20)

    imported = Event(
        baby=baby,
        kind=Event.Kind.BOTTLE,
        occurred_at=when,
        recorded_at=when,
        notes='imported note',
        archive={
            'bottle_type': 'formula',
            'bottle_type_raw': 'Formula',
            'formula_name': 'Stage 1',
            'breast_milk': {'ml': 0},
            'formula': {'ml': 120},
            'volume': {'amount': 120, 'unit': 'ml', 'ml': 120},
            'volume_ml': 120,
        },
    )
    imported.save(actor=parent)

    updated, _replay = save_bottle_sheet(
        actor=parent,
        baby=baby,
        bottle_type='formula',
        volume='120',
        unit='ml',
        occurred_at=when,
        notes='edited note',
        idempotency_key='imp-edit-1',
        event_id=imported.pk,
        expected_version=imported.version,
        now=when,
    )
    assert updated.notes == 'edited note'
    assert updated.archive['formula_name'] == 'Stage 1'
    assert updated.archive['bottle_type_raw'] == 'Formula'
    assert updated.archive['breast_milk'] == {'ml': 0}
    assert updated.archive['formula'] == {'ml': 120}

    with pytest.raises(ValidationError):
        save_bottle_sheet(
            actor=parent,
            baby=baby,
            bottle_type='formula',
            volume='120',
            unit='ml',
            occurred_at=when,
            notes='missing ver',
            idempotency_key='imp-edit-nover',
            event_id=updated.pk,
            expected_version=None,
            now=when,
        )

    solids, _r = save_solids(
        actor=parent,
        baby=baby,
        foods='pear',
        amount='2 tbsp',
        reaction='',
        occurred_at=when,
        notes='s1',
        idempotency_key='s-ver-create',
        now=when,
    )
    with pytest.raises(ValidationError):
        save_solids(
            actor=parent,
            baby=baby,
            foods='apple',
            amount='2 tbsp',
            reaction='',
            occurred_at=when,
            notes='missing ver',
            idempotency_key='s-ver-nover',
            event_id=solids.pk,
            expected_version=None,
            now=when,
        )

    # Changing bottle type or volume clears stale breakdown keys, keeps formula_name.
    retyped, _r = save_bottle_sheet(
        actor=parent,
        baby=baby,
        bottle_type='breast_milk',
        volume='60',
        unit='ml',
        occurred_at=when,
        notes='changed type and vol',
        idempotency_key='imp-edit-retype',
        event_id=updated.pk,
        expected_version=updated.version,
        now=when,
    )
    assert retyped.archive['formula_name'] == 'Stage 1'
    assert 'breast_milk' not in retyped.archive
    assert 'formula' not in retyped.archive
    assert 'bottle_type_raw' not in retyped.archive

    # Solids amount > 80 and reaction > 200 raise ValidationError instead of truncating.
    with pytest.raises(ValidationError):
        save_solids(
            actor=parent,
            baby=baby,
            foods='oatmeal',
            amount='a' * 81,
            reaction='',
            occurred_at=when,
            notes='',
            idempotency_key='s-long-amount',
            now=when,
        )
    with pytest.raises(ValidationError):
        save_solids(
            actor=parent,
            baby=baby,
            foods='oatmeal',
            amount='1 tbsp',
            reaction='r' * 201,
            occurred_at=when,
            notes='',
            idempotency_key='s-long-reaction',
            now=when,
        )

    # Missing bottle_type on error re-render does not pre-select breast_milk.
    bad_bottle = client.post(
        '/feeds/',
        {
            'kind': 'bottle',
            'action': 'save',
            'volume': '60',
            'unit': 'ml',
            'occurred_at': when.strftime('%Y-%m-%dT%H:%M'),
            'notes': 'no type',
            'idempotency_key': 'b-no-type-error',
        },
        HTTP_HX_REQUEST='true',
    )
    assert bad_bottle.status_code == 400
    assert b'value="breast_milk" checked' not in bad_bottle.content

    # Combo part-key collision raises ValidationError instead of hijacking an existing bottle.
    save_bottle_sheet(
        actor=parent,
        baby=baby,
        bottle_type='formula',
        volume='90',
        unit='ml',
        occurred_at=when,
        notes='existing bottle',
        idempotency_key='combo-clash:bottle',
        now=when,
    )
    with pytest.raises(ValidationError):
        save_combo(
            actor=parent,
            baby=baby,
            occurred_at=when,
            left_seconds=60,
            right_seconds=0,
            bottle_type='breast_milk',
            volume='50',
            unit='ml',
            notes='should not hijack',
            idempotency_key='combo-clash',
            now=when,
        )
