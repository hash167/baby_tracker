"""History card filters. Invalid names show every kind."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from tests.helpers import add_member, login, make_household
from tracker.extra_models import Role
from tracker.models import Event

pytestmark = pytest.mark.django_db


def _row(actor, baby, kind, note, **extra):
    when = timezone.now() - timedelta(minutes=20)
    event = Event(
        baby=baby,
        kind=kind,
        occurred_at=when,
        recorded_at=when,
        notes=note,
        **extra,
    )
    event.save(actor=actor)
    return event


def _seed(actor, baby):
    _row(actor, baby, Event.Kind.PUMP, 'filter pump note')
    _row(actor, baby, Event.Kind.DIAPER, 'filter diaper note', diaper_type='wet')
    _row(actor, baby, Event.Kind.SLEEP, 'filter sleep note')
    _row(actor, baby, Event.Kind.FEED, 'filter breast note')
    _row(actor, baby, Event.Kind.BOTTLE, 'filter bottle note')
    _row(
        actor, baby, Event.Kind.SOLIDS, 'filter solids note', archive={'foods': 'peas'}
    )
    gone = _row(actor, baby, Event.Kind.PUMP, 'filter deleted pump')
    gone.delete(actor=actor, expected_version=gone.version)


def test_each_card_filter_keeps_only_that_kind(client):
    household, baby, admin = make_household()
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_filter_parent'
    )
    _seed(parent, baby)
    login(client, parent)
    pump = client.get('/timeline/?kind=pump')
    assert pump.status_code == 200
    text = pump.content.decode()
    assert 'filter pump note' in text
    assert 'aria-current="page">Pump' in text
    assert 'filter diaper note' not in text
    assert 'filter sleep note' not in text
    assert 'filter breast note' not in text
    assert 'filter deleted pump' not in text
    feed = client.get('/timeline/?kind=feed').content.decode()
    assert 'filter breast note' in feed
    assert 'filter bottle note' in feed
    assert 'filter solids note' in feed
    assert 'filter pump note' not in feed
    assert 'aria-current="page">Feed' in feed
    diaper = client.get('/timeline/?kind=diaper').content.decode()
    assert 'filter diaper note' in diaper
    assert 'filter pump note' not in diaper
    sleep = client.get('/timeline/?kind=SLEEP').content.decode()
    assert 'filter sleep note' in sleep
    assert 'filter diaper note' not in sleep
    assert 'aria-current="page">Sleep' in sleep


def test_invalid_kind_shows_every_entry(client):
    household, baby, admin = make_household()
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_filter_invalid'
    )
    _seed(parent, baby)
    login(client, parent)
    page = client.get('/timeline/?kind=nope')
    assert page.status_code == 200
    text = page.content.decode()
    assert 'aria-current="page">All' in text
    assert 'filter pump note' in text
    assert 'filter diaper note' in text
    assert 'filter sleep note' in text


def test_partial_keeps_the_kind_filter(client):
    household, baby, admin = make_household()
    parent, _membership = add_member(
        household, Role.PARENT, actor=admin, username='synth_filter_partial'
    )
    _seed(parent, baby)
    login(client, parent)
    for path in (
        '/timeline/partial/?range=24h&kind=pump',
        '/timeline/partial/?range=48h&kind=pump',
        '/timeline/partial/?range=7d&kind=pump',
    ):
        body = client.get(path).content.decode()
        assert 'filter pump note' in body
        assert 'filter diaper note' not in body
        assert 'kind=pump' in body
