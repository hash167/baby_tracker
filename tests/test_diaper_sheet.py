"""Diaper sheet choices, including texture and color on dirty diapers."""

from __future__ import annotations

import logging

import pytest
from django.utils import timezone

from tests.helpers import make_household
from tracker.diapers import (
    create_diaper,
    diaper_bits,
    flags_for,
    type_from_flags,
    update_diaper,
)
from tracker.models import Event

pytestmark = pytest.mark.django_db


def test_flags_map_existing_kinds():
    assert flags_for('wet') == {'wet': True, 'dirty': False, 'dry': False}
    assert flags_for('dirty') == {'wet': False, 'dirty': True, 'dry': False}
    assert flags_for('both') == {'wet': True, 'dirty': True, 'dry': False}
    assert flags_for('dry') == {'wet': False, 'dirty': False, 'dry': True}
    assert type_from_flags(wet=True, dirty=False, dry=False) == 'wet'
    assert type_from_flags(wet=True, dirty=True, dry=False) == 'both'
    assert type_from_flags(wet=False, dirty=False, dry=True) == 'dry'


def test_dirty_options_edit_and_imported_labels(caplog):
    _household, baby, actor = make_household()
    when = timezone.now()
    caplog.set_level(logging.WARNING)
    wet, _replay = create_diaper(
        actor=actor,
        baby=baby,
        diaper_type='wet',
        occurred_at=when,
        notes='stay off the log',
        idempotency_key='diaper-wet',
    )
    assert wet.diaper_type == 'wet'
    assert wet.archive is None
    assert 'stay off the log' not in caplog.text
    dirty, _replay = create_diaper(
        actor=actor,
        baby=baby,
        diaper_type='dirty',
        occurred_at=when,
        notes='',
        idempotency_key='diaper-dirty',
        texture='mushy',
        color='brown',
        blowout=True,
        rash=True,
    )
    assert dirty.archive['dirty_texture'] == 'mushy'
    assert dirty.archive['dirty_color'] == 'brown'
    assert dirty.archive['blowout'] is True
    assert diaper_bits(dirty) == ['Mushy', 'Brown']
    dirty.archive = {'dirty_texture': 'MUSH', 'dirty_color': 'YELLOW'}
    dirty.save(actor=actor, expected_version=dirty.version)
    dirty.refresh_from_db()
    assert diaper_bits(dirty) == ['Mushy', 'Yellow']
    dry = update_diaper(
        actor=actor,
        event=dirty,
        diaper_type='dry',
        occurred_at=when,
        notes='',
        expected_version=dirty.version,
        texture='mushy',
        color='brown',
        blowout=False,
        rash=False,
        replace_detail=True,
    )
    assert dry.diaper_type == 'dry'
    assert diaper_bits(dry) == []
    assert Event.objects.filter(baby=baby, kind=Event.Kind.DIAPER).count() == 2
