"""Household membership, invitations, session controls, and feed segments.

These are registered by importing this module at the bottom of
`tracker.models`. Audit payloads stay in the database.
"""

from __future__ import annotations

import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.utils import timezone as dj_timezone

from tracker.models import (
    AuditableModel,
    BabyProfile,
    Event,
    Household,
    open_invite_email_conflict,
    validate_aware_datetime,
)


class Role(models.TextChoices):
    ADMIN = 'admin', 'admin'
    PARENT = 'parent', 'parent'
    CAREGIVER = 'caregiver', 'caregiver'


class Membership(AuditableModel):
    """A user's role in one household."""

    household = models.ForeignKey(
        Household,
        on_delete=models.PROTECT,
        related_name='memberships',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='memberships',
    )
    role = models.CharField(max_length=16, choices=Role.choices)
    is_active = models.BooleanField(default=True)
    # Per-user selected baby. Null means "use the household's first baby".
    # Soft-deleted babies stay referenced; readers fall back to the first live baby.
    active_baby = models.ForeignKey(
        BabyProfile,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='active_memberships',
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['household', 'user'],
                name='one_membership_per_household_user',
            ),
        ]

    def clean(self):
        super().clean()
        if not self.active_baby_id:
            return
        baby = (
            BabyProfile.all_objects.filter(pk=self.active_baby_id)
            .values('household_id')
            .first()
        )
        if baby is None:
            raise ValidationError({'active_baby': 'Baby does not exist.'})
        household_id = self.household_id
        if household_id is not None and str(baby['household_id']) != str(household_id):
            raise ValidationError(
                {'active_baby': 'Baby belongs to a different household.'}
            )

    def __str__(self):
        return f'Membership {self.pk}'


class Invitation(AuditableModel):
    """Single-use invite. The signed token is not stored on the row."""

    household = models.ForeignKey(
        Household,
        on_delete=models.PROTECT,
        related_name='invitations',
    )
    email = models.EmailField()
    role = models.CharField(max_length=16, choices=Role.choices)
    expires_at = models.DateTimeField()
    accepted_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    token_nonce = models.CharField(max_length=64, default='', blank=True)
    token_hash = models.CharField(max_length=64, default='', blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['household', 'email'], name='invite_household_email'),
        ]

    def save(self, *args, actor=None, expected_version=None, **kwargs):
        try:
            with transaction.atomic():
                super().save(
                    *args,
                    actor=actor,
                    expected_version=expected_version,
                    **kwargs,
                )
        except IntegrityError as exc:
            if open_invite_email_conflict(exc):
                raise ValidationError(
                    {'email': 'An invitation for this email is already open.'}
                ) from exc
            raise

    def __str__(self):
        return f'Invitation {self.pk}'

    @property
    def is_open(self) -> bool:
        return (
            self.accepted_at is None
            and self.revoked_at is None
            and self.expires_at > dj_timezone.now()
        )


class AccountControl(models.Model):
    """Session generation for one user. Bumping it revokes every session."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='account_control',
    )
    generation = models.PositiveIntegerField(default=1)
    disabled_by_membership = models.BooleanField(default=False)

    def __str__(self):
        return f'AccountControl {self.user_id}'


class TrackedSession(models.Model):
    """Maps a Django session key to a user so it can be deleted."""

    session_key = models.CharField(max_length=40, unique=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='tracked_sessions',
    )
    created_at = models.DateTimeField(default=dj_timezone.now)

    def __str__(self):
        return f'TrackedSession {self.pk}'


class LoginThrottle(models.Model):
    """Failed-login window. `subject_hash` is not the username."""

    subject_hash = models.CharField(max_length=64, unique=True)
    failures = models.PositiveIntegerField(default=0)
    window_started = models.DateTimeField(default=dj_timezone.now)
    locked_until = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f'LoginThrottle {self.pk}'


class FeedingSegment(models.Model):
    """One side of a timer feed. Manual and imported feeds have no segments."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(
        Event,
        on_delete=models.PROTECT,
        related_name='segments',
    )
    side = models.CharField(max_length=8, choices=Event.Side.choices)
    started_at = models.DateTimeField(validators=[validate_aware_datetime])
    ended_at = models.DateTimeField(
        null=True,
        blank=True,
        validators=[validate_aware_datetime],
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['session'],
                condition=models.Q(ended_at__isnull=True),
                name='one_open_segment_per_session',
            ),
            models.CheckConstraint(
                condition=models.Q(side__in=list(Event.Side.values)),
                name='segment_side_valid',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(ended_at__isnull=True)
                    | models.Q(ended_at__gte=models.F('started_at'))
                ),
                name='segment_end_not_before_start',
            ),
        ]

    def clean(self):
        super().clean()
        if not self.session_id:
            return
        session = (
            Event.all_objects.filter(pk=self.session_id)
            .values('kind', 'feed_source', 'deleted_at')
            .first()
        )
        if session is None:
            raise ValidationError({'session': 'Feed session does not exist.'})
        if session['deleted_at'] is not None:
            raise ValidationError({'session': 'Feed session is deleted.'})
        if session['kind'] != Event.Kind.FEED:
            raise ValidationError(
                {'session': 'Segments can only belong to feed events.'}
            )
        if session['feed_source'] != Event.FeedSource.TIMER:
            raise ValidationError(
                {'session': 'Segments can only belong to timer feeds.'}
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'FeedingSegment {self.pk}'


class ImportBatchStatus(models.TextChoices):
    STAGED = 'staged', 'staged'
    COMMITTED = 'committed', 'committed'
    ROLLED_BACK = 'rolled_back', 'rolled_back'
    ABANDONED = 'abandoned', 'abandoned'


class ImportRowClassification(models.TextChoices):
    OK = 'ok', 'ok'
    WARNING = 'warning', 'warning'
    ERROR = 'error', 'error'


class ImportLinkAction(models.TextChoices):
    CREATED = 'created', 'created'
    UPDATED = 'updated', 'updated'
    RESTORED = 'restored', 'restored'


class RequestKey(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='request_keys'
    )
    scope = models.CharField(max_length=32)
    key = models.CharField(max_length=80)
    action = models.CharField(max_length=32, blank=True, default='')
    event = models.ForeignKey(
        Event,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='request_keys',
    )
    created_at = models.DateTimeField(default=dj_timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['actor', 'scope', 'key'], name='request_key_once'
            ),
        ]


class ImportBatch(AuditableModel):
    Status = ImportBatchStatus

    # Match BabyProfile/Event: households and babies are soft-deleted, so
    # PROTECT prevents accidental ORM hard-delete while retaining history.
    household = models.ForeignKey(
        Household, on_delete=models.PROTECT, related_name='import_batches'
    )
    baby = models.ForeignKey(
        'tracker.BabyProfile', on_delete=models.PROTECT, related_name='import_batches'
    )
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.STAGED
    )
    original_name = models.CharField(max_length=255, blank=True, default='')
    stored_name = models.CharField(max_length=255, blank=True, default='')
    purge_after = models.DateTimeField(null=True, blank=True)
    purged_at = models.DateTimeField(null=True, blank=True)
    profile = models.JSONField(null=True, blank=True)
    name_map = models.JSONField(default=dict, blank=True)
    summary = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=list(ImportBatchStatus.values)),
                name='import_batch_status_valid',
            ),
        ]

    def _prepare_for_write(self):
        if not self.baby_id:
            return
        from tracker.models import BabyProfile

        baby_household_id = (
            BabyProfile.all_objects.filter(pk=self.baby_id)
            .values_list('household_id', flat=True)
            .first()
        )
        if baby_household_id is None:
            raise ValidationError({'baby': 'Baby does not exist.'})
        if self.household_id is None:
            self.household_id = baby_household_id

    def clean(self):
        super().clean()
        if not self.baby_id:
            return
        from tracker.models import BabyProfile

        baby = (
            BabyProfile.all_objects.filter(pk=self.baby_id)
            .values('household_id', 'deleted_at')
            .first()
        )
        if baby is None:
            raise ValidationError({'baby': 'Baby does not exist.'})
        if not self._state.adding:
            stored = (
                ImportBatch.all_objects.filter(pk=self.pk)
                .values('household_id', 'baby_id')
                .first()
            )
            if stored is not None:
                if self.household_id is not None and str(self.household_id) != str(
                    stored['household_id']
                ):
                    raise ValidationError(
                        {
                            'household': (
                                'Household cannot be changed after the batch '
                                'is created.'
                            )
                        }
                    )
                if str(self.baby_id) != str(stored['baby_id']):
                    raise ValidationError(
                        {'baby': 'Baby cannot be changed after the batch is created.'}
                    )
        if self.household_id is not None and str(self.household_id) != str(
            baby['household_id']
        ):
            raise ValidationError({'baby': 'Baby belongs to a different household.'})
        if self._state.adding:
            if baby['deleted_at'] is not None:
                raise ValidationError({'baby': 'Baby is deleted.'})
            if Household.all_objects.filter(
                pk=baby['household_id'], deleted_at__isnull=False
            ).exists():
                raise ValidationError({'household': 'Household is deleted.'})


class ImportFile(models.Model):
    batch = models.OneToOneField(
        ImportBatch, on_delete=models.CASCADE, related_name='upload'
    )
    content = models.BinaryField()


class ImportRow(models.Model):
    Classification = ImportRowClassification

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    batch = models.ForeignKey(
        ImportBatch, on_delete=models.CASCADE, related_name='rows'
    )
    row_number = models.PositiveIntegerField()
    record_type = models.CharField(max_length=64, blank=True, default='')
    source_activity_id = models.CharField(max_length=128, blank=True, default='')
    classification = models.CharField(max_length=16, choices=Classification.choices)
    disposition = models.CharField(max_length=32, blank=True, default='')
    decision = models.CharField(max_length=16, blank=True, default='pending')
    warnings = models.JSONField(default=list, blank=True)
    mapped = models.JSONField(default=dict, blank=True)
    raw = models.JSONField(default=dict, blank=True)
    fingerprint = models.CharField(max_length=64, blank=True, default='')
    event = models.ForeignKey(
        Event,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='import_rows',
    )

    class Meta:
        ordering = ['row_number']
        constraints = [
            models.UniqueConstraint(
                fields=['batch', 'row_number'], name='import_row_number_once'
            ),
            models.CheckConstraint(
                condition=models.Q(
                    classification__in=list(ImportRowClassification.values)
                ),
                name='import_row_classification_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(row_number__gte=1),
                name='import_row_number_gte_1',
            ),
        ]


class ImportLink(models.Model):
    Action = ImportLinkAction

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    batch = models.ForeignKey(
        ImportBatch, on_delete=models.CASCADE, related_name='links'
    )
    event = models.ForeignKey(
        Event, on_delete=models.CASCADE, related_name='import_links'
    )
    action = models.CharField(max_length=16, choices=Action.choices)
    preimage = models.JSONField(default=dict, blank=True)
    imported_version = models.PositiveIntegerField()
    rollback_choice = models.CharField(max_length=16, blank=True, default='')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['batch', 'event'], name='import_link_once'),
            models.CheckConstraint(
                condition=models.Q(action__in=list(ImportLinkAction.values)),
                name='import_link_action_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(imported_version__gte=1),
                name='import_link_version_gte_1',
            ),
        ]
