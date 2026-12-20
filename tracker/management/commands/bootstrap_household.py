"""Create the first household from environment variables.

The first run requires every value and does not invent a password.
A later run exits 0 when the household is already complete.
It does not change an existing password. A partial first run is repaired.
"""

import os

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.db import IntegrityError, connection, transaction

from tracker.days import validate_iana_timezone
from tracker.extra_models import AccountControl, Membership, Role
from tracker.models import BabyProfile, Household

# Stable key for the first-household bootstrap. Transaction-scoped.
_BOOTSTRAP_LOCK = 814_220_017

REQUIRED = (
    'BOOTSTRAP_ADMIN_USERNAME',
    'BOOTSTRAP_ADMIN_PASSWORD',
    'BOOTSTRAP_ADMIN_EMAIL',
    'BOOTSTRAP_HOUSEHOLD_NAME',
    'BOOTSTRAP_BABY_NAME',
    'BOOTSTRAP_TIMEZONE',
)


class Command(BaseCommand):
    help = 'Create the first admin, household, and baby from the environment.'

    def handle(self, *args, **options):
        with transaction.atomic():
            _lock_bootstrap()
            if _bootstrap_complete():
                self.stdout.write(
                    'Household already exists. The password was left unchanged.'
                )
                return
            missing = [name for name in REQUIRED if not os.environ.get(name)]
            if missing:
                raise CommandError('Missing ' + ', '.join(missing))
            values = {name: os.environ[name] for name in REQUIRED}
            placeholders = [
                name for name, value in values.items() if 'REPLACE_' in value
            ]
            if placeholders:
                raise CommandError(
                    'Replace placeholder bootstrap values before the first run: '
                    + ', '.join(placeholders)
                )
            try:
                validate_iana_timezone(values['BOOTSTRAP_TIMEZONE'])
            except ValidationError as exc:
                raise CommandError(' '.join(exc.messages)) from exc
            user = _admin_user(values)
            household = _household(user, values)
            _baby(user, household, values)
            _admin_membership(user, household)
            AccountControl.objects.get_or_create(user=user)
        self.stdout.write('household created')


def _bootstrap_complete() -> bool:
    household = Household.objects.order_by('created_at', 'id').first()
    if household is None:
        return False
    if not BabyProfile.objects.filter(household=household).exists():
        return False
    return Membership.objects.filter(
        household=household,
        role=Role.ADMIN,
        is_active=True,
        user__is_active=True,
    ).exists()


def _admin_user(values):
    user_model = get_user_model()
    username = (values['BOOTSTRAP_ADMIN_USERNAME'] or '').strip()
    email = (values['BOOTSTRAP_ADMIN_EMAIL'] or '').strip()
    if not username:
        raise CommandError('BOOTSTRAP_ADMIN_USERNAME is required.')
    try:
        user_model().username_validator(username)
    except ValidationError as exc:
        raise CommandError(' '.join(exc.messages)) from exc
    try:
        validate_email(email)
    except ValidationError as exc:
        raise CommandError('Enter a valid BOOTSTRAP_ADMIN_EMAIL.') from exc
    email = email.lower()
    values['BOOTSTRAP_ADMIN_USERNAME'] = username
    values['BOOTSTRAP_ADMIN_EMAIL'] = email
    existing = user_model.objects.filter(username=username).first()
    email_owners = user_model.objects.filter(
        email__iexact=values['BOOTSTRAP_ADMIN_USERNAME']
    )
    if existing is not None:
        email_owners = email_owners.exclude(pk=existing.pk)
    if email_owners.exists():
        raise CommandError('That bootstrap username matches another account email.')
    username_owners = user_model.objects.filter(
        username__iexact=values['BOOTSTRAP_ADMIN_EMAIL']
    )
    if existing is not None:
        username_owners = username_owners.exclude(pk=existing.pk)
    if username_owners.exists():
        raise CommandError('That bootstrap email matches another account username.')
    if existing is not None:
        email_matches = (
            existing.email.lower() == values['BOOTSTRAP_ADMIN_EMAIL'].lower()
        )
        password_matches = existing.check_password(values['BOOTSTRAP_ADMIN_PASSWORD'])
        if not email_matches or not password_matches:
            raise CommandError(
                'The existing bootstrap username does not match the configured '
                'email and password. The account was left unchanged.'
            )
        return existing
    pending = user_model(
        username=values['BOOTSTRAP_ADMIN_USERNAME'],
        email=values['BOOTSTRAP_ADMIN_EMAIL'],
    )
    try:
        validate_password(values['BOOTSTRAP_ADMIN_PASSWORD'], user=pending)
    except ValidationError as exc:
        raise CommandError(' '.join(exc.messages)) from exc
    try:
        return user_model.objects.create_user(
            username=values['BOOTSTRAP_ADMIN_USERNAME'],
            email=values['BOOTSTRAP_ADMIN_EMAIL'],
            password=values['BOOTSTRAP_ADMIN_PASSWORD'],
        )
    except IntegrityError as exc:
        raise CommandError(
            'That bootstrap email or username is already used by another account.'
        ) from exc


def _lock_bootstrap():
    if connection.vendor != 'postgresql':
        return
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(%s)', [_BOOTSTRAP_LOCK])


def _household(user, values):
    household = Household.objects.order_by('created_at', 'id').first()
    if household is not None:
        return household
    household = Household(
        name=values['BOOTSTRAP_HOUSEHOLD_NAME'],
        timezone=values['BOOTSTRAP_TIMEZONE'],
    )
    household.save(actor=user)
    return household


def _baby(user, household, values):
    baby = (
        BabyProfile.objects.filter(household=household).order_by('created_at').first()
    )
    if baby is not None:
        return baby
    baby = BabyProfile(
        household=household,
        name=values['BOOTSTRAP_BABY_NAME'],
    )
    baby.save(actor=user)
    return baby


def _admin_membership(user, household):
    membership = Membership.objects.filter(household=household, user=user).first()
    if membership is None:
        membership = Membership(
            household=household,
            user=user,
            role=Role.ADMIN,
            is_active=True,
        )
        membership.save(actor=user)
    elif membership.role != Role.ADMIN or not membership.is_active:
        membership.role = Role.ADMIN
        membership.is_active = True
        membership.save(actor=user, expected_version=membership.version)
    if not user.is_active:
        user.is_active = True
        user.save(update_fields=['is_active'])
    control, _created = AccountControl.objects.get_or_create(user=user)
    if control.disabled_by_membership:
        control.disabled_by_membership = False
        control.save(update_fields=['disabled_by_membership'])
    return membership
