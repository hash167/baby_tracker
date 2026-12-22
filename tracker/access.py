"""Invitations, sessions, and login throttling.

Passwords and sessions use Django's auth framework. Invite links are
`django.core.signing` tokens. The token is shown once and is not stored.
"""

from __future__ import annotations

import hashlib
import ipaddress
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.contrib.sessions.models import Session
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from tracker.extra_models import (
    AccountControl,
    Invitation,
    LoginThrottle,
    Membership,
    Role,
    TrackedSession,
)
from tracker.models import AuditEntry


def normalize_ip(value: str | None) -> str:
    """Return a canonical IP string, stripping optional ports and normalizing IPv6."""
    raw = (value or '').strip()
    if not raw:
        return ''
    candidate = raw
    if candidate.startswith('['):
        host, sep, rest = candidate[1:].partition(']')
        if sep and (not rest or (rest.startswith(':') and rest[1:].isdigit())):
            candidate = host
    elif candidate.count(':') == 1:
        host, _sep, port = candidate.partition(':')
        if port.isdigit():
            candidate = host
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return raw.lower()
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.compressed


def client_ip(request) -> str:
    remote = normalize_ip(request.META.get('REMOTE_ADDR'))
    trusted = {
        normalized
        for item in getattr(settings, 'TRUSTED_PROXY_IPS', ())
        if (normalized := normalize_ip(str(item)))
    }
    if remote not in trusted:
        return remote
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR') or ''
    hops = [
        normalized
        for part in forwarded.split(',')
        if (normalized := normalize_ip(part))
    ]
    for hop in reversed(hops):
        if hop not in trusted:
            return hop
    return remote


def subject_hash(value: str) -> str:
    return hashlib.sha256((value or '').encode()).hexdigest()


def _pair_digest(subject: str, ip: str) -> str:
    # Keep the subject case. Unresolved identifiers must not fold together,
    # and user:{pk} must not collide with an id: key.
    return subject_hash(f'{subject or ""}|ip:{normalize_ip(ip)}')


def _ip_digest(ip: str) -> str:
    return subject_hash(f'ip:{normalize_ip(ip)}')


def _locked(digest: str, *, now) -> bool:
    row = LoginThrottle.objects.filter(subject_hash=digest).first()
    if row is None or row.locked_until is None:
        return False
    return row.locked_until > now


def lockout_status(username: str, ip: str, *, now=None):
    now = now or timezone.now()
    return _locked(_pair_digest(username, ip), now=now)


def _lock_throttle_rows(digests, *, now):
    rows = {}
    for digest in sorted(digests):
        rows[digest] = _lock_throttle_row(digest, now=now)
    return rows


def lock_login_attempt(username: str, ip: str, *, now=None) -> bool:
    """Lock this username and IP, then report whether login is already blocked.

    The caller must hold the surrounding transaction until the attempt is
    recorded, so a concurrent burst cannot pass the limit before the lock
    is written. Both the account bucket and the IP bucket are locked in a
    stable key order.
    """
    now = now or timezone.now()
    prune_login_throttles(now=now)
    pair = _pair_digest(username, ip)
    ip_digest = _ip_digest(ip)
    rows = _lock_throttle_rows((pair, ip_digest), now=now)
    return any(
        row.locked_until is not None and row.locked_until > now for row in rows.values()
    )


def _lock_throttle_row(digest: str, *, now):
    """Return the locked throttle row, recreating it if a login cleared it."""
    for _attempt in range(5):
        try:
            with transaction.atomic():
                LoginThrottle.objects.create(
                    subject_hash=digest,
                    failures=0,
                    window_started=now,
                )
        except IntegrityError:
            pass
        try:
            return LoginThrottle.objects.select_for_update().get(subject_hash=digest)
        except LoginThrottle.DoesNotExist:
            continue
    raise LoginThrottle.DoesNotExist(digest)


def _bump(digest: str, *, now, limit: int) -> None:
    window = timedelta(seconds=settings.LOGIN_WINDOW_SECONDS)
    row = _lock_throttle_row(digest, now=now)
    if row.window_started < now - window:
        # Assign the reset count directly. F('failures') + 1 would increment
        # the old database value and ignore an in-memory zero.
        row.failures = 1
        row.window_started = now
        row.locked_until = None
        row.save(update_fields=['failures', 'window_started', 'locked_until'])
    else:
        row.failures = F('failures') + 1
        row.save(update_fields=['failures'])
        row.refresh_from_db()
    if row.failures >= limit:
        row.locked_until = now + timedelta(seconds=settings.LOGIN_LOCKOUT_SECONDS)
        row.save(update_fields=['locked_until'])


def prune_login_throttles(*, now=None) -> None:
    now = now or timezone.now()
    window = timedelta(seconds=settings.LOGIN_WINDOW_SECONDS)
    LoginThrottle.objects.filter(window_started__lte=now - window).filter(
        Q(locked_until__isnull=True) | Q(locked_until__lte=now)
    ).delete()


@transaction.atomic
def record_login_failure(username: str, ip: str, *, now=None) -> None:
    now = now or timezone.now()
    prune_login_throttles(now=now)
    pair = _pair_digest(username, ip)
    ip_digest = _ip_digest(ip)
    _lock_throttle_rows((pair, ip_digest), now=now)
    _bump(pair, now=now, limit=settings.LOGIN_MAX_FAILURES)
    _bump(ip_digest, now=now, limit=settings.LOGIN_MAX_IP_FAILURES)


def clear_login_failures(username: str, ip: str) -> None:
    LoginThrottle.objects.filter(subject_hash=_pair_digest(username, ip)).delete()


def login_subject(identifier: str, user=None) -> str:
    """Throttle key. One bucket per resolved account; unresolved ids keep case."""
    if user is None:
        user = user_for_login(identifier)
    if user is not None:
        return f'user:{user.pk}'
    return f'id:{(identifier or "").strip()}'


def user_for_login(identifier: str):
    identifier = (identifier or '').strip()
    if not identifier:
        return None
    user_model = get_user_model()
    by_username = user_model.objects.filter(username=identifier).first()
    matches = list(user_model.objects.filter(email__iexact=identifier)[:2])
    if len(matches) > 1:
        return None
    by_email = matches[0] if matches else None
    if (
        by_username is not None
        and by_email is not None
        and by_username.pk != by_email.pk
    ):
        return None
    user = by_username or by_email
    if user is not None and user.username == SYSTEM_USERNAME:
        return None
    return user


def active_admin_count(household) -> int:
    return Membership.objects.filter(
        household=household,
        role=Role.ADMIN,
        is_active=True,
        user__is_active=True,
    ).count()


def _would_remove_last_admin(membership, *, role, is_active) -> bool:
    if membership.role != Role.ADMIN or not membership.is_active:
        return False
    still_admin = is_active and role == Role.ADMIN
    if still_admin:
        return False
    return active_admin_count(membership.household) <= 1


@transaction.atomic
def revoke_all_sessions(user, *, actor, membership=None) -> None:
    control, _created = AccountControl.objects.select_for_update().get_or_create(
        user=user,
    )
    control.generation += 1
    control.save(update_fields=['generation'])
    keys = list(
        TrackedSession.objects.filter(user=user).values_list('session_key', flat=True)
    )
    if keys:
        Session.objects.filter(session_key__in=keys).delete()
        TrackedSession.objects.filter(user=user).delete()
    if membership is not None:
        AuditEntry.record(
            membership,
            actor=actor,
            action=AuditEntry.Action.UPDATE,
            changes={'sessions': {'before': 'active', 'after': 'revoked'}},
        )


@transaction.atomic
def revoke_other_sessions(request, user, *, actor, membership) -> int:
    control, _created = AccountControl.objects.select_for_update().get_or_create(
        user=user,
    )
    control.generation += 1
    control.save(update_fields=['generation'])
    keep_session_key = request.session.session_key
    others = (
        TrackedSession.objects.select_for_update()
        .filter(user=user)
        .exclude(
            session_key=keep_session_key,
        )
        .order_by('pk')
    )
    keys = list(others.values_list('session_key', flat=True))
    if keys:
        Session.objects.filter(session_key__in=keys).delete()
        others.delete()
    request.session.cycle_key()
    if keep_session_key:
        TrackedSession.objects.filter(session_key=keep_session_key).update(
            session_key=request.session.session_key
        )
    request.session['session_generation'] = control.generation
    request.session.save()
    AuditEntry.record(
        membership,
        actor=actor,
        action=AuditEntry.Action.UPDATE,
        changes={'other_sessions': {'before': 'active', 'after': 'revoked'}},
    )
    return len(keys)


@transaction.atomic
def bind_session(request, user, membership) -> None:
    AccountControl.objects.get_or_create(user=user)
    control = AccountControl.objects.select_for_update().get(user=user)
    request.session['session_generation'] = control.generation
    request.session['household_id'] = str(membership.household_id)
    request.session.save()
    TrackedSession.objects.update_or_create(
        session_key=request.session.session_key,
        defaults={'user': user},
    )


def drop_tracked_session(session_key: str | None) -> None:
    if session_key:
        TrackedSession.objects.filter(session_key=session_key).delete()


@transaction.atomic
def create_invitation(*, actor, household, email, role, now=None):
    if role not in Role.values:
        raise ValidationError({'role': 'Choose admin, parent, or caregiver.'})
    email = (email or '').strip().lower()
    if not email or len(email) > 254:
        raise ValidationError(
            {'email': 'Enter an email address of at most 254 characters.'}
        )
    try:
        validate_email(email)
    except ValidationError as exc:
        raise ValidationError({'email': 'Enter a valid email address.'}) from exc
    user_model = get_user_model()
    if user_model.objects.filter(
        Q(email__iexact=email) | Q(username__iexact=email)
    ).exists():
        raise ValidationError({'email': 'An account with this email already exists.'})
    now = now or timezone.now()
    close_expired_invitations(actor=actor, household=household, now=now)
    try:
        close_expired_invitations(actor=None, email=email, now=now)
    except RuntimeError as exc:
        raise ValidationError(
            {
                'email': (
                    'An expired invitation for this email could not be closed '
                    'automatically. Ask a site administrator to free the '
                    'reserved system account.'
                )
            }
        ) from exc
    if Invitation.objects.filter(
        email=email,
        accepted_at__isnull=True,
        revoked_at__isnull=True,
        expires_at__gt=now,
    ).exists():
        raise ValidationError(
            {'email': 'An invitation for this email is already open.'}
        )
    invitation = Invitation(
        household=household,
        email=email,
        role=role,
        expires_at=now + timedelta(hours=settings.INVITE_TTL_HOURS),
        token_nonce=secrets.token_urlsafe(18),
    )
    try:
        invitation.save(actor=actor)
    except IntegrityError as exc:
        raise ValidationError(
            {'email': 'An invitation for this email is already open.'}
        ) from exc
    token = invite_token(invitation)
    invitation.token_hash = token_digest(token)
    invitation.save(actor=actor, expected_version=invitation.version)
    return invitation, token


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def invite_token(invitation) -> str:
    signer = signing.Signer(salt='tracker.invitation')
    return signer.sign(f'{invitation.pk}:{invitation.token_nonce}')


def invitation_from_token(token: str):
    signer = signing.Signer(salt='tracker.invitation')
    try:
        payload = signer.unsign(token)
    except signing.BadSignature:
        return None
    invitation_id, separator, nonce = payload.partition(':')
    if not separator or not invitation_id or not nonce:
        return None
    invitation = Invitation.all_objects.filter(
        pk=invitation_id,
        deleted_at__isnull=True,
    ).first()
    if invitation is None:
        return None
    if invitation.token_nonce != nonce:
        return None
    if invitation.token_hash != token_digest(token):
        return None
    return invitation


SYSTEM_USERNAME = 'system'


def _reserved_system_actor(user) -> bool:
    return (
        not user.is_active
        and not user.is_staff
        and not user.is_superuser
        and user.email == ''
        and not user.has_usable_password()
        and not Membership.objects.filter(user=user).exists()
    )


def system_actor():
    """Return the reserved system actor, creating it only when missing."""
    user_model = get_user_model()
    existing = user_model.objects.filter(username=SYSTEM_USERNAME).first()
    if existing is None:
        user = user_model(
            username=SYSTEM_USERNAME,
            email='',
            is_active=False,
            is_staff=False,
            is_superuser=False,
        )
        user.set_unusable_password()
        try:
            with transaction.atomic():
                user.save()
            return user
        except IntegrityError:
            existing = user_model.objects.filter(username=SYSTEM_USERNAME).first()
            if existing is None:
                raise
    if not _reserved_system_actor(existing):
        raise RuntimeError('The reserved system account is not available.')
    return existing


@transaction.atomic
def close_expired_invitations(*, actor, household=None, email=None, now=None) -> int:
    """Mark expired open invites revoked.

    The open-email unique index cannot use now(), so expired rows stay in
    that index until a write path closes them. Rows are locked in primary-key
    order so concurrent writes do not deadlock or overwrite invitation state.
    """
    now = now or timezone.now()
    expired = Invitation.objects.select_for_update().filter(
        accepted_at__isnull=True,
        revoked_at__isnull=True,
        expires_at__lte=now,
    )
    if household is not None:
        expired = expired.filter(household=household)
    if email is not None:
        expired = expired.filter(email=email)
    expired_rows = list(expired.order_by('pk'))
    if not expired_rows:
        return 0
    if actor is None:
        actor = system_actor()
    for invitation in expired_rows:
        invitation.revoked_at = now
        invitation.save(
            actor=actor,
            expected_version=invitation.version,
        )
    return len(expired_rows)


def username_for_email(email: str) -> str:
    user_model = get_user_model()
    local = email.split('@', 1)[0][:140]
    base = (
        ''.join(char for char in local if char.isalnum() or char in '.@+_-') or 'member'
    )
    candidate = base
    suffix = 1
    while (
        candidate.lower() == SYSTEM_USERNAME
        or user_model.objects.filter(
            Q(username=candidate) | Q(email__iexact=candidate)
        ).exists()
    ):
        suffix += 1
        candidate = f'{base}-{suffix}'
    return candidate


@transaction.atomic
def accept_invitation(*, token, password, now=None):
    now = now or timezone.now()
    invitation = invitation_from_token(token)
    if invitation is None or invitation.deleted_at is not None:
        raise ValidationError('This invitation link is not valid.')
    locked = Invitation.all_objects.select_for_update().get(pk=invitation.pk)
    if locked.accepted_at is not None:
        raise ValidationError('This invitation was already used.')
    if locked.revoked_at is not None:
        raise ValidationError('This invitation was revoked.')
    if locked.expires_at <= now:
        raise ValidationError('This invitation has expired.')
    user_model = get_user_model()
    if user_model.objects.filter(
        Q(email__iexact=locked.email) | Q(username__iexact=locked.email)
    ).exists():
        raise ValidationError('An account with this email already exists.')
    user = None
    for _attempt in range(8):
        username = username_for_email(locked.email)
        pending = user_model(username=username, email=locked.email)
        validate_password(password, user=pending)
        try:
            with transaction.atomic():
                user = user_model.objects.create_user(
                    username=username,
                    email=locked.email,
                    password=password,
                )
            break
        except IntegrityError as exc:
            if user_model.objects.filter(email__iexact=locked.email).exists():
                raise ValidationError(
                    'An account with this email already exists.'
                ) from exc
    if user is None:
        raise ValidationError('An account with this username already exists.')
    membership = Membership(
        household=locked.household,
        user=user,
        role=locked.role,
        is_active=True,
    )
    membership.save(actor=user)
    locked.accepted_at = now
    locked.save(actor=user, expected_version=locked.version)
    AccountControl.objects.get_or_create(user=user)
    return user, membership


@transaction.atomic
def update_membership(*, actor, membership, role, is_active: bool):
    if role not in Role.values:
        raise ValidationError({'role': 'Choose admin, parent, or caregiver.'})
    household_id = (
        Membership.objects.filter(pk=membership.pk)
        .values_list('household_id', flat=True)
        .get()
    )
    list(
        Membership.objects.select_for_update()
        .filter(household_id=household_id)
        .order_by('id')
    )
    locked = Membership.objects.get(pk=membership.pk)
    if _would_remove_last_admin(locked, role=role, is_active=is_active):
        raise ValidationError('The household needs at least one active admin.')
    role_changed = locked.role != role
    active_changed = locked.is_active != is_active
    locked.role = role
    locked.is_active = is_active
    locked.save(actor=actor, expected_version=locked.version)
    if active_changed:
        _sync_user_active(locked.user)
    if role_changed or (active_changed and not is_active):
        revoke_all_sessions(locked.user, actor=actor, membership=locked)
    membership.role = locked.role
    membership.is_active = locked.is_active
    membership.version = locked.version
    return locked


def _sync_user_active(user) -> None:
    user_model = get_user_model()
    locked_user = user_model.objects.select_for_update().get(pk=user.pk)
    AccountControl.objects.get_or_create(user=locked_user)
    control = AccountControl.objects.select_for_update().get(user=locked_user)
    has_active = Membership.objects.filter(user=locked_user, is_active=True).exists()
    if not has_active:
        if locked_user.is_active:
            locked_user.is_active = False
            locked_user.save(update_fields=['is_active'])
            control.disabled_by_membership = True
            control.save(update_fields=['disabled_by_membership'])
        user.is_active = locked_user.is_active
        return
    if not locked_user.is_active and control.disabled_by_membership:
        locked_user.is_active = True
        locked_user.save(update_fields=['is_active'])
        control.disabled_by_membership = False
        control.save(update_fields=['disabled_by_membership'])
    user.is_active = locked_user.is_active


def sign_out_everywhere(*, actor, membership):
    revoke_all_sessions(membership.user, actor=actor, membership=membership)


@transaction.atomic
def reissue_invitation(*, actor, invitation, now=None):
    locked = Invitation.all_objects.select_for_update().get(pk=invitation.pk)
    if locked.accepted_at is not None:
        raise ValidationError('This invitation was already used.')
    if locked.revoked_at is not None or locked.expires_at <= (now or timezone.now()):
        raise ValidationError('This invitation is no longer open.')
    email = locked.email
    role = locked.role
    household = locked.household
    locked.revoked_at = now or timezone.now()
    locked.save(actor=actor, expected_version=locked.version)
    return create_invitation(
        actor=actor,
        household=household,
        email=email,
        role=role,
        now=now,
    )


@transaction.atomic
def revoke_invitation(*, actor, invitation):
    locked = Invitation.all_objects.select_for_update().get(pk=invitation.pk)
    if locked.accepted_at is not None:
        raise ValidationError('This invitation was already used.')
    if locked.revoked_at is not None:
        return locked
    locked.revoked_at = timezone.now()
    locked.save(actor=actor, expected_version=locked.version)
    return locked


def membership_for_login(user):
    return (
        Membership.objects.filter(user=user, is_active=True)
        .select_related('household')
        .order_by('created_at', 'id')
        .first()
    )
