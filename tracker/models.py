"""Household, baby, shared event, and audit records.

Timestamps are stored in UTC (`USE_TZ`). `Household.timezone` is an IANA
name used only to group a local calendar day. Soft-deleted rows stay in the
table and are hidden by the default manager.

Audit payloads are written to `AuditEntry` and nowhere else. Do not log
`changes`, copy them onto a span, or send them to telemetry.

`Event` is the shared timeline row (occurred/recorded instants, actor,
version, soft delete, optional import reference). Later event kinds add
columns here or subclass this single table. Models that are not timeline
events can subclass `AuditableModel` alone.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connection, models, transaction
from django.db.utils import IntegrityError
from django.utils import timezone as dj_timezone
from psycopg import sql

from tracker.audit import diff_snapshots, snapshot
from tracker.days import local_date, local_day_bounds, validate_iana_timezone
from tracker.exceptions import DeletedRecord, RecordNotDeleted, VersionConflict

# Columns a caller cannot change through save(). delete()/restore() own
# deleted_at. recorded_at is set by the server on insert and then frozen.
# BabyProfile.household and Event.household are frozen after insert.
_FROZEN_ON_UPDATE = frozenset(
    {
        'id',
        'created_at',
        'created_by',
        'recorded_at',
        'deleted_at',
        'version',
        'updated_at',
        'updated_by',
    }
)


def _require_actor(actor):
    if getattr(actor, 'pk', None) is None:
        raise TypeError('actor must be a saved user')


def set_null_actor(collector, field, sub_objs, using):
    """Clear created_by/updated_by when a user is deleted.

    Django's SET_NULL path calls queryset.update(), which auditable managers
    reject. Use the base UPDATE so account removal does not rewrite history.
    """
    if isinstance(sub_objs, models.QuerySet):
        pk_filter = {'pk__in': sub_objs.values('pk')}
    else:
        pk_filter = {'pk__in': [obj.pk for obj in sub_objs]}
    queryset = models.QuerySet(model=field.model, using=using).filter(**pk_filter)
    models.QuerySet.update(queryset, **{field.attname: None})


set_null_actor.lazy_sub_objs = True


def _unique_violation(exc: IntegrityError) -> bool:
    """True only for PostgreSQL unique_violation (SQLSTATE 23505)."""
    cause = exc.__cause__
    sqlstate = getattr(cause, 'sqlstate', None)
    if sqlstate is None:
        sqlstate = getattr(getattr(cause, 'diag', None), 'sqlstate', None)
    return sqlstate == '23505'


def _raise_integrity(exc: IntegrityError):
    if _unique_violation(exc):
        raise ValidationError(
            {'__all__': 'This record conflicts with an existing one.'}
        ) from exc
    raise


def open_invite_email_conflict(exc: IntegrityError) -> bool:
    """True when the open-invitation email unique index rejected the write."""
    cause = exc.__cause__
    name = getattr(getattr(cause, 'diag', None), 'constraint_name', '') or ''
    text = f'{name} {exc}'
    return 'invite_open_email_ci' in text or 'invite_open_email_global' in text


def validate_aware_datetime(value):
    if value is None:
        return
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValidationError(
            'Enter a timezone-aware timestamp. Instants are stored in UTC.'
        )


class AuditableQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise RuntimeError(
            'Direct update() skips the version check and audit history. '
            'Use save(actor=...), delete(actor=...), or restore(actor=...).'
        )

    def delete(self):
        raise RuntimeError(
            'Direct delete() skips audit history. Use delete(actor=...) on the record.'
        )

    def bulk_create(self, objs, **kwargs):
        raise RuntimeError(
            'bulk_create() skips audit history. Save each record with an actor.'
        )

    def bulk_update(self, objs, fields, **kwargs):
        raise RuntimeError(
            'bulk_update() skips audit history. Save each record with an actor.'
        )

    async def aupdate(self, **kwargs):
        raise RuntimeError(
            'Direct update() skips the version check and audit history. '
            'Use save(actor=...), delete(actor=...), or restore(actor=...).'
        )

    async def adelete(self):
        raise RuntimeError(
            'Direct delete() skips audit history. Use delete(actor=...) on the record.'
        )

    async def abulk_create(self, objs, **kwargs):
        raise RuntimeError(
            'bulk_create() skips audit history. Save each record with an actor.'
        )

    async def abulk_update(self, objs, fields, **kwargs):
        raise RuntimeError(
            'bulk_update() skips audit history. Save each record with an actor.'
        )


class AuditableManager(models.Manager.from_queryset(AuditableQuerySet)):
    """Every row, including soft-deleted ones."""

    use_in_migrations = True


class ActiveManager(AuditableManager):
    """Default manager: rows with `deleted_at` unset."""

    use_in_migrations = True

    def get_queryset(self):
        return super().get_queryset().filter(deleted_at__isnull=True)


def _share_lock(model, pk):
    """Take a PostgreSQL FOR SHARE lock and return deleted_at.

    FOR SHARE lets concurrent writers share the parent row and still blocks a
    concurrent soft delete, which takes FOR UPDATE / FOR NO KEY UPDATE.
    """
    query = sql.SQL('SELECT deleted_at FROM {} WHERE id = %s FOR SHARE').format(
        sql.Identifier(model._meta.db_table)
    )
    with connection.cursor() as cursor:
        cursor.execute(query, [pk])
        return cursor.fetchone()


def _normalized_id(model, field_name, value):
    """Return a foreign-key id in the field's Python type, or None."""
    if value in (None, ''):
        return None
    return model._meta.get_field(field_name).to_python(value)


def _mutable_fields(model):
    for field in model._meta.concrete_fields:
        if field.primary_key or field.name in _FROZEN_ON_UPDATE:
            continue
        yield field


def _audit_actor_id_field(*, null=False):
    """Match the user primary-key column without a foreign-key constraint."""
    internal_type = get_user_model()._meta.pk.get_internal_type()
    field_class = {
        'AutoField': models.IntegerField,
        'SmallAutoField': models.SmallIntegerField,
        'BigAutoField': models.BigIntegerField,
        'IntegerField': models.IntegerField,
        'SmallIntegerField': models.SmallIntegerField,
        'BigIntegerField': models.BigIntegerField,
        'UUIDField': models.UUIDField,
    }.get(internal_type, models.IntegerField)
    return field_class(db_index=True, null=null, blank=null)


def _version_check(name: str) -> models.CheckConstraint:
    return models.CheckConstraint(
        condition=models.Q(version__gte=1),
        name=name,
    )


class AuditableModel(models.Model):
    """Versioned, soft-deleted, audited row.

    `objects` hides soft-deleted rows. `all_objects` does not. Forward
    foreign keys use `all_objects`, so a historical event can still see a
    soft-deleted baby. Reverse relations use `objects`.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.PositiveIntegerField(default=1, editable=False)
    created_at = models.DateTimeField(default=dj_timezone.now, editable=False)
    updated_at = models.DateTimeField(default=dj_timezone.now, editable=False)
    deleted_at = models.DateTimeField(null=True, blank=True, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=set_null_actor,
        null=True,
        blank=True,
        related_name='+',
        editable=False,
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=set_null_actor,
        null=True,
        blank=True,
        related_name='+',
        editable=False,
    )

    objects = ActiveManager()
    all_objects = AuditableManager()

    class Meta:
        abstract = True
        default_manager_name = 'objects'
        base_manager_name = 'all_objects'

    def save(
        self,
        *args,
        actor=None,
        expected_version=None,
        **kwargs,
    ):
        if args or kwargs:
            raise TypeError(
                'Use save(actor=..., expected_version=...) so the version '
                'check and audit history stay in effect.'
            )
        _require_actor(actor)
        if self._state.adding:
            if expected_version not in (None, 1):
                raise ValueError('expected_version applies to updates')
            self._insert(actor)
            return
        self._update(actor, expected_version)

    def delete(self, *args, actor=None, expected_version=None, **kwargs):
        if args or kwargs:
            raise TypeError('Use delete(actor=..., expected_version=...).')
        _require_actor(actor)
        model_label = type(self)._meta.label

        def build(current, expected, actor_):
            if current.deleted_at is not None:
                raise DeletedRecord(model_label=model_label, pk=self.pk)
            now = dj_timezone.now()
            return {
                'deleted_at': now,
                'version': expected + 1,
                'updated_by_id': actor_.pk,
                'updated_at': now,
            }

        self._cas_write(
            actor=actor,
            expected_version=expected_version,
            action=AuditEntry.Action.DELETE,
            build_assignments=build,
            active_only=True,
        )
        return (1, {model_label: 1})

    def restore(self, *, actor, expected_version=None):
        _require_actor(actor)
        model_label = type(self)._meta.label

        def build(current, expected, actor_):
            if current.deleted_at is None:
                raise RecordNotDeleted(model_label=model_label, pk=self.pk)
            now = dj_timezone.now()
            return {
                'deleted_at': None,
                'version': expected + 1,
                'updated_by_id': actor_.pk,
                'updated_at': now,
            }

        self._cas_write(
            actor=actor,
            expected_version=expected_version,
            action=AuditEntry.Action.RESTORE,
            build_assignments=build,
            active_only=False,
        )

    def history(self):
        return AuditEntry.objects.for_record(self)

    def _prepare_for_write(self):
        return None

    def _lock_parents_for_write(self, persisted_baby_id=None):
        return None

    def _insert(self, actor):
        now = dj_timezone.now()
        self.created_by = actor
        self.updated_by = actor
        self.version = 1
        self.deleted_at = None
        self.created_at = now
        self.updated_at = now
        self._prepare_for_write()
        self.full_clean()
        inserted = False
        try:
            with transaction.atomic():
                self._lock_parents_for_write()
                super().save(force_insert=True)
                inserted = True
                AuditEntry.record(
                    self,
                    actor=actor,
                    action=AuditEntry.Action.CREATE,
                    changes=diff_snapshots({}, snapshot(self)),
                )
                self.refresh_from_db()
        except IntegrityError as exc:
            if inserted:
                self._mark_unsaved()
            if open_invite_email_conflict(exc):
                raise
            _raise_integrity(exc)
        except Exception:
            if inserted:
                self._mark_unsaved()
            raise

    def _mark_unsaved(self):
        # The INSERT rolled back, so a retry must take the insert path again.
        self._state.adding = True
        self._state.db = None

    def _update(self, actor, expected_version):
        model_label = type(self)._meta.label

        def build(current, expected, actor_):
            if current.deleted_at is not None:
                raise DeletedRecord(model_label=model_label, pk=self.pk)
            self._prepare_for_write()
            # Normalize before diffing so a UUID passed as a string is not a change.
            self.full_clean()
            assignments = {}
            for field in _mutable_fields(type(self)):
                new_value = field.to_python(getattr(self, field.attname))
                setattr(self, field.attname, new_value)
                if getattr(current, field.attname) != new_value:
                    assignments[field.attname] = new_value
            if not assignments:
                return None
            now = dj_timezone.now()
            assignments['version'] = expected + 1
            assignments['updated_by_id'] = None if actor_ is None else actor_.pk
            assignments['updated_at'] = now
            return assignments

        self._cas_write(
            actor=actor,
            expected_version=expected_version,
            action=AuditEntry.Action.UPDATE,
            build_assignments=build,
            active_only=True,
        )

    def _cas_write(
        self,
        *,
        actor,
        expected_version,
        action,
        build_assignments,
        active_only,
    ):
        model = type(self)
        if expected_version is None:
            expected_version = self.version
        try:
            with transaction.atomic():
                current = self._lock_current(expected_version)
                assignments = build_assignments(current, expected_version, actor)
                if assignments is None:
                    return
                if action == AuditEntry.Action.UPDATE:
                    self._lock_parents_for_write(
                        persisted_baby_id=getattr(current, 'baby_id', None)
                    )
                before = snapshot(current)
                for attname, value in assignments.items():
                    setattr(current, attname, value)
                changes = diff_snapshots(before, snapshot(current))
                queryset = model.all_objects.filter(
                    pk=self.pk,
                    version=expected_version,
                )
                if active_only:
                    queryset = queryset.filter(deleted_at__isnull=True)
                else:
                    queryset = queryset.filter(deleted_at__isnull=False)
                # Base QuerySet.update, not AuditableQuerySet.update: the
                # public helper is blocked so writers go through this method.
                rows = models.QuerySet.update(queryset, **assignments)
                if rows != 1:
                    fresh = (
                        model.all_objects.filter(pk=self.pk)
                        .values_list('version', flat=True)
                        .first()
                    )
                    raise VersionConflict(
                        model_label=model._meta.label,
                        pk=self.pk,
                        expected_version=expected_version,
                        current_version=fresh,
                    )
                AuditEntry.record(
                    self,
                    actor=actor,
                    action=action,
                    changes=changes,
                )
                self.refresh_from_db()
        except IntegrityError as exc:
            if open_invite_email_conflict(exc):
                raise
            _raise_integrity(exc)

    def _lock_current(self, expected_version):
        model = type(self)
        try:
            current = model.all_objects.select_for_update().get(pk=self.pk)
        except model.DoesNotExist as exc:
            raise VersionConflict(
                model_label=model._meta.label,
                pk=self.pk,
                expected_version=expected_version,
                current_version=None,
            ) from exc
        if current.version != expected_version:
            raise VersionConflict(
                model_label=model._meta.label,
                pk=self.pk,
                expected_version=expected_version,
                current_version=current.version,
            )
        return current


class Household(AuditableModel):
    """A family that shares one timeline. `timezone` is the display zone."""

    name = models.CharField(max_length=200)
    timezone = models.CharField(
        max_length=64,
        validators=[validate_iana_timezone],
        help_text=(
            'IANA time zone name used to group events into local days. '
            'Instants are stored in UTC.'
        ),
    )

    class Meta:
        default_manager_name = 'objects'
        base_manager_name = 'all_objects'
        constraints = [_version_check('household_version_gte_1')]

    def __str__(self):
        return self.name

    def local_day_bounds(self, day):
        return local_day_bounds(day, self.timezone)

    def local_date(self, instant):
        return local_date(instant, self.timezone)

    def events_on(self, day):
        """Active events whose instant falls on `day` in this household's zone."""
        start, end = self.local_day_bounds(day)
        return self.events.filter(
            deleted_at__isnull=True,
            occurred_at__gte=start,
            occurred_at__lt=end,
        )


class BabyProfile(AuditableModel):
    """A baby in a household. A household can have more than one."""

    # Frozen after insert. ForeignKey.validate uses _base_manager (all_objects),
    # so a soft-deleted household still resolves and the baby stays editable.
    household = models.ForeignKey(
        Household,
        on_delete=models.PROTECT,
        related_name='babies',
    )
    name = models.CharField(max_length=200)

    class Meta:
        default_manager_name = 'objects'
        base_manager_name = 'all_objects'
        constraints = [_version_check('baby_version_gte_1')]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        name = (self.name or '').strip()
        if not name:
            raise ValidationError({'name': 'Enter a baby name.'})
        if len(name) > 200:
            raise ValidationError({'name': 'Use at most 200 characters.'})
        self.name = name
        if self.household_id is None:
            return
        if self._state.adding:
            household = (
                Household.all_objects.filter(pk=self.household_id)
                .only('deleted_at')
                .first()
            )
            if household is not None and household.deleted_at is not None:
                raise ValidationError({'household': 'Household is deleted.'})
            return
        stored_household_id = (
            BabyProfile.all_objects.filter(pk=self.pk)
            .values_list('household_id', flat=True)
            .first()
        )
        household_id = _normalized_id(BabyProfile, 'household', self.household_id)
        stored_household_id = _normalized_id(
            BabyProfile, 'household', stored_household_id
        )
        if stored_household_id is not None and household_id != stored_household_id:
            raise ValidationError(
                {
                    'household': (
                        'Household cannot be changed after the baby is created.'
                    )
                }
            )

    def _lock_parents_for_write(self, persisted_baby_id=None):
        if not self._state.adding or not self.household_id:
            return
        locked = _share_lock(Household, self.household_id)
        if locked is None:
            raise ValidationError({'household': 'Household does not exist.'})
        if locked[0] is not None:
            raise ValidationError({'household': 'Household is deleted.'})


class EventKind(models.TextChoices):
    EVENT = 'event', 'event'
    DIAPER = 'diaper', 'diaper'
    FEED = 'feed', 'feed'
    BOTTLE = 'bottle', 'bottle'
    PUMP = 'pump', 'pump'
    SLEEP = 'sleep', 'sleep'
    SOLIDS = 'solids', 'Solids'
    BABY_FIRST = 'baby_first', 'Baby First'
    GROWTH = 'growth', 'growth'
    MEDICAL = 'medical', 'medical'
    UNKNOWN = 'unknown', 'unknown'


class EventDiaperType(models.TextChoices):
    WET = 'wet', 'wet'
    DIRTY = 'dirty', 'dirty'
    BOTH = 'both', 'both'
    DRY = 'dry', 'dry'


class EventFeedState(models.TextChoices):
    ACTIVE = 'active', 'active'
    PAUSED = 'paused', 'paused'
    FINISHED = 'finished', 'finished'


class EventFeedSource(models.TextChoices):
    TIMER = 'timer', 'timer'
    MANUAL = 'manual', 'manual'
    IMPORT = 'import', 'import'


class EventSide(models.TextChoices):
    LEFT = 'left', 'left'
    RIGHT = 'right', 'right'


class Event(AuditableModel):
    """Shared timeline event. Instants are UTC. `recorded_at` is server-set."""

    # ForeignKey.validate uses _base_manager (all_objects), so a soft-deleted
    # parent still resolves and an existing row stays editable.
    household = models.ForeignKey(
        Household,
        on_delete=models.PROTECT,
        related_name='events',
    )
    baby = models.ForeignKey(
        BabyProfile,
        on_delete=models.PROTECT,
        related_name='events',
    )

    Kind = EventKind
    DiaperType = EventDiaperType
    FeedState = EventFeedState
    FeedSource = EventFeedSource
    Side = EventSide

    occurred_at = models.DateTimeField(validators=[validate_aware_datetime])
    recorded_at = models.DateTimeField(validators=[validate_aware_datetime])
    source_system = models.CharField(max_length=64, blank=True, default='')
    source_activity_id = models.CharField(max_length=128, blank=True, default='')
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.EVENT)
    diaper_type = models.CharField(
        max_length=16,
        choices=DiaperType.choices,
        blank=True,
        default='',
    )
    notes = models.CharField(max_length=2000, blank=True, default='')
    feed_state = models.CharField(
        max_length=16,
        choices=FeedState.choices,
        blank=True,
        default='',
    )
    feed_source = models.CharField(
        max_length=16,
        choices=FeedSource.choices,
        blank=True,
        default='',
    )
    feed_ended_at = models.DateTimeField(
        null=True,
        blank=True,
        validators=[validate_aware_datetime],
    )
    left_seconds = models.IntegerField(null=True, blank=True)
    right_seconds = models.IntegerField(null=True, blank=True)
    start_side = models.CharField(
        max_length=8,
        choices=Side.choices,
        blank=True,
        default='',
    )
    end_side = models.CharField(
        max_length=8,
        choices=Side.choices,
        blank=True,
        default='',
    )
    totals_overridden = models.BooleanField(default=False)
    attributed_name = models.CharField(max_length=200, blank=True, default='')
    attributed_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=set_null_actor,
        related_name='+',
    )
    import_batch = models.ForeignKey(
        'tracker.ImportBatch',
        null=True,
        blank=True,
        on_delete=set_null_actor,
        related_name='events',
    )
    import_fingerprint = models.CharField(max_length=64, blank=True, default='')
    photo_names = models.JSONField(default=list, blank=True)
    archive = models.JSONField(null=True, blank=True)
    sleep_active = models.BooleanField(default=False)

    class Meta:
        default_manager_name = 'objects'
        base_manager_name = 'all_objects'
        constraints = [
            _version_check('event_version_gte_1'),
            models.UniqueConstraint(
                fields=['household', 'source_system', 'source_activity_id'],
                condition=~models.Q(source_activity_id=''),
                name='event_source_activity_uq',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(source_activity_id='') | ~models.Q(source_system='')
                ),
                name='event_source_system_set',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(diaper_type='')
                    | models.Q(diaper_type__in=list(EventDiaperType.values))
                ),
                name='event_diaper_type_valid',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(feed_state='')
                    | models.Q(feed_state__in=list(EventFeedState.values))
                ),
                name='event_feed_state_valid',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(feed_source='')
                    | models.Q(feed_source__in=list(EventFeedSource.values))
                ),
                name='event_feed_source_valid',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(start_side='')
                    | models.Q(start_side__in=list(EventSide.values))
                ),
                name='event_start_side_valid',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(end_side='')
                    | models.Q(end_side__in=list(EventSide.values))
                ),
                name='event_end_side_valid',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(left_seconds__isnull=True) | models.Q(left_seconds__gte=0)
                ),
                name='event_left_seconds_nonneg',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(right_seconds__isnull=True)
                    | models.Q(right_seconds__gte=0)
                ),
                name='event_right_seconds_nonneg',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(feed_ended_at__isnull=True)
                    | models.Q(feed_ended_at__gte=models.F('occurred_at'))
                ),
                name='event_feed_end_not_before_start',
            ),
            models.UniqueConstraint(
                fields=['baby'],
                condition=models.Q(
                    kind=EventKind.FEED,
                    deleted_at__isnull=True,
                    feed_state__in=[EventFeedState.ACTIVE, EventFeedState.PAUSED],
                ),
                name='one_open_feed_per_baby',
            ),
            models.UniqueConstraint(
                fields=['baby'],
                condition=models.Q(
                    kind=EventKind.SLEEP,
                    deleted_at__isnull=True,
                    sleep_active=True,
                ),
                name='one_open_sleep_per_baby',
            ),
        ]
        indexes = [
            models.Index(
                fields=['household', 'occurred_at'],
                name='event_active_hh_time',
                condition=models.Q(deleted_at__isnull=True),
            ),
        ]

    def __str__(self):
        return f'Event {self.pk}'

    def _prepare_for_write(self):
        if self._state.adding:
            # Caller-supplied values are ignored. Imports that need their own
            # clock should store it separately from this audit timestamp.
            self.recorded_at = dj_timezone.now()
        if not self.baby_id:
            return
        baby_household_id = (
            BabyProfile.all_objects.filter(pk=self.baby_id)
            .values_list('household_id', flat=True)
            .first()
        )
        if baby_household_id is None:
            raise ValidationError({'baby': 'Baby does not exist.'})
        household_id = _normalized_id(Event, 'household', self.household_id)
        baby_household_id = _normalized_id(Event, 'household', baby_household_id)
        if not self._state.adding:
            stored_household_id = (
                Event.all_objects.filter(pk=self.pk)
                .values_list('household_id', flat=True)
                .first()
            )
            if stored_household_id is not None:
                stored_household_id = _normalized_id(
                    Event, 'household', stored_household_id
                )
                if household_id and household_id != stored_household_id:
                    raise ValidationError(
                        {
                            'household': (
                                'Household cannot be changed after the event '
                                'is created.'
                            )
                        }
                    )
                if baby_household_id != stored_household_id:
                    raise ValidationError(
                        {'baby': 'Baby belongs to a different household.'}
                    )
                self.household_id = stored_household_id
                return
        if household_id and household_id != baby_household_id:
            raise ValidationError(
                {'household': 'Baby belongs to a different household.'}
            )
        self.household_id = baby_household_id

    def validate_constraints(self, exclude=None):
        super().validate_constraints(exclude=exclude)
        if not self.source_activity_id or not self.household_id:
            return
        reserved = Event.all_objects.filter(
            household_id=self.household_id,
            source_system=self.source_system,
            source_activity_id=self.source_activity_id,
        )
        if self.pk:
            reserved = reserved.exclude(pk=self.pk)
        if reserved.exists():
            raise ValidationError(
                {
                    'source_activity_id': (
                        'This import reference is already used in the household.'
                    )
                }
            )

    def clean(self):
        super().clean()
        for field_name in ('left_seconds', 'right_seconds'):
            value = getattr(self, field_name)
            if value is not None and value < 0:
                raise ValidationError({field_name: 'Duration cannot be negative.'})
        if (
            self.feed_ended_at is not None
            and self.occurred_at is not None
            and self.feed_ended_at.tzinfo is not None
            and self.feed_ended_at.utcoffset() is not None
            and self.occurred_at.tzinfo is not None
            and self.occurred_at.utcoffset() is not None
            and self.feed_ended_at < self.occurred_at
        ):
            raise ValidationError({'feed_ended_at': 'Feed end cannot be before start.'})
        if not self.baby_id:
            return
        baby = (
            BabyProfile.all_objects.filter(pk=self.baby_id)
            .values('household_id', 'deleted_at')
            .first()
        )
        if baby is None:
            return
        if self._state.adding:
            baby_changed = True
            stored = None
        else:
            stored = (
                Event.all_objects.filter(pk=self.pk)
                .values('baby_id', 'household_id', 'import_batch_id')
                .first()
            )
            stored_household_id = (
                None
                if stored is None
                else _normalized_id(Event, 'household', stored['household_id'])
            )
            household_id = _normalized_id(Event, 'household', self.household_id)
            if (
                stored_household_id is not None
                and household_id is not None
                and household_id != stored_household_id
            ):
                raise ValidationError(
                    {
                        'household': (
                            'Household cannot be changed after the event is created.'
                        )
                    }
                )
            current_baby_id = (
                None
                if stored is None
                else _normalized_id(Event, 'baby', stored['baby_id'])
            )
            baby_id = _normalized_id(Event, 'baby', self.baby_id)
            baby_changed = current_baby_id != baby_id
            if (
                baby_changed
                and stored_household_id is not None
                and _normalized_id(Event, 'household', baby['household_id'])
                != stored_household_id
            ):
                raise ValidationError(
                    {'baby': 'Baby belongs to a different household.'}
                )
        self._clean_import_batch(baby['household_id'], stored=stored)
        if not baby_changed:
            return
        if baby['deleted_at'] is not None:
            raise ValidationError({'baby': 'Baby is deleted.'})
        household_deleted = Household.all_objects.filter(
            pk=baby['household_id'],
            deleted_at__isnull=False,
        ).exists()
        if household_deleted:
            raise ValidationError({'household': 'Household is deleted.'})

    def _clean_import_batch(self, baby_household_id, *, stored=None):
        if not self.import_batch_id:
            return
        from tracker.extra_models import ImportBatch

        batch_id = _normalized_id(Event, 'import_batch', self.import_batch_id)
        batch = (
            ImportBatch.all_objects.filter(pk=batch_id)
            .values('household_id', 'baby_id', 'deleted_at')
            .first()
        )
        if batch is None:
            raise ValidationError({'import_batch': 'Import batch does not exist.'})
        if _normalized_id(Event, 'household', batch['household_id']) != _normalized_id(
            Event, 'household', baby_household_id
        ):
            raise ValidationError(
                {'import_batch': 'Import batch belongs to a different household.'}
            )
        if _normalized_id(Event, 'baby', batch['baby_id']) != _normalized_id(
            Event, 'baby', self.baby_id
        ):
            raise ValidationError(
                {'import_batch': 'Import batch belongs to a different baby.'}
            )
        if stored is None:
            batch_changed = True
        else:
            stored_batch_id = _normalized_id(
                Event, 'import_batch', stored['import_batch_id']
            )
            batch_changed = batch_id != stored_batch_id
        if batch_changed and batch['deleted_at'] is not None:
            raise ValidationError({'import_batch': 'Import batch is deleted.'})

    def _lock_parents_for_write(self, persisted_baby_id=None):
        baby_id = _normalized_id(Event, 'baby', self.baby_id)
        if not baby_id:
            return
        persisted_baby_id = _normalized_id(Event, 'baby', persisted_baby_id)
        if not self._state.adding and baby_id == persisted_baby_id:
            return
        baby_household_id = (
            BabyProfile.all_objects.filter(pk=baby_id)
            .values_list('household_id', flat=True)
            .first()
        )
        if baby_household_id is None:
            raise ValidationError({'baby': 'Baby does not exist.'})
        baby_household_id = _normalized_id(Event, 'household', baby_household_id)
        # Shared locks let concurrent event writes proceed together and still
        # block a parent soft delete. Lock the household before the baby.
        household = _share_lock(Household, baby_household_id)
        baby = _share_lock(BabyProfile, baby_id)
        if baby is None:
            raise ValidationError({'baby': 'Baby does not exist.'})
        locked_household_id = (
            BabyProfile.all_objects.filter(pk=baby_id)
            .values_list('household_id', flat=True)
            .first()
        )
        locked_household_id = _normalized_id(Event, 'household', locked_household_id)
        if locked_household_id != baby_household_id:
            raise ValidationError({'baby': 'Baby does not exist.'})
        if baby[0] is not None:
            raise ValidationError({'baby': 'Baby is deleted.'})
        if household is None or household[0] is not None:
            raise ValidationError({'household': 'Household is deleted.'})


class AuditEntryQuerySet(models.QuerySet):
    def for_record(self, record):
        return self.filter(
            content_type=ContentType.objects.get_for_model(type(record)),
            object_id=str(record.pk),
        ).order_by('seq')

    def update(self, **kwargs):
        raise RuntimeError('Audit entries are append-only.')

    def delete(self):
        raise RuntimeError('Audit entries are append-only.')

    def bulk_update(self, objs, fields, **kwargs):
        raise RuntimeError('Audit entries are append-only.')

    def bulk_create(self, objs, **kwargs):
        raise RuntimeError('Audit entries are append-only.')

    def create(self, **kwargs):
        raise RuntimeError('Audit entries are append-only.')

    async def aupdate(self, **kwargs):
        raise RuntimeError('Audit entries are append-only.')

    async def adelete(self):
        raise RuntimeError('Audit entries are append-only.')

    async def abulk_update(self, objs, fields, **kwargs):
        raise RuntimeError('Audit entries are append-only.')

    async def abulk_create(self, objs, **kwargs):
        raise RuntimeError('Audit entries are append-only.')

    async def acreate(self, **kwargs):
        raise RuntimeError('Audit entries are append-only.')


class AuditEntryManager(models.Manager.from_queryset(AuditEntryQuerySet)):
    use_in_migrations = True


class AuditEntry(models.Model):
    """Who changed a record, when, and which fields moved.

    `changes` is a JSON object of `{field: {before, after}}` stored in the
    database. It is not written to logs or telemetry.
    """

    class Action(models.TextChoices):
        CREATE = 'create', 'create'
        UPDATE = 'update', 'update'
        DELETE = 'delete', 'delete'
        RESTORE = 'restore', 'restore'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    content_type = models.ForeignKey(ContentType, on_delete=models.PROTECT)
    object_id = models.CharField(max_length=36)
    content_object = GenericForeignKey('content_type', 'object_id')
    # Plain id, not a foreign key: deleting a user must not UPDATE this
    # append-only table, and the original actor id stays on the row.
    actor_id = _audit_actor_id_field()
    action = models.CharField(max_length=16, choices=Action.choices)
    at = models.DateTimeField(default=dj_timezone.now)
    changes = models.JSONField()
    seq = models.BigIntegerField(unique=True, editable=False)

    objects = AuditEntryManager()

    def __init__(self, *args, actor=None, **kwargs):
        if actor is not None:
            kwargs['actor_id'] = getattr(actor, 'pk', actor)
        super().__init__(*args, **kwargs)

    @property
    def actor(self):
        if self.actor_id is None:
            return None
        return get_user_model().objects.filter(pk=self.actor_id).first()

    @actor.setter
    def actor(self, value):
        self.actor_id = None if value is None else getattr(value, 'pk', value)

    def clean(self):
        super().clean()
        if self._state.adding and self.actor_id is None:
            raise ValidationError({'actor_id': 'Actor is required.'})

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise RuntimeError('Audit entries are append-only.')
        if self.actor_id is None:
            raise ValidationError({'actor_id': 'Actor is required.'})
        if self.seq is None:
            with connection.cursor() as cursor:
                cursor.execute("SELECT nextval('tracker_auditentry_seq')")
                self.seq = cursor.fetchone()[0]
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise RuntimeError('Audit entries are append-only.')

    class Meta:
        default_manager_name = 'objects'
        base_manager_name = 'objects'
        indexes = [
            models.Index(
                fields=['content_type', 'object_id', 'seq'],
                name='audit_record_seq_idx',
            ),
        ]

    def __str__(self):
        return f'Audit {self.action} {self.content_type_id} {self.object_id}'

    def __repr__(self):
        return (
            f'<AuditEntry {self.action} content_type={self.content_type_id} '
            f'object_id={self.object_id} actor={self.actor_id}>'
        )

    @classmethod
    def record(cls, record, *, actor, action, changes):
        # Insert the payload. Do not log `changes`.
        _require_actor(actor)
        entry = cls(
            content_type=ContentType.objects.get_for_model(type(record)),
            object_id=str(record.pk),
            actor=actor,
            action=action,
            at=dj_timezone.now(),
            changes=changes,
        )
        entry.save()
        return entry


# Imported for Django model discovery. Lives at the bottom so Household and
# AuditEntry exist before the membership tables are defined.
from tracker import extra_models as _extra_models  # noqa: E402, F401
