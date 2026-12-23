"""Diaper creates and corrections. Notes stay on the row, not in logs."""

from __future__ import annotations

import logging

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from tracker.clock import ensure_aware, reject_if_too_far_future, require_key
from tracker.extra_models import RequestKey
from tracker.models import Event

logger = logging.getLogger(__name__)

DIAPER_TYPES = {choice for choice, _label in Event.DiaperType.choices}

# Text is the label. The mark is a second cue so the type is not color alone.
DIAPER_LABELS = {
    'wet': 'Wet',
    'dirty': 'Dirty',
    'both': 'Wet + dirty',
    'dry': 'Dry',
}
DIAPER_MARKS = {
    'wet': '●',
    'dirty': '■',
    'both': '◆',
    'dry': '○',
}

TEXTURES = (
    ('runny', 'Runny'),
    ('mucousy', 'Mucousy'),
    ('mushy', 'Mushy'),
    ('solid', 'Solid'),
    ('pebbles', 'Pebbles'),
)
COLORS = (
    ('black', 'Black', '#1c1c1c'),
    ('green', 'Green', '#3d7a3a'),
    ('yellow', 'Yellow', '#e0b000'),
    ('brown', 'Brown', '#6a3412'),
    ('red', 'Red', '#a32020'),
    ('gray', 'Gray', '#8a8f98'),
)
TEXTURE_ALIASES = {
    'runny': 'runny',
    'mucous': 'mucousy',
    'mucousy': 'mucousy',
    'mucus': 'mucousy',
    'mush': 'mushy',
    'mushy': 'mushy',
    'solid': 'solid',
    'pebbles': 'pebbles',
    'pebble': 'pebbles',
}
COLOR_ALIASES = {
    'black': 'black',
    'green': 'green',
    'yellow': 'yellow',
    'brown': 'brown',
    'red': 'red',
    'gray': 'gray',
    'grey': 'gray',
}


def flags_for(diaper_type: str) -> dict:
    """Map a stored kind onto the wet, dirty, and dry toggles."""
    return {
        'wet': diaper_type in (Event.DiaperType.WET, Event.DiaperType.BOTH),
        'dirty': diaper_type in (Event.DiaperType.DIRTY, Event.DiaperType.BOTH),
        'dry': diaper_type == Event.DiaperType.DRY,
    }


def type_from_flags(*, wet: bool, dirty: bool, dry: bool) -> str:
    if dry and (wet or dirty):
        raise ValidationError(
            {'diaper_type': 'Dry cannot be combined with wet or dirty.'}
        )
    if dry:
        return Event.DiaperType.DRY
    if wet and dirty:
        return Event.DiaperType.BOTH
    if wet:
        return Event.DiaperType.WET
    if dirty:
        return Event.DiaperType.DIRTY
    raise ValidationError({'diaper_type': 'Choose wet, dirty, both, or dry.'})


def normalize_texture(value: str) -> str:
    return TEXTURE_ALIASES.get((value or '').strip().lower(), '')


def normalize_color(value: str) -> str:
    return COLOR_ALIASES.get((value or '').strip().lower(), '')


def texture_label(value: str) -> str:
    key = normalize_texture(value)
    if key:
        return dict(TEXTURES)[key]
    text = (value or '').strip()
    return text.title() if text else ''


def color_label(value: str) -> str:
    key = normalize_color(value)
    if key:
        return {code: label for code, label, _swatch in COLORS}[key]
    text = (value or '').strip()
    return text.title() if text else ''


def diaper_bits(event) -> list[str]:
    """Texture and color for a dirty diaper. Notes are not included."""
    if event.diaper_type not in (Event.DiaperType.DIRTY, Event.DiaperType.BOTH):
        return []
    archive = event.archive if isinstance(event.archive, dict) else {}
    bits = []
    texture = texture_label(archive.get('dirty_texture') or '')
    color = color_label(archive.get('dirty_color') or '')
    if texture:
        bits.append(texture)
    if color:
        bits.append(color)
    return bits


def _replay_event(existing: RequestKey, baby):
    if existing.event_id is None or existing.event is None:
        raise ValidationError(
            {
                'idempotency_key': (
                    'This request key was already used for a deleted entry.'
                )
            }
        )
    if (
        existing.event.household_id != baby.household_id
        or existing.event.baby_id != baby.pk
    ):
        raise ValidationError(
            {'idempotency_key': 'This request key belongs to a different baby.'}
        )
    return existing.event


def create_diaper(
    *,
    actor,
    baby,
    diaper_type: str,
    occurred_at,
    notes: str,
    idempotency_key: str,
    texture: str = '',
    color: str = '',
    blowout: bool = False,
    rash: bool = False,
    now=None,
):
    key = require_key(idempotency_key)
    diaper_type = _require_type(diaper_type)
    occurred_at = ensure_aware(occurred_at, 'occurred_at')
    reject_if_too_far_future(occurred_at, now=now)
    notes = _notes(notes)
    archive = _detail_archive(
        diaper_type,
        texture=texture,
        color=color,
        blowout=blowout,
        rash=rash,
        previous=None,
    )

    existing = (
        RequestKey.objects.filter(actor=actor, scope='diaper', key=key)
        .select_related('event')
        .first()
    )
    if existing is not None:
        return _replay_event(existing, baby), True

    now = now or timezone.now()
    try:
        with transaction.atomic():
            event = Event(
                baby=baby,
                kind=Event.Kind.DIAPER,
                diaper_type=diaper_type,
                occurred_at=occurred_at,
                notes=notes,
                recorded_at=now,
                archive=archive,
            )
            event.save(actor=actor)
            RequestKey.objects.create(
                actor=actor,
                scope='diaper',
                key=key,
                action='create',
                event=event,
            )
    except IntegrityError:
        existing = (
            RequestKey.objects.filter(actor=actor, scope='diaper', key=key)
            .select_related('event')
            .first()
        )
        if existing is None:
            raise
        return _replay_event(existing, baby), True
    return event, False


def update_diaper(
    *,
    actor,
    event,
    diaper_type: str,
    occurred_at,
    notes: str,
    expected_version: int,
    texture: str = '',
    color: str = '',
    blowout: bool = False,
    rash: bool = False,
    replace_detail: bool = False,
    now=None,
):
    if event.kind != Event.Kind.DIAPER:
        raise ValidationError({'event': 'Event is not a diaper entry.'})
    diaper_type = _require_type(diaper_type)
    occurred_at = ensure_aware(occurred_at, 'occurred_at')
    reject_if_too_far_future(occurred_at, now=now)
    notes = _notes(notes)
    previous_state = (event.diaper_type, event.occurred_at, event.notes, event.archive)
    event.diaper_type = diaper_type
    event.occurred_at = occurred_at
    event.notes = notes
    if replace_detail:
        event.archive = _detail_archive(
            diaper_type,
            texture=texture,
            color=color,
            blowout=blowout,
            rash=rash,
            previous=event.archive,
        )
    elif diaper_type not in (Event.DiaperType.DIRTY, Event.DiaperType.BOTH):
        event.archive = _clear_dirty_detail(event.archive)
    try:
        event.save(actor=actor, expected_version=expected_version)
    except Exception:
        (
            event.diaper_type,
            event.occurred_at,
            event.notes,
            event.archive,
        ) = previous_state
        raise
    return event


def _require_type(diaper_type: str) -> str:
    if diaper_type not in DIAPER_TYPES:
        raise ValidationError({'diaper_type': 'Choose wet, dirty, both, or dry.'})
    return diaper_type


def _notes(notes: str) -> str:
    notes = notes or ''
    if len(notes) > 2000:
        raise ValidationError({'notes': 'Notes are limited to 2000 characters.'})
    return notes


_DIAPER_DETAIL_KEYS = ('dirty_texture', 'dirty_color', 'blowout', 'rash')


def _clear_dirty_detail(previous):
    if not isinstance(previous, dict):
        return previous
    data = dict(previous)
    data['dirty_texture'] = ''
    data['dirty_color'] = ''
    return _prune_empty_detail(data)


def _prune_empty_detail(data: dict):
    detail = data.get('detail')
    detail_text = detail.strip() if isinstance(detail, str) else ''
    if (
        not data.get('dirty_texture')
        and not data.get('dirty_color')
        and not data.get('blowout')
        and not data.get('rash')
        and not detail_text
    ):
        for key in _DIAPER_DETAIL_KEYS:
            data.pop(key, None)
        return data or None
    return data


def _detail_archive(diaper_type, *, texture, color, blowout, rash, previous):
    dirty = diaper_type in (Event.DiaperType.DIRTY, Event.DiaperType.BOTH)
    data = dict(previous) if isinstance(previous, dict) else {}
    data['dirty_texture'] = normalize_texture(texture) if dirty else ''
    data['dirty_color'] = normalize_color(color) if dirty else ''
    data['blowout'] = bool(blowout)
    data['rash'] = bool(rash)
    return _prune_empty_detail(data)


def log_save_failure() -> None:
    """Count a failed save without the note or any other field value."""
    logger.warning('diaper save failed')
