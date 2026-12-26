"""Synthetic accounts for Playwright browser tests. Safe to run more than once."""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from tracker.extra_models import AccountControl, Membership, Role
from tracker.models import BabyProfile, Event, Household

# The range browser test compares 24h with 7d. Every other test logs "now",
# so a fresh database has the same diaper total in both windows unless this
# row sits between them. Re-seeding moves it so it cannot age out of 7 days.
RANGE_DIAPER_ID = 'range-diaper-outside-24h'
SYNTHETIC_E2E_PASSWORD = 'synthetic-not-a-real-password'  # nosec B105

USERS = (
    ('synth_admin', 'synth_admin@example.com', Role.ADMIN),
    ('synth_parent', 'synth_parent@example.com', Role.PARENT),
    ('synth_caregiver', 'synth_caregiver@example.com', Role.CAREGIVER),
)


class Command(BaseCommand):
    help = (
        'Create the synthetic household used by Playwright browser tests (DEBUG only).'
    )

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError('seed_e2e can only run when DEBUG is enabled.')
        user_model = get_user_model()
        admin = user_model.objects.filter(username='synth_admin').first()
        if admin is None:
            admin = user_model.objects.create_user(
                username='synth_admin',
                email='synth_admin@example.com',
                password=SYNTHETIC_E2E_PASSWORD,
            )
        else:
            admin.email = 'synth_admin@example.com'
            admin.set_password(SYNTHETIC_E2E_PASSWORD)
            admin.save(update_fields=['email', 'password'])
        household = Household.objects.filter(name='Synthetic Household').first()
        if household is None:
            household = Household(name='Synthetic Household', timezone='UTC')
            household.save(actor=admin)
        elif household.timezone != 'UTC':
            household.timezone = 'UTC'
            household.save(actor=admin, expected_version=household.version)
        baby = BabyProfile.objects.filter(
            household=household,
            name='Synth Baby',
        ).first()
        if baby is None:
            baby = BabyProfile(household=household, name='Synth Baby')
            baby.save(actor=admin)
        for username, email, role in USERS:
            user = user_model.objects.filter(username=username).first()
            if user is None:
                user = user_model.objects.create_user(
                    username=username,
                    email=email,
                    password=SYNTHETIC_E2E_PASSWORD,
                )
            else:
                user.email = email
                user.set_password(SYNTHETIC_E2E_PASSWORD)
                user.save(update_fields=['email', 'password'])
            AccountControl.objects.get_or_create(user=user)
            membership = Membership.objects.filter(
                household=household,
                user=user,
            ).first()
            if membership is None:
                membership = Membership(
                    household=household,
                    user=user,
                    role=role,
                    is_active=True,
                )
                membership.save(actor=admin)
            elif membership.role != role or not membership.is_active:
                membership.role = role
                membership.is_active = True
                membership.save(actor=admin, expected_version=membership.version)
        self._place_range_diaper(baby, admin)
        self.stdout.write('seeded synthetic household')

    def _place_range_diaper(self, baby, actor):
        when = timezone.now() - timedelta(days=3)
        event = Event.objects.filter(
            household=baby.household,
            source_system='e2e',
            source_activity_id=RANGE_DIAPER_ID,
        ).first()
        if event is None:
            event = Event(
                baby=baby,
                source_system='e2e',
                source_activity_id=RANGE_DIAPER_ID,
                kind=Event.Kind.DIAPER,
                diaper_type=Event.DiaperType.WET,
                occurred_at=when,
                recorded_at=when,
            )
            event.save(actor=actor)
            return
        event.occurred_at = when
        event.recorded_at = when
        event.kind = Event.Kind.DIAPER
        event.diaper_type = Event.DiaperType.WET
        event.save(actor=actor, expected_version=event.version)
