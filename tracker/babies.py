"""Household babies and each member's selected baby.

Every household member can see every baby in that household. The selected
baby is stored on the membership so a phone and a desktop stay in sync.
A missing or deleted selection falls back to the household's first baby.
"""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import transaction

from tracker.exceptions import VersionConflict
from tracker.extra_models import Membership
from tracker.models import BabyProfile


def clean_baby_name(value) -> str:
    name = (value or '').strip()
    if not name:
        raise ValidationError({'name': 'Enter a baby name.'})
    if len(name) > 200:
        raise ValidationError({'name': 'Use at most 200 characters.'})
    return name


def household_babies(household):
    if household is None:
        return []
    return list(
        BabyProfile.objects.filter(household=household).order_by('created_at', 'id')
    )


def baby_in_household(household, baby_id):
    if household is None or not baby_id:
        return None
    try:
        return BabyProfile.objects.filter(pk=baby_id, household=household).first()
    except ValidationError, ValueError, TypeError:
        return None


def active_baby_for(membership):
    """Return the membership's live selected baby, or the first household baby."""
    if membership is None:
        return None
    babies = household_babies(membership.household)
    if not babies:
        return None
    selected_id = membership.active_baby_id
    if selected_id:
        for baby in babies:
            if baby.pk == selected_id:
                return baby
    return babies[0]


def create_baby(*, actor, household, name):
    baby = BabyProfile(household=household, name=clean_baby_name(name))
    baby.save(actor=actor)
    return baby


def rename_baby(*, actor, baby, name, expected_version=None):
    baby.name = clean_baby_name(name)
    baby.save(
        actor=actor,
        expected_version=baby.version if expected_version is None else expected_version,
    )
    baby.refresh_from_db()
    return baby


@transaction.atomic
def select_active_baby(*, actor, membership, baby):
    locked = Membership.objects.select_for_update().get(pk=membership.pk)
    if baby is None or baby.deleted_at is not None:
        raise ValidationError({'baby': 'Choose a baby in this household.'})
    if baby.household_id != locked.household_id:
        raise ValidationError({'baby': 'Baby belongs to a different household.'})
    live = BabyProfile.objects.filter(
        pk=baby.pk,
        household_id=locked.household_id,
    ).first()
    if live is None:
        raise ValidationError({'baby': 'Choose a baby in this household.'})
    if locked.active_baby_id == live.pk:
        membership.active_baby_id = live.pk
        membership.active_baby = live
        return locked
    locked.active_baby = live
    try:
        locked.save(actor=actor, expected_version=locked.version)
    except VersionConflict:
        locked = Membership.objects.select_for_update().get(pk=membership.pk)
        locked.active_baby = live
        locked.save(actor=actor, expected_version=locked.version)
    membership.active_baby_id = locked.active_baby_id
    membership.active_baby = live
    membership.version = locked.version
    return locked
