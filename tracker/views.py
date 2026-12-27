"""Server-rendered pages. Authorization is checked again in each view."""

from __future__ import annotations

import json
import math
import uuid
from datetime import date, datetime, timedelta
from urllib.parse import quote, unquote, urlencode

from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth import (
    authenticate,
    get_user_model,
    login,
    logout,
    update_session_auth_hash,
)
from django.contrib.auth.forms import PasswordChangeForm
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.forms.utils import ErrorDict
from django.http import Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import (
    content_disposition_header,
    url_has_allowed_host_and_scheme,
)
from django.views.decorators.http import (
    require_GET,
    require_http_methods,
    require_POST,
    require_safe,
)

from config.telemetry import record_functional_attributes
from tracker.access import (
    accept_invitation,
    bind_session,
    clear_login_failures,
    client_ip,
    create_invitation,
    drop_tracked_session,
    invitation_from_token,
    invite_token,
    lock_login_attempt,
    login_subject,
    membership_for_login,
    record_login_failure,
    reissue_invitation,
    revoke_invitation,
    revoke_other_sessions,
    sign_out_everywhere,
    update_membership,
    user_for_login,
)
from tracker.activity import SUMMARY_LABELS, activity_board, sheet, summary_range
from tracker.bottles import last_bottle_ml
from tracker.clock import ensure_aware, reject_if_too_far_future
from tracker.days import validate_iana_timezone, zone_or_utc
from tracker.diapers import (
    COLORS,
    DIAPER_LABELS,
    TEXTURES,
    create_diaper,
    flags_for,
    log_save_failure,
    normalize_color,
    normalize_texture,
    type_from_flags,
    update_diaper,
)
from tracker.exceptions import DeletedRecord, RecordNotDeleted, VersionConflict
from tracker.exporting import csv_for_household, export_filename, json_for_household
from tracker.extra_models import (
    ImportBatch,
    ImportRow,
    Invitation,
    Membership,
    Role,
    TrackedSession,
)
from tracker.feed_sheets import (
    press_side,
    save_bottle_sheet,
    save_breast,
    save_combo,
    save_solids,
)
from tracker.feeds import (
    MAX_SIDE_SECONDS,
    apply_timer,
    current_side,
    display_totals,
    last_side_used,
    log_timer_failure,
    open_feed,
)
from tracker.history_view import (
    FILTER_CATEGORIES,
    anchor_week_end,
    build_day_detail,
    build_week_grid,
    build_week_strip,
    filter_count,
    filter_query_params,
    parse_date_param,
    parse_history_filters,
    selected_event_kinds,
)
from tracker.models import Event
from tracker.nara import (
    RollbackNeedsDecision,
    abandon,
    commit_batch,
    rollback_batch,
    rollback_preview,
    set_decisions,
    set_name_map,
    stage_upload,
    stored_bytes,
)
from tracker.open_timers import clear_open_timer
from tracker.policy import (
    can_admin,
    can_create,
    can_delete_event,
    can_edit_event,
    can_export,
    can_import,
    can_restore_event,
    can_view,
)
from tracker.pumps import (
    log_pump_failure,
    open_pump,
    press_pump,
    pump_elapsed,
    save_pump,
    set_pump_mode,
    shown_duration,
)
from tracker.pwa import manifest_payload, service_worker_script
from tracker.sleeps import (
    log_sleep_failure,
    open_sleep,
    save_sleep,
    sleep_end,
    start_sleep,
    stop_sleep,
)
from tracker.summary import (
    HISTORY_PAGE_SIZE,
    KIND_CHOICES,
    PAGED_RANGES,
    RANGE_LABELS,
    RANGE_LINKS,
    change_marker,
    diaper_counts,
    empty_history_summary,
    events_in_range,
    events_on_day,
    history_kinds,
    latest_diaper,
    slice_history,
    summarize_history,
    time_since,
)
from tracker.templatetags.care import when_label
from tracker.trends import TREND_LENGTHS, build_trends, empty_trends, trend_length


def _login_url(request, *, next_url: str | None = None) -> str:
    login_url = reverse('login')
    target = request.get_full_path() if next_url is None else next_url
    if target:
        query = urlencode({'next': target})
        return f'{login_url}?{query}'
    return login_url


def _require(request, *, next_url: str | None = None):
    if not request.user.is_authenticated:
        target = _login_url(request, next_url=next_url)
        if request.headers.get('HX-Request'):
            response = HttpResponse(status=401)
            response['HX-Redirect'] = target
            return response
        return redirect(target)
    if request.membership is None:
        return HttpResponseForbidden('You cannot do that.')
    return None


def _safe_next(request, value: str | None) -> str:
    if value and url_has_allowed_host_and_scheme(
        value,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return value
    return reverse('home')


@require_safe
def home(request):
    # The site root stays a 200 for anonymous requests and opens Activity.
    return activity(request)


def _activity_context(request):
    baby = (
        _baby(request)
        if request.membership is not None and can_view(request.membership)
        else None
    )
    board = activity_board(baby) if baby is not None else None
    context = {
        'active_tab': 'activity',
        'baby': baby,
        'marker': change_marker(baby) if baby else '0',
        'feed': None,
    }
    if board is not None:
        context.update(board)
    return context


@require_safe
def activity(request):
    # The site root stays a 200 for anonymous requests and opens Activity.
    if request.membership is not None and not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    return render(request, 'tracker/activity.html', _activity_context(request))


@require_safe
def activity_partial(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    context = _activity_context(request)
    if context['baby'] is None:
        return HttpResponse('<p>No baby in this household yet.</p>')
    return render(request, 'tracker/activity_cards.html', context)


@require_safe
def activity_summary(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    baby = _baby(request)
    key = summary_range(request.GET.get('range'))
    summary = sheet(baby, key) if baby is not None else None
    return render(
        request,
        'tracker/summary_sheet.html',
        {
            'summary': summary,
            'summary_choices': tuple(SUMMARY_LABELS.items()),
        },
    )


@require_safe
def history(request, day=None):
    # The tab shell stays public, matching Activity. Household rows need a login.
    if request.membership is None:
        today = timezone.localdate()
        context = _empty_range_context()
        context.update(
            {
                'active_tab': 'history',
                'history_mode': 'range',
                'baby': None,
                'day': today,
                'previous_day': today - timedelta(days=1),
                'next_day': today + timedelta(days=1),
                'diaper_counts': {
                    choice: 0 for choice, _label in Event.DiaperType.choices
                },
                'since_diaper': None,
                'marker': '0',
                'idempotency_key': '',
            }
        )
        return render(request, 'tracker/history.html', context)
    if day is not None:
        return timeline(request, day=day)
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    day_param = (request.GET.get('day') or '').strip()
    if day_param:
        parsed_day = parse_date_param(day_param)
        if parsed_day is None:
            raise Http404()
        return render(
            request,
            'tracker/history.html',
            _day_history_context(request, parsed_day),
        )
    if (request.GET.get('view') or '').strip().lower() == 'week':
        return render(
            request,
            'tracker/history.html',
            _week_history_context(request),
        )
    return render(
        request,
        'tracker/history.html',
        _range_context(request, _range_key(request)),
    )


def healthz(request):
    from tracker.health import healthz as healthz_view

    return healthz_view(request)


def readyz(request):
    from tracker.health import readyz as readyz_view

    return readyz_view(request)


@require_http_methods(['GET', 'POST'])
def login_view(request):
    if request.user.is_authenticated and request.membership is not None:
        return redirect('home')
    error = ''
    status = 200
    if request.method == 'POST':
        identifier = (request.POST.get('username') or '').strip()
        password = request.POST.get('password') or ''
        ip = client_ip(request)
        account = user_for_login(identifier)
        subject = login_subject(identifier, account)
        with transaction.atomic():
            blocked = lock_login_attempt(subject, ip)
            if blocked:
                error = 'Too many attempts. Try again later.'
                status = 429
            else:
                account = user_for_login(identifier)
                user = None
                if account is not None:
                    user = authenticate(
                        request,
                        username=account.username,
                        password=password,
                    )
                else:
                    # Hash even when the account is missing so the failure
                    # does not return faster than a wrong password.
                    get_user_model()().set_password(password)
                if user is None:
                    record_login_failure(subject, ip)
                    error = 'Those credentials were not accepted.'
                    status = 400
                else:
                    membership = membership_for_login(user)
                    if membership is None:
                        # Same response as a bad password, so a correct password
                        # does not reveal that the account is deactivated.
                        record_login_failure(subject, ip)
                        error = 'Those credentials were not accepted.'
                        status = 400
                    else:
                        login(request, user)
                        bind_session(request, user, membership)
                        clear_login_failures(subject, ip)
                        record_functional_attributes(
                            event_type='account',
                            outcome='success',
                            role=membership.role,
                        )
                        return redirect(_safe_next(request, request.POST.get('next')))
        record_functional_attributes(event_type='account', outcome='failure')
    return render(
        request,
        'tracker/login.html',
        {
            'error': error,
            'next': _safe_next(
                request, request.GET.get('next') or request.POST.get('next')
            ),
        },
        status=status,
    )


class _LockedAdminLoginForm(AdminAuthenticationForm):
    """Display the lockout error without authenticating or checking passwords."""

    def full_clean(self):
        self._errors = ErrorDict()
        self.cleaned_data = {}
        self.add_error(None, 'Too many attempts. Try again later.')


def _admin_next(request) -> str:
    candidate = request.POST.get('next') or request.GET.get('next')
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return reverse('admin:index', current_app=admin.site.name)


def _admin_login_locked_response(request, identifier: str):
    form = _LockedAdminLoginForm(request, data={'username': identifier})
    context = {
        **admin.site.each_context(request),
        'title': 'Log in',
        'subtitle': None,
        'app_path': request.get_full_path(),
        'username': request.user.get_username(),
        'next': _admin_next(request),
        'form': form,
    }
    response = render(request, 'admin/login.html', context, status=429)
    response['Cache-Control'] = 'no-store'
    return response


@require_http_methods(['GET', 'HEAD', 'POST'])
def admin_login_view(request):
    """Apply the same account and IP login throttles to Django admin login."""
    if request.method != 'POST':
        return admin.site.login(request)
    identifier = (request.POST.get('username') or '').strip()
    ip = client_ip(request)
    account = user_for_login(identifier)
    subject = login_subject(identifier, account)
    with transaction.atomic():
        if lock_login_attempt(subject, ip):
            record_functional_attributes(event_type='account', outcome='failure')
            return _admin_login_locked_response(request, identifier)
        response = admin.site.login(request)
        if (
            response.status_code == 302
            and request.user.is_authenticated
            and request.user.is_staff
        ):
            clear_login_failures(subject, ip)
            record_functional_attributes(
                event_type='account',
                outcome='success',
                role='admin',
            )
            return response
        record_login_failure(subject, ip)
        record_functional_attributes(event_type='account', outcome='failure')
        return response


@require_POST
def logout_view(request):
    session_key = request.session.session_key
    next_url = request.POST.get('next')
    logout(request)
    drop_tracked_session(session_key)
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect('login')


def signup_closed(_request):
    raise Http404()


def _invite_response(response):
    # same-origin keeps the invite URL on this site and lets the browser
    # send this origin on the accept-form POST so Django CSRF can accept it.
    response['Referrer-Policy'] = 'same-origin'
    response['Cache-Control'] = 'no-store'
    return response


@require_http_methods(['GET', 'POST'])
def accept_invite(request):
    posted_token = unquote((request.POST.get('token') or '').strip())
    token = posted_token or unquote(request.session.get('invite_token') or '')
    invitation = invitation_from_token(token) if token else None
    problem = ''
    if token and invitation is None:
        problem = 'This invitation link is not valid.'
    elif invitation is not None and invitation.accepted_at is not None:
        problem = 'This invitation was already used.'
    elif invitation is not None and invitation.revoked_at is not None:
        problem = 'This invitation was revoked.'
    elif invitation is not None and invitation.expires_at <= timezone.now():
        problem = 'This invitation has expired.'
    elif invitation is not None:
        request.session['invite_token'] = token
    usable = invitation is not None and not problem
    signed_in = request.user.is_authenticated
    if signed_in:
        problem = 'Sign out before accepting an invitation.'
        usable = False
    wants_password = bool(
        request.POST.get('new_password1') or request.POST.get('new_password2')
    )
    if request.method == 'POST' and wants_password and usable:
        password = request.POST.get('new_password1') or ''
        confirm = request.POST.get('new_password2') or ''
        if password != confirm:
            problem = 'The two passwords did not match.'
        else:
            try:
                user, membership = accept_invitation(token=token, password=password)
            except ValidationError as exc:
                problem = ' '.join(exc.messages)
            else:
                request.session.pop('invite_token', None)
                login(request, user)
                bind_session(request, user, membership)
                messages.success(
                    request,
                    f'Your username is {user.username}. You can also sign in with this email.',
                )
                record_functional_attributes(
                    event_type='invite',
                    outcome='success',
                    role=membership.role,
                )
                return _invite_response(redirect('home'))
    elif request.method == 'POST' and wants_password:
        record_functional_attributes(event_type='invite', outcome='failure')
    return _invite_response(
        render(
            request,
            'tracker/invite.html',
            {
                'problem': problem,
                'invitation': invitation,
                'token': token if usable else '',
                'ask_for_token': not usable and not signed_in,
                'signed_in': signed_in,
            },
        )
    )


@require_http_methods(['GET', 'POST'])
def password_change(request):
    denied = _require(request)
    if denied:
        return denied
    form = PasswordChangeForm(user=request.user, data=request.POST or None)
    error = ''
    status = 200
    if request.method == 'POST':
        ip = client_ip(request)
        subject = login_subject(request.user.username, request.user)
        with transaction.atomic():
            if lock_login_attempt(subject, ip):
                error = 'Too many attempts. Try again later.'
                status = 429
            elif form.is_valid():
                previous_key = request.session.session_key
                user = form.save()
                update_session_auth_hash(request, user)
                drop_tracked_session(previous_key)
                bind_session(request, user, request.membership)
                clear_login_failures(subject, ip)
                revoke_other_sessions(
                    request,
                    user,
                    actor=user,
                    membership=request.membership,
                )
                return redirect('home')
            elif 'old_password' in form.errors:
                record_login_failure(subject, ip)
    return render(
        request,
        'tracker/password.html',
        {'form': form, 'error': error, 'active_tab': 'account'},
        status=status,
    )


@require_GET
def session_list(request):
    denied = _require(request)
    if denied:
        return denied
    _drop_stale_tracked_sessions(request)
    rows = TrackedSession.objects.filter(user=request.user).order_by('-created_at')
    return render(
        request,
        'tracker/sessions.html',
        {
            'rows': rows,
            'current': request.session.session_key,
            'active_tab': 'account',
        },
    )


@require_POST
def revoke_other_sessions_view(request):
    denied = _require(request, next_url=reverse('session-list'))
    if denied:
        return denied
    revoke_other_sessions(
        request,
        request.user,
        actor=request.user,
        membership=request.membership,
    )
    return redirect('session-list')


@require_http_methods(['GET', 'POST'])
def portal(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_admin(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    error = ''
    if request.method == 'POST' and request.POST.get('form') == 'dismiss-invite':
        pending = list(request.session.get('pending_invite_ids') or [])
        invitation_id = request.POST.get('invitation_id') or ''
        if invitation_id:
            pending = [item for item in pending if item != invitation_id]
        else:
            pending = []
        request.session['pending_invite_ids'] = pending
        request.session.pop('pending_invite_links', None)
        return redirect('portal')
    if request.method == 'POST' and request.POST.get('form') == 'invite':
        try:
            invitation, _token = create_invitation(
                actor=request.user,
                household=request.household,
                email=request.POST.get('email') or '',
                role=request.POST.get('role') or '',
            )
        except ValidationError as exc:
            error = ' '.join(exc.messages)
        else:
            pending = list(request.session.get('pending_invite_ids') or [])
            invitation_id = str(invitation.pk)
            if invitation_id not in pending:
                pending.append(invitation_id)
            request.session['pending_invite_ids'] = pending
            request.session.pop('pending_invite_links', None)
            record_functional_attributes(event_type='invite', outcome='success')
            return redirect('portal')
    if request.method == 'POST' and request.POST.get('form') == 'timezone':
        zone_name = (request.POST.get('timezone') or '').strip()
        previous = request.household.timezone
        try:
            validate_iana_timezone(zone_name)
            request.household.timezone = zone_name
            request.household.save(
                actor=request.user,
                expected_version=request.household.version,
            )
        except ValidationError as exc:
            request.household.timezone = previous
            error = ' '.join(exc.messages)
    return render(
        request,
        'tracker/portal.html',
        _portal_context(request, error=error),
    )


@require_POST
def portal_member(request, membership_id):
    denied = _require(request, next_url=reverse('portal'))
    if denied:
        return denied
    if not can_admin(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    membership = Membership.objects.filter(
        pk=membership_id,
        household=request.household,
    ).first()
    if membership is None:
        raise Http404()
    action = request.POST.get('action') or 'save'
    try:
        if action == 'sign-out':
            sign_out_everywhere(actor=request.user, membership=membership)
        else:
            update_membership(
                actor=request.user,
                membership=membership,
                role=request.POST.get('role') or membership.role,
                is_active=request.POST.get('is_active') == '1',
            )
    except ValidationError as exc:
        return render(
            request,
            'tracker/portal.html',
            _portal_context(request, error=' '.join(exc.messages)),
            status=400,
        )
    if request.user.pk == membership.user_id and action == 'sign-out':
        return redirect('login')
    return redirect('portal')


def _drop_stale_tracked_sessions(request) -> None:
    from django.contrib.sessions.models import Session

    current = request.session.session_key
    keys = list(
        TrackedSession.objects.filter(user=request.user).values_list(
            'session_key', flat=True
        )
    )
    live = set(
        Session.objects.filter(
            session_key__in=keys,
            expire_date__gt=timezone.now(),
        ).values_list('session_key', flat=True)
    )
    if current:
        live.add(current)
    TrackedSession.objects.filter(user=request.user).exclude(
        session_key__in=live
    ).delete()


def _pending_invite_ids(request):
    pending = [str(item) for item in (request.session.get('pending_invite_ids') or [])]
    open_ids = {
        str(pk)
        for pk in Invitation.objects.filter(
            household=request.household,
            accepted_at__isnull=True,
            revoked_at__isnull=True,
            expires_at__gt=timezone.now(),
        ).values_list('pk', flat=True)
    }
    kept = [item for item in pending if item in open_ids]
    if kept != pending or 'pending_invite_links' in request.session:
        request.session['pending_invite_ids'] = kept
        request.session.pop('pending_invite_links', None)
    return kept


def _pending_invite_links(request):
    links = []
    for invitation_id in _pending_invite_ids(request):
        invitation = Invitation.objects.filter(
            pk=invitation_id,
            household=request.household,
        ).first()
        if invitation is None:
            continue
        token = invite_token(invitation)
        links.append(
            {
                'id': invitation_id,
                'url': (
                    request.build_absolute_uri(reverse('accept-invite'))
                    + '#'
                    + quote(token, safe='')
                ),
            }
        )
    return links


def _open_invitations(request, now):
    pending_ids = set(_pending_invite_ids(request))
    invitations = list(
        Invitation.objects.filter(
            household=request.household,
            accepted_at__isnull=True,
            revoked_at__isnull=True,
            expires_at__gt=now,
        ).order_by('created_at')
    )
    for invitation in invitations:
        invitation.link_missing = str(invitation.pk) not in pending_ids
    return invitations


def _portal_context(request, *, error=''):
    now = timezone.now()
    invite_links = _pending_invite_links(request)
    return {
        'members': (
            Membership.objects.filter(household=request.household)
            .select_related('user')
            .order_by('created_at')
        ),
        'invitations': _open_invitations(request, now),
        'invite_links': invite_links,
        'pending_invite_ids': {item['id'] for item in invite_links},
        'error': error,
        'roles': Role.choices,
        'active_tab': 'account',
    }


@require_POST
def portal_invite_revoke(request, invitation_id):
    denied = _require(request, next_url=reverse('portal'))
    if denied:
        return denied
    if not can_admin(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    invitation = Invitation.objects.filter(
        pk=invitation_id,
        household=request.household,
    ).first()
    if invitation is None:
        raise Http404()
    try:
        revoke_invitation(actor=request.user, invitation=invitation)
    except ValidationError as exc:
        return render(
            request,
            'tracker/portal.html',
            _portal_context(request, error=' '.join(exc.messages)),
            status=400,
        )
    return redirect('portal')


@require_POST
def portal_invite_reissue(request, invitation_id):
    denied = _require(request, next_url=reverse('portal'))
    if denied:
        return denied
    if not can_admin(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    invitation = Invitation.objects.filter(
        pk=invitation_id,
        household=request.household,
    ).first()
    if invitation is None:
        raise Http404()
    try:
        fresh, _token = reissue_invitation(actor=request.user, invitation=invitation)
    except ValidationError as exc:
        return render(
            request,
            'tracker/portal.html',
            _portal_context(request, error=' '.join(exc.messages)),
            status=400,
        )
    pending = [
        item
        for item in (request.session.get('pending_invite_ids') or [])
        if item != str(invitation.pk)
    ]
    pending.append(str(fresh.pk))
    request.session['pending_invite_ids'] = pending
    request.session.pop('pending_invite_links', None)
    return redirect('portal')


def _baby(request):
    return request.household.babies.order_by('created_at').first()


def _parse_when(request):
    raw = (request.POST.get('occurred_at') or '').strip()
    if not raw:
        return timezone.now()
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError({'occurred_at': 'Enter a valid time.'}) from exc
    if parsed.year < 2 or parsed.year > 9998:
        raise ValidationError({'occurred_at': 'Enter a valid time.'})
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone_or_utc(request.household.timezone))
    parsed = ensure_aware(parsed, 'occurred_at')
    reject_if_too_far_future(parsed)
    return parsed


def _day_from(request, day_text=None):
    if day_text:
        try:
            parsed = date.fromisoformat(day_text)
        except ValueError as exc:
            raise Http404() from exc
        if parsed.year < 2 or parsed.year > 9998:
            raise Http404()
        return parsed
    zone = zone_or_utc(request.household.timezone)
    return timezone.now().astimezone(zone).date()


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    target = etag.removeprefix('W/').strip()
    for raw in header.split(','):
        candidate = raw.strip()
        if candidate == '*':
            return True
        if candidate.removeprefix('W/').strip() == target:
            return True
    return False


def _range_key(request) -> str:
    key = request.GET.get('range') or request.POST.get('range') or '24h'
    if key not in RANGE_LABELS:
        return '24h'
    return key


def _history_kind(request) -> str:
    raw = (request.GET.get('kind') or request.POST.get('kind') or '').strip().lower()
    if history_kinds(raw) is None:
        return ''
    return raw


def _before_pk(request):
    raw = (request.GET.get('before') or '').strip()
    if not raw:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


def _empty_range_context() -> dict:
    return {
        'history_mode': 'range',
        'range_mode': True,
        'range_key': '24h',
        'kind': '',
        'kind_choices': KIND_CHOICES,
        'next_before': None,
        'more_rows': False,
        'continue_day': None,
        'range_label': RANGE_LABELS['24h'],
        'range_choices': RANGE_LINKS,
        'events': [],
        'summary': empty_history_summary(),
        'week_strip': None,
        'filter_categories': FILTER_CATEGORIES,
        'selected_categories': [],
        'notes_only': False,
        'filters_count': 0,
        'filter_partial_qs': '',
        'clear_filters_url': '',
        'range_url': '',
    }


def _history_filters_from(request) -> tuple[list[str], bool]:
    source = request.POST if request.method == 'POST' else request.GET
    return parse_history_filters(source)


def _history_nav_context(
    request,
    *,
    history_mode: str,
    selected_day: date | None = None,
    categories: list[str] | None = None,
    notes_only: bool = False,
    now: datetime | None = None,
) -> dict:
    now = now or timezone.now()
    zone = zone_or_utc(request.household.timezone)
    local_now = now.astimezone(zone)
    today = local_now.date()
    requested_week = parse_date_param(request.GET.get('week'))
    week_end = anchor_week_end(today, requested_week, selected_day)
    cats = list(categories or [])
    week_strip = build_week_strip(
        today=today,
        week_end=week_end,
        selected_day=selected_day,
        categories=cats,
        notes_only=notes_only,
    )
    base_path = reverse('history')
    if history_mode == 'day' and selected_day is not None:
        clear_extra = {
            'day': selected_day.isoformat(),
            'week': week_end.isoformat(),
        }
    elif history_mode == 'week':
        clear_extra = {'view': 'week', 'week': week_end.isoformat()}
    else:
        clear_extra = {'range': _range_key(request)}
    clear_qs = urlencode(clear_extra)
    range_qs = filter_query_params(
        categories=cats,
        notes_only=notes_only,
        extra={'range': _range_key(request)},
    )
    filter_partial_qs = filter_query_params(
        categories=cats,
        notes_only=notes_only,
    )
    return {
        'history_mode': history_mode,
        'week_strip': week_strip,
        'week_end_iso': week_end.isoformat(),
        'selected_day_iso': selected_day.isoformat() if selected_day else '',
        'history_today_label': f'{local_now:%a}, {local_now:%b} {local_now.day}',
        'filter_categories': FILTER_CATEGORIES,
        'selected_categories': cats,
        'notes_only': notes_only,
        'filters_count': filter_count(cats, notes_only),
        'filter_partial_qs': filter_partial_qs,
        'clear_filters_url': f'{base_path}?{clear_qs}' if clear_qs else base_path,
        'range_url': f'{base_path}?{range_qs}' if range_qs else base_path,
    }


def _week_history_context(request) -> dict:
    baby = _baby(request)
    now = timezone.now()
    categories, notes_only = _history_filters_from(request)
    nav = _history_nav_context(
        request,
        history_mode='week',
        selected_day=None,
        categories=categories,
        notes_only=notes_only,
        now=now,
    )
    week_end = nav['week_strip']['week_end']
    week_grid = build_week_grid(
        baby,
        week_end=week_end,
        categories=categories,
        notes_only=notes_only,
        now=now,
    )
    partial_qs = filter_query_params(
        categories=categories,
        notes_only=notes_only,
        extra={'view': 'week', 'week': week_end.isoformat()},
    )
    return {
        **nav,
        'active_tab': 'history',
        'range_mode': False,
        'baby': baby,
        'day': week_end,
        'week_grid': week_grid,
        'partial_url': f'{reverse("timeline-partial")}?{partial_qs}',
        'marker': change_marker(baby) if baby else '0',
        'idempotency_key': str(uuid.uuid4()),
    }


def _day_history_context(request, day: date) -> dict:
    baby = _baby(request)
    now = timezone.now()
    categories, notes_only = _history_filters_from(request)
    nav = _history_nav_context(
        request,
        history_mode='day',
        selected_day=day,
        categories=categories,
        notes_only=notes_only,
        now=now,
    )
    day_detail = build_day_detail(
        baby,
        day,
        categories=categories,
        notes_only=notes_only,
        now=now,
    )
    partial_qs = filter_query_params(
        categories=categories,
        notes_only=notes_only,
        extra={'view': 'day', 'day': day.isoformat()},
    )
    return {
        **nav,
        'active_tab': 'history',
        'range_mode': False,
        'baby': baby,
        'day': day,
        'day_detail': day_detail,
        'events': day_detail['events'],
        'partial_url': f'{reverse("timeline-partial")}?{partial_qs}',
        'marker': change_marker(baby) if baby else '0',
        'idempotency_key': str(uuid.uuid4()),
    }


def _range_context(request, key):
    baby = _baby(request)
    now = timezone.now()
    categories, notes_only = _history_filters_from(request)
    kind = categories[0] if len(categories) == 1 else ''
    kinds = selected_event_kinds(categories)
    rows = (
        events_in_range(baby, key, now=now, kinds=kinds)
        if baby
        else Event.objects.none()
    )
    if notes_only and baby is not None:
        rows = rows.exclude(Q(notes__isnull=True) | Q(notes=''))
    limit = HISTORY_PAGE_SIZE if key in PAGED_RANGES else None
    events, next_before = slice_history(
        rows, before_pk=_before_pk(request), limit=limit, baby=baby
    )
    more_rows = request.GET.get('more') == '1'
    summary = empty_history_summary() if more_rows else summarize_history(rows)
    last_diaper = latest_diaper(baby) if baby else None
    continue_day = None
    before = _before_pk(request)
    if more_rows and baby is not None and before is not None:
        cursor_qs = events_in_range(baby, key, now=now, kinds=kinds)
        if notes_only:
            cursor_qs = cursor_qs.exclude(Q(notes__isnull=True) | Q(notes=''))
        cursor = cursor_qs.filter(pk=before).first()
        if cursor is None:
            cursor = Event.all_objects.filter(
                pk=before, baby=baby, household=baby.household
            ).first()
        if cursor is not None:
            continue_day = baby.household.local_date(cursor.occurred_at)
    nav = _history_nav_context(
        request,
        history_mode='range',
        selected_day=None,
        categories=categories,
        notes_only=notes_only,
        now=now,
    )
    partial_qs = filter_query_params(
        categories=categories,
        notes_only=notes_only,
        extra={'range': key},
    )
    return {
        **nav,
        'active_tab': 'history',
        'range_mode': True,
        'range_key': key,
        'kind': kind,
        'kind_choices': KIND_CHOICES,
        'next_before': next_before,
        'more_rows': more_rows,
        'continue_day': continue_day,
        'range_label': RANGE_LABELS[key],
        'range_choices': RANGE_LINKS,
        'baby': baby,
        'events': events,
        'summary': summary,
        'since_diaper': time_since(last_diaper.occurred_at, now=now)
        if last_diaper
        else None,
        'partial_url': f'{reverse("timeline-partial")}?{partial_qs}',
        'marker': change_marker(baby) if baby else '0',
        'idempotency_key': str(uuid.uuid4()),
    }


def _timeline_partial_context(request, day):
    baby = _baby(request)
    events = list(events_on_day(baby, day)) if baby is not None else []
    categories, notes_only = _history_filters_from(request)
    kinds = selected_event_kinds(categories)
    if kinds:
        events = [event for event in events if event.kind in kinds]
    if notes_only:
        events = [event for event in events if event.notes]
    last_diaper = latest_diaper(baby) if baby else None
    return {
        'range_mode': False,
        'baby': baby,
        'day': day,
        'events': events,
        'diaper_counts': diaper_counts(events),
        'since_diaper': time_since(last_diaper.occurred_at) if last_diaper else None,
    }


def _timeline_context(request, day):
    context = _timeline_partial_context(request, day)
    baby = context['baby']
    categories, notes_only = _history_filters_from(request)
    nav = _history_nav_context(
        request,
        history_mode='legacy_day',
        selected_day=day,
        categories=categories,
        notes_only=notes_only,
    )
    return {
        **nav,
        **context,
        'active_tab': 'history',
        'previous_day': day - timedelta(days=1),
        'next_day': day + timedelta(days=1),
        'partial_url': f'{reverse("timeline-partial")}?'
        + filter_query_params(
            categories=categories,
            notes_only=notes_only,
            extra={'day': day.isoformat()},
        ),
        'marker': change_marker(baby) if baby else '0',
        'idempotency_key': str(uuid.uuid4()),
    }


def _trends_context(request):
    days = trend_length(request.GET.get('days'))
    baby = _baby(request)
    if baby is None:
        report = empty_trends(request.household, days)
    else:
        report = build_trends(baby, days)
    report['lengths'] = TREND_LENGTHS
    report['active_tab'] = 'trends'
    return report


def _save_error(request, message, status):
    if request.headers.get('HX-Request'):
        response = render(
            request,
            'tracker/save_result.html',
            {'error': message, 'saved': False},
            status=status,
        )
        response['X-Swap-Error'] = '1'
        return response
    day_raw = (request.POST.get('day') or '').strip()
    if day_raw:
        try:
            context = _timeline_context(request, _day_from(request, day_raw))
        except Http404:
            context = _range_context(request, _range_key(request))
    else:
        context = _range_context(request, _range_key(request))
    context['save_error'] = message
    return render(request, 'tracker/history.html', context, status=status)


@require_safe
def timeline(request, day=None):
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    if day is None:
        return render(
            request,
            'tracker/history.html',
            _range_context(request, _range_key(request)),
        )
    return render(
        request,
        'tracker/history.html',
        _timeline_context(request, _day_from(request, day)),
    )


@require_safe
def timeline_partial(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    view_mode = (request.GET.get('view') or '').strip().lower()
    if view_mode == 'week':
        return render(
            request,
            'tracker/history_week_grid.html',
            _week_history_context(request),
        )
    day_text = request.GET.get('day')
    if view_mode == 'day' and day_text:
        day = _day_from(request, day_text)
        return render(
            request,
            'tracker/history_day_detail.html',
            _day_history_context(request, day),
        )
    if not day_text:
        context = _range_context(request, _range_key(request))
        if request.GET.get('more') == '1':
            return render(request, 'tracker/history_more.html', context)
        return render(request, 'tracker/range_panel.html', context)
    day = _day_from(request, day_text)
    return render(
        request,
        'tracker/timeline_partial.html',
        _timeline_partial_context(request, day),
    )


@require_safe
def trends(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    return render(
        request,
        'tracker/trends.html',
        {**_trends_context(request), 'active_tab': 'trends'},
    )


@require_safe
def trends_partial(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    return render(request, 'tracker/trends_panel.html', _trends_context(request))


@require_safe
def timeline_marker(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    baby = _baby(request)
    marker = change_marker(baby) if baby else '0'
    etag = f'"{marker}"'
    if _etag_matches(request.headers.get('If-None-Match'), etag):
        response = HttpResponse(status=304)
    else:
        response = JsonResponse({'marker': marker})
    response['ETag'] = etag
    response['Cache-Control'] = 'no-store'
    return response


def _posted_flag(request, name) -> bool:
    return request.POST.get(name) in ('1', 'on', 'true')


def _posted_diaper_type(request) -> str:
    if any(name in request.POST for name in ('wet', 'dirty', 'dry')):
        return type_from_flags(
            wet=request.POST.get('wet') == '1',
            dirty=request.POST.get('dirty') == '1',
            dry=request.POST.get('dry') == '1',
        )
    return request.POST.get('diaper_type') or ''


def _diaper_sheet_context(request, *, event=None, error='', overrides=None):
    now = timezone.now()
    zone = zone_or_utc(request.household.timezone)
    flags = (
        flags_for(event.diaper_type)
        if event is not None
        else {'wet': False, 'dirty': False, 'dry': False}
    )
    archive = (
        event.archive if event is not None and isinstance(event.archive, dict) else {}
    )
    when = event.occurred_at if event is not None else now
    overrides = overrides or {}
    if overrides.get('occurred_at'):
        when_value = overrides['occurred_at']
    else:
        when_value = when.astimezone(zone).strftime('%Y-%m-%dT%H:%M')
    editable = (
        can_create(request.membership)
        if event is None
        else can_edit_event(request.membership, event)
    )
    wet = overrides.get('wet', flags['wet'])
    dirty = overrides.get('dirty', flags['dirty'])
    dry = overrides.get('dry', flags['dry'])
    return {
        'event': event,
        'error': error,
        'editable': editable,
        'wet': wet,
        'dirty': dirty,
        'dry': dry,
        'texture': overrides.get(
            'texture', normalize_texture(archive.get('dirty_texture') or '')
        ),
        'color': overrides.get(
            'color', normalize_color(archive.get('dirty_color') or '')
        ),
        'blowout': overrides.get('blowout', bool(archive.get('blowout'))),
        'rash': overrides.get('rash', bool(archive.get('rash'))),
        'notes': overrides.get('notes', event.notes if event is not None else ''),
        'when_value': when_value,
        'textures': TEXTURES,
        'colors': COLORS,
        'idempotency_key': str(uuid.uuid4()),
    }


def _diaper_error_overrides(request):
    return {
        'wet': request.POST.get('wet') == '1',
        'dirty': request.POST.get('dirty') == '1',
        'dry': request.POST.get('dry') == '1',
        'texture': request.POST.get('texture') or '',
        'color': request.POST.get('color') or '',
        'blowout': _posted_flag(request, 'blowout'),
        'rash': _posted_flag(request, 'rash'),
        'notes': request.POST.get('notes') or '',
        'occurred_at': (request.POST.get('occurred_at') or '').strip(),
    }


_LOOKUP_ERRORS = (ValidationError, ValueError)


def _diaper_error_event(request, event_id):
    if not event_id:
        return None
    try:
        return Event.objects.filter(
            pk=event_id, household=request.household, kind=Event.Kind.DIAPER
        ).first()
    except _LOOKUP_ERRORS:
        return None


@require_GET
def diaper_sheet(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    event = None
    raw = (request.GET.get('event') or '').strip()
    if raw:
        event = _event_for(request, raw)
        if event.kind != Event.Kind.DIAPER:
            raise Http404()
    return render(
        request,
        'tracker/diaper_sheet.html',
        _diaper_sheet_context(request, event=event),
    )


@require_POST
def diaper_create(request):
    denied = _require(request, next_url=reverse('history'))
    if denied:
        return denied
    baby = _baby(request)
    if baby is None or not can_create(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    record_functional_attributes(event_type='diaper', role=request.membership.role)
    sheet = request.POST.get('sheet') == '1'
    raw_id = (request.POST.get('event_id') or '').strip()
    event = None
    replay = False
    try:
        version_raw = (request.POST.get('version') or '').strip()
        try:
            expected = int(version_raw) if version_raw else None
        except ValueError as exc:
            raise ValidationError({'version': 'Enter a valid version.'}) from exc
        diaper_type = _posted_diaper_type(request)
        has_dirty = diaper_type in ('dirty', 'both')
        texture = (request.POST.get('texture') or '') if has_dirty else ''
        color = (request.POST.get('color') or '') if has_dirty else ''
        if raw_id:
            event = _event_for(request, raw_id)
            if event.kind != Event.Kind.DIAPER:
                raise Http404()
            if not can_edit_event(request.membership, event):
                return HttpResponseForbidden('You cannot do that.')
            if expected is None:
                raise VersionConflict(
                    model_label=Event._meta.label,
                    pk=event.pk,
                    expected_version=-1,
                    current_version=event.version,
                )
            event = update_diaper(
                actor=request.user,
                event=event,
                diaper_type=diaper_type,
                occurred_at=_parse_when(request),
                notes=request.POST.get('notes') or '',
                expected_version=expected,
                texture=texture,
                color=color,
                blowout=_posted_flag(request, 'blowout'),
                rash=_posted_flag(request, 'rash'),
                replace_detail=True,
            )
        else:
            event, replay = create_diaper(
                actor=request.user,
                baby=baby,
                diaper_type=diaper_type,
                occurred_at=_parse_when(request),
                notes=request.POST.get('notes') or '',
                idempotency_key=request.POST.get('idempotency_key') or '',
                texture=texture,
                color=color,
                blowout=_posted_flag(request, 'blowout'),
                rash=_posted_flag(request, 'rash'),
            )
    except VersionConflict:
        record_functional_attributes(event_type='diaper', outcome='conflict')
        message = 'This entry changed. Reload and try again.'
        if sheet:
            return render(
                request,
                'tracker/diaper_sheet.html',
                _diaper_sheet_context(
                    request,
                    event=_diaper_error_event(request, raw_id),
                    error=message,
                    overrides=_diaper_error_overrides(request),
                ),
                status=409,
            )
        return _save_error(request, message, 409)
    except ValidationError as exc:
        record_functional_attributes(event_type='diaper', outcome='failure')
        message = ' '.join(exc.messages)
        if sheet:
            return render(
                request,
                'tracker/diaper_sheet.html',
                _diaper_sheet_context(
                    request,
                    event=_diaper_error_event(request, raw_id),
                    error=message,
                    overrides=_diaper_error_overrides(request),
                ),
                status=400,
            )
        return _save_error(request, message, 400)
    except Http404:
        raise
    except Exception:
        log_save_failure()
        record_functional_attributes(event_type='diaper', outcome='failure')
        if sheet:
            return render(
                request,
                'tracker/diaper_sheet.html',
                _diaper_sheet_context(
                    request,
                    event=_diaper_error_event(request, raw_id),
                    error='Not saved',
                    overrides=_diaper_error_overrides(request),
                ),
                status=500,
            )
        return _save_error(request, 'Not saved', 500)
    record_functional_attributes(
        event_type=event.diaper_type or 'diaper', outcome='success'
    )
    if not request.headers.get('HX-Request'):
        return redirect('history')
    response = _saved_toast(
        request,
        event=event,
        replay=replay,
        label=f'{DIAPER_LABELS.get(event.diaper_type, "Diaper")} diaper',
        close='close-diaper' if sheet else '',
        created=not bool(raw_id) and not replay and event.version == 1,
        retarget=sheet,
    )
    if not sheet:
        response['HX-Trigger'] = 'refresh-timeline'
    return response


@require_POST
def event_delete(request, event_id):
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    event = _event_for(request, event_id)
    if not can_delete_event(request.membership, event):
        return HttpResponseForbidden('You cannot do that.')
    intent = (request.POST.get('intent') or '').strip()
    version_raw = (request.POST.get('version') or '').strip()
    if not version_raw:
        return render(
            request,
            'tracker/save_result.html',
            {'saved': False, 'error': 'This entry changed. Reload and try again.'},
            status=409,
        )
    partner = _combo_partner(event)
    if partner is not None and not can_delete_event(request.membership, partner):
        return HttpResponseForbidden('You cannot do that.')
    try:
        expected = int(version_raw)
    except ValueError:
        return render(
            request,
            'tracker/save_result.html',
            {'saved': False, 'error': 'This entry changed. Reload and try again.'},
            status=400,
        )
    try:
        with transaction.atomic():
            event = _soft_delete_event(
                event,
                actor=request.user,
                expected_version=expected,
            )
            if partner is not None:
                partner.refresh_from_db()
                _soft_delete_event(
                    partner,
                    actor=request.user,
                    expected_version=partner.version,
                )
    except VersionConflict:
        return render(
            request,
            'tracker/save_result.html',
            {'saved': False, 'error': 'This entry changed. Reload and try again.'},
            status=409,
        )
    except DeletedRecord:
        raise Http404() from None
    if request.headers.get('HX-Request'):
        if intent == 'delete':
            response = render(
                request,
                'tracker/save_result.html',
                {
                    'deleted': True,
                    'event': event,
                    'can_undo': can_restore_event(request.membership, event),
                },
            )
            response['HX-Trigger'] = _close_trigger(event.kind)
            return response
        response = render(
            request,
            'tracker/save_result.html',
            {
                'undone': True,
                'event': event,
                'can_undo': can_restore_event(request.membership, event),
            },
        )
        response['HX-Trigger'] = 'refresh-timeline'
        return response
    return redirect('history')


@require_POST
def event_restore(request, event_id):
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    event = _event_for(request, event_id, allow_deleted=True)
    if not can_restore_event(request.membership, event):
        return HttpResponseForbidden('You cannot do that.')
    partner = _combo_partner(event, allow_deleted=True)
    if (
        partner is not None
        and partner.deleted_at is not None
        and not can_restore_event(request.membership, partner)
    ):
        return HttpResponseForbidden('You cannot do that.')
    timer_stopped = False
    try:
        with transaction.atomic():
            event.restore(actor=request.user, expected_version=event.version)
            event.refresh_from_db()
            if (event.archive or {}).get('stopped_on_delete'):
                timer_stopped = True
                archive = dict(event.archive)
                archive.pop('stopped_on_delete', None)
                event.archive = archive
                event.save(actor=request.user, expected_version=event.version)
            if partner is not None and partner.deleted_at is not None:
                partner.refresh_from_db()
                partner.restore(actor=request.user, expected_version=partner.version)
                partner.refresh_from_db()
                if (partner.archive or {}).get('stopped_on_delete'):
                    timer_stopped = True
                    p_archive = dict(partner.archive)
                    p_archive.pop('stopped_on_delete', None)
                    partner.archive = p_archive
                    partner.save(actor=request.user, expected_version=partner.version)
    except VersionConflict:
        return HttpResponse('This entry changed. Reload and try again.', status=409)
    except RecordNotDeleted:
        raise Http404() from None
    if request.headers.get('HX-Request'):
        response = render(
            request,
            'tracker/save_result.html',
            {'restored': True, 'timer_stopped': timer_stopped},
        )
        response['HX-Trigger'] = 'refresh-timeline'
        return response
    return redirect('history')


@require_GET
def event_history(request, event_id):
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    event = Event.objects.filter(pk=event_id, household=request.household).first()
    if event is None:
        raise Http404()
    return render(
        request,
        'tracker/event_history.html',
        {'event': event, 'entries': list(event.history()), 'active_tab': 'history'},
    )


def _combo_partner(event, *, allow_deleted=False):
    archive = event.archive if isinstance(event.archive, dict) else {}
    combo_id = archive.get('combo_id') or ''
    if not combo_id:
        return None
    manager = Event.all_objects if allow_deleted else Event.objects
    return (
        manager.filter(baby_id=event.baby_id, archive__combo_id=combo_id)
        .exclude(pk=event.pk)
        .first()
    )


def _soft_delete_event(event, *, actor, expected_version):
    event, wrote = clear_open_timer(
        event,
        actor=actor,
        expected_version=expected_version,
    )
    delete_version = event.version if wrote else expected_version
    event.delete(actor=actor, expected_version=delete_version)
    return event


def _event_for(request, event_id, *, allow_deleted=False):
    manager = Event.all_objects if allow_deleted else Event.objects
    try:
        event = manager.filter(pk=event_id, household=request.household).first()
    except _LOOKUP_ERRORS:
        raise Http404() from None
    if event is None:
        raise Http404()
    return event


def _saved_toast(
    request, *, event, replay, label, close='', created=False, retarget=True
):
    response = render(
        request,
        'tracker/save_result.html',
        {
            'saved': True,
            'replay': replay,
            'created': created,
            'label': label,
            'when': when_label(event.occurred_at),
            'event': event,
        },
    )
    if retarget:
        response['HX-Retarget'] = '#log-toast'
        response['HX-Reswap'] = 'innerHTML'
    payload = {'refresh-timeline': True}
    if close:
        payload[close] = True
    response['HX-Trigger'] = json.dumps(payload)
    return response


def _close_trigger(kind) -> str:
    close = {
        Event.Kind.SLEEP: 'close-sleep',
        Event.Kind.FEED: 'close-feed',
        Event.Kind.BOTTLE: 'close-feed',
        Event.Kind.SOLIDS: 'close-feed',
        Event.Kind.PUMP: 'close-pump',
        Event.Kind.DIAPER: 'close-diaper',
    }.get(kind)
    payload = {'refresh-timeline': True}
    if close:
        payload[close] = True
    return json.dumps(payload)


def _parse_optional_when(request, name):
    raw = (request.POST.get(name) or '').strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError({name: 'Enter a valid time.'}) from exc
    if parsed.year < 2 or parsed.year > 9998:
        raise ValidationError({name: 'Enter a valid time.'})
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone_or_utc(request.household.timezone))
    return ensure_aware(parsed, name)


def _clock_parts(instant, zone):
    local = instant.astimezone(zone)
    hour24 = local.hour
    hour = hour24 % 12 or 12
    return {
        'date': local.date().isoformat(),
        'hour': str(hour),
        'minute': f'{local.minute:02d}',
        'ampm': 'AM' if hour24 < 12 else 'PM',
        'local_value': local.strftime('%Y-%m-%dT%H:%M'),
    }


def _sleep_days(today, *extras):
    dates = [today - timedelta(days=offset) for offset in range(14, -1, -1)]
    for extra in extras:
        if extra is not None and extra not in dates:
            dates.append(extra)
    dates.sort()
    days = []
    for day in dates:
        label = 'Today' if day == today else f'{day.strftime("%a %b")} {day.day}'
        days.append({'value': day.isoformat(), 'label': label})
    return days


def _sleep_sheet_context(request, *, event=None, error=''):
    baby = _baby(request)
    now = timezone.now()
    zone = zone_or_utc(request.household.timezone)
    local_now = now.astimezone(zone)
    if event is None and baby is not None:
        event = open_sleep(baby)
    start_at = event.occurred_at if event is not None else now
    end_at = None
    if event is not None and not event.sleep_active:
        end_at = sleep_end(event)
    running = bool(event and event.sleep_active)
    editable = (
        can_create(request.membership)
        if event is None
        else can_edit_event(request.membership, event)
    )
    return {
        'event': event,
        'error': error,
        'running': running,
        'editable': editable,
        'zone': getattr(zone, 'key', str(zone)),
        'server_now': now.isoformat(timespec='milliseconds'),
        'start_iso': (
            start_at.isoformat(timespec='milliseconds') if running or end_at else ''
        ),
        'end_iso': end_at.isoformat(timespec='milliseconds') if end_at else '',
        'start_value': (
            event.occurred_at.isoformat()
            if event is not None
            else _clock_parts(start_at, zone)['local_value']
        ),
        'end_value': end_at.isoformat() if end_at else '',
        'start': _clock_parts(start_at, zone),
        'end': _clock_parts(end_at, zone) if end_at else None,
        'start_label': when_label(start_at),
        'end_label': when_label(end_at) if end_at else '',
        'notes': event.notes if event is not None else '',
        'days': _sleep_days(
            local_now.date(),
            start_at.astimezone(zone).date(),
            end_at.astimezone(zone).date() if end_at else None,
        ),
        'hours': [str(hour) for hour in range(1, 13)],
        'minutes': [f'{minute:02d}' for minute in range(60)],
        'ampm': ('AM', 'PM'),
        'act_url': reverse('sleep-act'),
        'start_key': str(uuid.uuid4()),
        'stop_key': str(uuid.uuid4()),
        'idempotency_key': str(uuid.uuid4()),
    }


def _sleep_error_event(baby, event_id):
    if not event_id:
        return None
    try:
        return Event.objects.filter(
            pk=event_id, baby=baby, kind=Event.Kind.SLEEP
        ).first()
    except ValidationError, ValueError:
        return None


@require_GET
def sleep_sheet(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    event = None
    raw = (request.GET.get('event') or '').strip()
    if raw:
        event = _event_for(request, raw)
        if event.kind != Event.Kind.SLEEP:
            raise Http404()
    return render(
        request, 'tracker/sleep_sheet.html', _sleep_sheet_context(request, event=event)
    )


@require_POST
def sleep_act(request):
    denied = _require(request, next_url=reverse('history'))
    if denied:
        return denied
    if not can_create(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    baby = _baby(request)
    if baby is None:
        return HttpResponseForbidden('You cannot do that.')
    action = (request.POST.get('action') or '').strip()
    event_id = (request.POST.get('event_id') or '').strip() or None
    record_functional_attributes(event_type='sleep', role=request.membership.role)
    try:
        version_raw = (request.POST.get('version') or '').strip()
        expected = int(version_raw) if version_raw else None
        if action == 'start':
            event, replay = start_sleep(
                actor=request.user,
                baby=baby,
                occurred_at=_parse_when(request),
                notes=request.POST.get('notes') or '',
                idempotency_key=request.POST.get('idempotency_key') or '',
            )
        elif action == 'stop':
            current = open_sleep(baby)
            if current is not None and not can_edit_event(request.membership, current):
                return HttpResponseForbidden('You cannot do that.')
            event, replay = stop_sleep(
                actor=request.user,
                baby=baby,
                idempotency_key=request.POST.get('idempotency_key') or '',
                expected_version=expected,
                event_id=event_id,
                occurred_at=_parse_optional_when(request, 'occurred_at'),
                ended_at=_parse_optional_when(request, 'ended_at'),
                notes=request.POST.get('notes'),
            )
        elif action in {'save', 'revise'}:
            if event_id:
                current = Event.objects.filter(pk=event_id, baby=baby).first()
                if current is not None and not can_edit_event(
                    request.membership, current
                ):
                    return HttpResponseForbidden('You cannot do that.')
            event, replay = save_sleep(
                actor=request.user,
                baby=baby,
                occurred_at=_parse_when(request),
                ended_at=_parse_optional_when(request, 'ended_at'),
                notes=request.POST.get('notes') or '',
                idempotency_key=request.POST.get('idempotency_key') or '',
                expected_version=expected,
                event_id=event_id,
            )
        else:
            raise ValidationError({'action': 'Unknown sleep action.'})
    except VersionConflict:
        record_functional_attributes(event_type='sleep', outcome='conflict')
        return render(
            request,
            'tracker/sleep_sheet.html',
            _sleep_sheet_context(
                request,
                event=_sleep_error_event(baby, event_id),
                error='This entry changed. Reload and try again.',
            ),
            status=409,
        )
    except (ValidationError, ValueError) as exc:
        record_functional_attributes(event_type='sleep', outcome='failure')
        message = (
            ' '.join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        )
        return render(
            request,
            'tracker/sleep_sheet.html',
            _sleep_sheet_context(
                request,
                event=_sleep_error_event(baby, event_id),
                error=message,
            ),
            status=400,
        )
    except Exception as exc:
        log_sleep_failure(exc)
        record_functional_attributes(event_type='sleep', outcome='save_failed')
        return render(
            request,
            'tracker/sleep_sheet.html',
            _sleep_sheet_context(
                request,
                event=_sleep_error_event(baby, event_id),
                error='Not saved',
            ),
            status=500,
        )
    record_functional_attributes(event_type='sleep', outcome='success')
    if action == 'save':
        if not request.headers.get('HX-Request'):
            return redirect('history')
        return _saved_toast(
            request,
            event=event,
            replay=replay,
            label='Sleep',
            close='close-sleep',
            created=not bool(event_id) and not replay and event.version == 1,
        )
    return render(
        request,
        'tracker/sleep_sheet.html',
        _sleep_sheet_context(request, event=event),
    )


def _clock_number(text, field):
    try:
        value = float(text)
    except ValueError as exc:
        raise ValidationError({field: 'Enter a number.'}) from exc
    if not math.isfinite(value):
        raise ValidationError({field: 'Enter a finite number.'})
    return value


def _posted_side_seconds(request, side):
    """Minutes plus optional seconds from the breastfeed clock."""
    minutes_raw = request.POST.get(f'{side}_minutes')
    seconds_key = f'{side}_seconds'
    if request.POST.get('clock_edited') != '1':
        return None
    if seconds_key not in request.POST:
        text = (minutes_raw or '').strip()
        if text == '':
            return None
        minutes = _clock_number(text, f'{side}_minutes')
        if minutes < 0:
            raise ValidationError(
                {f'{side}_minutes': 'Enter a time that is not negative.'}
            )
        total = minutes * 60
        if not math.isfinite(total) or total > MAX_SIDE_SECONDS:
            raise ValidationError(
                {f'{side}_minutes': 'Side durations cannot exceed 24 hours.'}
            )
        return int(round(total))
    minutes_text = (minutes_raw or '').strip()
    seconds_text = (request.POST.get(seconds_key) or '').strip()
    if minutes_text == '' and seconds_text == '':
        return None
    minutes = (
        0.0 if minutes_text == '' else _clock_number(minutes_text, f'{side}_minutes')
    )
    seconds = 0.0 if seconds_text == '' else _clock_number(seconds_text, seconds_key)
    if minutes < 0 or seconds < 0:
        raise ValidationError({f'{side}_minutes': 'Enter a time that is not negative.'})
    total = minutes * 60 + seconds
    if not math.isfinite(total) or total > MAX_SIDE_SECONDS:
        raise ValidationError(
            {f'{side}_minutes': 'Side durations cannot exceed 24 hours.'}
        )
    return int(round(total))


FEED_SHEET_KINDS = {
    Event.Kind.FEED: 'breast',
    Event.Kind.BOTTLE: 'bottle',
    Event.Kind.SOLIDS: 'solids',
}
FEED_TEMPLATES = {
    'menu': 'tracker/feed_menu.html',
    'breast': 'tracker/feed_breast.html',
    'bottle': 'tracker/feed_bottle.html',
    'solids': 'tracker/feed_solids.html',
    'combo': 'tracker/feed_combo.html',
}
FEED_SAVE_LABELS = {
    'breast': 'Breastfeed',
    'bottle': 'Bottle',
    'solids': 'Solids',
    'combo': 'Combo feed',
}
FEED_ERROR_KINDS = {
    'breast': Event.Kind.FEED,
    'bottle': Event.Kind.BOTTLE,
    'solids': Event.Kind.SOLIDS,
}


def _feed_kind(request, event=None) -> str:
    raw = (request.POST.get('kind') or request.GET.get('kind') or '').strip()
    if raw in {'breast', 'bottle', 'solids', 'combo'}:
        return raw
    if event is not None:
        kind = FEED_SHEET_KINDS.get(event.kind)
        if kind:
            return kind
        raise Http404()
    return 'menu'


def _feed_error_event(baby, event_id, kind='breast'):
    expected = FEED_ERROR_KINDS.get(kind)
    if not event_id or expected is None:
        return None
    try:
        parsed_id = uuid.UUID(str(event_id))
    except ValueError:
        return None
    return Event.objects.filter(pk=parsed_id, baby=baby, kind=expected).first()


def _feed_error_overrides(request):
    overrides = {
        'notes': request.POST.get('notes') or '',
        'bottle_type': (request.POST.get('bottle_type') or '').strip(),
    }
    if request.POST.get('clock_edited') == '1':
        overrides['clock_edited'] = '1'
        for key, target in (
            ('left_minutes', 'left_minutes'),
            ('left_seconds', 'left_remainder'),
            ('right_minutes', 'right_minutes'),
            ('right_seconds', 'right_remainder'),
        ):
            if key in request.POST:
                overrides[target] = (request.POST.get(key) or '').strip()
    for key in (
        'bottle_type',
        'volume',
        'unit',
        'foods',
        'amount',
        'reaction',
        'left_minutes',
        'right_minutes',
    ):
        if key in request.POST:
            overrides[key] = (request.POST.get(key) or '').strip()
    raw_when = (request.POST.get('occurred_at') or '').strip()
    if raw_when:
        overrides['occurred_at'] = raw_when
    return overrides


def _sheet_ml(amount):
    if amount is None:
        return None
    number = float(amount)
    if number.is_integer():
        return int(number)
    return number


def _feed_sheet_context(
    request, *, kind='breast', event=None, error='', overrides=None
):
    baby = _baby(request)
    now = timezone.now()
    zone = zone_or_utc(request.household.timezone)
    local_now = now.astimezone(zone)
    session = open_feed(baby) if baby is not None else None
    editing = event if event is not None else None
    if kind == 'breast' and editing is None:
        editing = session
    start_at = editing.occurred_at if editing is not None else now
    left = right = 0
    running_side = ''
    if editing is not None and editing.kind == Event.Kind.FEED:
        shown_left, shown_right = display_totals(editing, now=now)
        left = int(shown_left or 0)
        right = int(shown_right or 0)
        if editing.feed_state == Event.FeedState.ACTIVE:
            running_side = current_side(editing, now=now)
    editable = (
        can_create(request.membership)
        if editing is None
        else can_edit_event(request.membership, editing)
    )
    show_timer = kind == 'breast' and (
        editing is None
        or editing.feed_state in (Event.FeedState.ACTIVE, Event.FeedState.PAUSED)
    )
    archive = (
        editing.archive
        if editing is not None and isinstance(editing.archive, dict)
        else {}
    )
    volume = archive.get('volume') if isinstance(archive.get('volume'), dict) else {}
    last_ml = last_bottle_ml(
        baby, exclude=getattr(editing, 'pk', None) if kind == 'bottle' else None
    )
    overrides = overrides or {}
    if overrides.get('occurred_at'):
        try:
            parsed = datetime.fromisoformat(overrides['occurred_at'])
            if 2 <= parsed.year <= 9998:
                start_at = (
                    parsed.replace(tzinfo=zone) if parsed.tzinfo is None else parsed
                )
        except ValueError:
            pass
    return {
        'kind': kind,
        'event': editing if kind != 'menu' else None,
        'error': error,
        'editable': editable,
        'show_timer': show_timer,
        'running_side': running_side,
        'clock_edited': overrides.get('clock_edited', ''),
        'left_seconds': left,
        'right_seconds': right,
        'left_minutes': overrides.get(
            'left_minutes', '' if kind == 'combo' else left // 60
        ),
        'right_minutes': overrides.get(
            'right_minutes', '' if kind == 'combo' else right // 60
        ),
        'left_remainder': overrides.get('left_remainder', left % 60),
        'right_remainder': overrides.get('right_remainder', right % 60),
        'total_minutes': (left + right) // 60,
        'total_remainder': (left + right) % 60,
        'last_side': last_side_used(baby) if baby is not None else '',
        'notes': overrides.get('notes', editing.notes if editing is not None else ''),
        'bottle_type': overrides.get(
            'bottle_type', archive.get('bottle_type') or 'breast_milk'
        ),
        'amount': overrides.get(
            'amount',
            overrides.get(
                'volume',
                (
                    archive.get('amount') or ''
                    if kind == 'solids'
                    else (
                        volume.get('amount')
                        if volume.get('amount') is not None
                        else (
                            ''
                            if archive.get('volume_ml') is None
                            else archive.get('volume_ml')
                        )
                    )
                ),
            ),
        ),
        'volume': overrides.get(
            'volume',
            volume.get('amount')
            if volume.get('amount') is not None
            else ('' if archive.get('volume_ml') is None else archive.get('volume_ml')),
        ),
        'unit': overrides.get('unit', volume.get('unit') or 'ml'),
        'foods': overrides.get('foods', archive.get('foods') or ''),
        'reaction': overrides.get('reaction', archive.get('reaction') or ''),
        'last_ml': _sheet_ml(last_ml),
        'zone': getattr(zone, 'key', str(zone)),
        'server_now': now.isoformat(timespec='milliseconds'),
        'start': _clock_parts(start_at, zone),
        'start_label': when_label(start_at),
        'days': _sleep_days(local_now.date(), start_at.astimezone(zone).date()),
        'hours': [str(hour) for hour in range(1, 13)],
        'minutes': [f'{minute:02d}' for minute in range(60)],
        'ampm': ('AM', 'PM'),
        'act_url': reverse('feed-act'),
        'left_key': str(uuid.uuid4()),
        'right_key': str(uuid.uuid4()),
        'idempotency_key': str(uuid.uuid4()),
    }


def _posted_minutes(request, side):
    text = (request.POST.get(f'{side}_minutes') or '').strip()
    if text == '':
        return 0
    try:
        minutes = float(text)
    except ValueError as exc:
        raise ValidationError(
            {f'{side}_minutes': 'Enter a number of minutes.'}
        ) from exc
    if not math.isfinite(minutes):
        raise ValidationError({f'{side}_minutes': 'Enter a finite number.'})
    if minutes < 0:
        raise ValidationError({f'{side}_minutes': 'Enter a time that is not negative.'})
    total = minutes * 60
    if total > MAX_SIDE_SECONDS:
        raise ValidationError(
            {f'{side}_minutes': 'Side durations cannot exceed 24 hours.'}
        )
    return int(round(total))


@require_GET
def feed_sheet(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    event = None
    raw = (request.GET.get('event') or '').strip()
    if raw:
        event = _event_for(request, raw)
    kind = _feed_kind(request, event)
    if event is not None and kind != 'menu':
        expected = {
            'breast': Event.Kind.FEED,
            'bottle': Event.Kind.BOTTLE,
            'solids': Event.Kind.SOLIDS,
        }.get(kind)
        if expected is None or event.kind != expected:
            raise Http404()
    return render(
        request,
        FEED_TEMPLATES[kind],
        _feed_sheet_context(request, kind=kind, event=event),
    )


@require_POST
def feed_act(request):
    denied = _require(request, next_url=reverse('history'))
    if denied:
        return denied
    if not can_create(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    baby = _baby(request)
    if baby is None:
        return HttpResponseForbidden('You cannot do that.')
    action = (request.POST.get('action') or 'save').strip()
    event_id = (request.POST.get('event_id') or '').strip() or None
    kind = (request.POST.get('kind') or 'breast').strip() or 'breast'
    if kind not in {'breast', 'bottle', 'solids', 'combo'}:
        kind = 'breast'
    record_functional_attributes(event_type='feed', role=request.membership.role)
    event = None
    replay = False
    try:
        version_raw = (request.POST.get('version') or '').strip()
        expected = int(version_raw) if version_raw else None
        key = request.POST.get('idempotency_key') or ''
        if action in {'start', 'pause', 'switch', 'resume', 'finish'}:
            kind = 'breast'
            current = open_feed(baby)
            if current is not None and not can_edit_event(request.membership, current):
                return HttpResponseForbidden('You cannot do that.')
            if action in {'start', 'pause'}:
                event, _replay = press_side(
                    actor=request.user,
                    baby=baby,
                    side=request.POST.get('side') or '',
                    idempotency_key=key,
                    expected_version=expected,
                    requested_action=action,
                )
            else:
                event, _replay = apply_timer(
                    actor=request.user,
                    baby=baby,
                    action=action,
                    side=request.POST.get('side') or '',
                    idempotency_key=key,
                    expected_version=expected,
                )
        elif action == 'save' and kind == 'breast':
            target_id = event_id
            current = open_feed(baby)
            if target_id:
                current = (
                    Event.all_objects.filter(pk=target_id, baby=baby).first() or current
                )
            if current is not None and not can_edit_event(request.membership, current):
                return HttpResponseForbidden('You cannot do that.')
            event, replay = save_breast(
                actor=request.user,
                baby=baby,
                occurred_at=_parse_when(request),
                left_seconds=_posted_side_seconds(request, 'left'),
                right_seconds=_posted_side_seconds(request, 'right'),
                notes=request.POST.get('notes') or '',
                idempotency_key=key,
                event_id=event_id,
                expected_version=expected,
            )
        elif action == 'save' and kind == 'bottle':
            if event_id:
                current = Event.objects.filter(pk=event_id, baby=baby).first()
                if current is not None and not can_edit_event(
                    request.membership, current
                ):
                    return HttpResponseForbidden('You cannot do that.')
            event, replay = save_bottle_sheet(
                actor=request.user,
                baby=baby,
                bottle_type=request.POST.get('bottle_type') or '',
                volume=request.POST.get('volume') or '',
                unit=request.POST.get('unit') or 'ml',
                occurred_at=_parse_when(request),
                notes=request.POST.get('notes') or '',
                idempotency_key=key,
                event_id=event_id,
                expected_version=expected,
            )
        elif action == 'save' and kind == 'solids':
            if event_id:
                current = Event.objects.filter(pk=event_id, baby=baby).first()
                if current is not None and not can_edit_event(
                    request.membership, current
                ):
                    return HttpResponseForbidden('You cannot do that.')
            event, replay = save_solids(
                actor=request.user,
                baby=baby,
                foods=request.POST.get('foods') or '',
                amount=request.POST.get('amount') or '',
                reaction=request.POST.get('reaction') or '',
                occurred_at=_parse_when(request),
                notes=request.POST.get('notes') or '',
                idempotency_key=key,
                event_id=event_id,
                expected_version=expected,
            )
        elif action == 'save' and kind == 'combo':
            event, _bottle, replay = save_combo(
                actor=request.user,
                baby=baby,
                occurred_at=_parse_when(request),
                left_seconds=_posted_minutes(request, 'left'),
                right_seconds=_posted_minutes(request, 'right'),
                bottle_type=request.POST.get('bottle_type') or 'breast_milk',
                volume=request.POST.get('volume') or '',
                unit=request.POST.get('unit') or 'ml',
                notes=request.POST.get('notes') or '',
                idempotency_key=key,
            )
        else:
            raise ValidationError({'action': 'Unknown feed action.'})
    except VersionConflict:
        record_functional_attributes(event_type='feed', outcome='conflict')
        return render(
            request,
            FEED_TEMPLATES.get(kind, 'tracker/feed_breast.html'),
            _feed_sheet_context(
                request,
                kind=kind,
                event=_feed_error_event(baby, event_id, kind),
                error='This entry changed. Reload and try again.',
                overrides=_feed_error_overrides(request),
            ),
            status=409,
        )
    except (ValidationError, ValueError) as exc:
        record_functional_attributes(event_type='feed', outcome='failure')
        message = (
            ' '.join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        )
        return render(
            request,
            FEED_TEMPLATES.get(kind, 'tracker/feed_breast.html'),
            _feed_sheet_context(
                request,
                kind=kind,
                event=_feed_error_event(baby, event_id, kind),
                error=message,
                overrides=_feed_error_overrides(request),
            ),
            status=400,
        )
    except DeletedRecord:
        record_functional_attributes(event_type='feed', outcome='conflict')
        return render(
            request,
            FEED_TEMPLATES.get(kind, 'tracker/feed_breast.html'),
            _feed_sheet_context(
                request,
                kind=kind,
                event=None,
                error='This entry was deleted.',
                overrides=_feed_error_overrides(request),
            ),
            status=409,
        )
    except Exception as exc:
        log_timer_failure(exc)
        record_functional_attributes(event_type='feed', outcome='save_failed')
        return render(
            request,
            FEED_TEMPLATES.get(kind, 'tracker/feed_breast.html'),
            _feed_sheet_context(
                request,
                kind=kind,
                event=_feed_error_event(baby, event_id, kind),
                error='Not saved',
                overrides=_feed_error_overrides(request),
            ),
            status=500,
        )
    record_functional_attributes(event_type='feed', outcome='success')
    if action == 'save':
        if not request.headers.get('HX-Request'):
            return redirect('history')
        if kind == 'breast' and event.feed_state == Event.FeedState.ACTIVE:
            response = render(
                request,
                'tracker/feed_breast.html',
                _feed_sheet_context(request, event=event),
            )
            response['HX-Trigger'] = json.dumps({'refresh-timeline': True})
            return response
        return _saved_toast(
            request,
            event=event,
            replay=replay,
            label=FEED_SAVE_LABELS.get(kind, 'Feed'),
            close='close-feed',
            created=not bool(event_id)
            and not replay
            and (kind == 'combo' or event.version == 1),
        )
    if not request.headers.get('HX-Request'):
        return redirect('history')
    return render(
        request,
        'tracker/feed_breast.html',
        _feed_sheet_context(
            request,
            kind='breast',
            event=(
                event
                if event is not None and event.feed_state != Event.FeedState.FINISHED
                else None
            ),
        ),
    )


def _amount_text(value) -> str:
    if value in (None, ''):
        return ''
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return str(number)


def _posted_duration(request):
    hours = (request.POST.get('total_hours') or '').strip()
    minutes = (request.POST.get('total_minutes') or '').strip()
    seconds = (request.POST.get('total_seconds') or '').strip()
    if hours == '' and minutes == '' and seconds == '':
        return None
    try:
        hour_count = int(hours or '0')
        minute_count = int(minutes or '0')
        second_count = int(seconds or '0')
    except ValueError as exc:
        raise ValidationError(
            {'total_minutes': 'Enter hours, minutes, and seconds as whole numbers.'}
        ) from exc
    if hour_count < 0 or minute_count < 0 or second_count < 0:
        raise ValidationError({'total_minutes': 'Duration cannot be negative.'})
    return hour_count * 3600 + minute_count * 60 + second_count


def _pump_error_event(baby, event_id):
    if event_id:
        try:
            found = Event.objects.filter(
                pk=event_id, baby=baby, kind=Event.Kind.PUMP
            ).first()
        except _LOOKUP_ERRORS:
            found = None
        if found is not None:
            return found
    return open_pump(baby) if baby is not None else None


def _pump_sheet_context(request, *, event=None, error='', mode=None, overrides=None):
    baby = _baby(request)
    now = timezone.now()
    zone = zone_or_utc(request.household.timezone)
    local_now = now.astimezone(zone)
    if event is None and baby is not None:
        event = open_pump(baby)
    archive = (
        event.archive if event is not None and isinstance(event.archive, dict) else {}
    )
    if mode not in ('sides', 'total'):
        mode = archive.get('mode') or 'sides'
    if mode not in ('sides', 'total'):
        mode = 'sides'
    left = right = total = 0
    running = ''
    seconds = 0
    if event is not None:
        left, right, total, running = pump_elapsed(event, now=now)
        seconds = shown_duration(event, now=now)
    hours, remainder = divmod(int(seconds), 3600)
    minutes, secs = divmod(remainder, 60)
    start_at = event.occurred_at if event is not None else now
    overrides = overrides or {}
    if overrides.get('occurred_at'):
        try:
            parsed = datetime.fromisoformat(overrides['occurred_at'])
            if 2 <= parsed.year <= 9998:
                start_at = (
                    parsed.replace(tzinfo=zone) if parsed.tzinfo is None else parsed
                )
        except ValueError:
            pass
    volume = archive.get('volume_ml')
    editable = (
        can_create(request.membership)
        if event is None
        else can_edit_event(request.membership, event)
    )
    left_ml = overrides.get('left_ml', _amount_text(archive.get('left_ml')))
    right_ml = overrides.get('right_ml', _amount_text(archive.get('right_ml')))
    total_ml = overrides.get(
        'total_ml', _amount_text(volume if mode == 'total' else None)
    )
    return {
        'event': event,
        'error': error,
        'editable': editable,
        'mode': mode,
        'show_timer': event is None
        or event.feed_state in (Event.FeedState.ACTIVE, Event.FeedState.PAUSED),
        'running': running,
        'left_seconds': left,
        'right_seconds': right,
        'total_seconds': total,
        'duration_seconds': int(seconds),
        'duration_hours': hours,
        'duration_minutes': minutes,
        'duration_seconds_part': secs,
        'posted_hours': overrides.get('total_hours', ''),
        'posted_minutes': overrides.get('total_minutes', ''),
        'posted_seconds': overrides.get('total_seconds', ''),
        'left_ml': left_ml,
        'right_ml': right_ml,
        'total_ml': total_ml,
        'volume_label': '—' if volume in (None, '') else f'{_amount_text(volume)} mL',
        'notes': overrides.get('notes', event.notes if event is not None else ''),
        'zone': getattr(zone, 'key', str(zone)),
        'server_now': now.isoformat(timespec='milliseconds'),
        'start': _clock_parts(start_at, zone),
        'start_label': when_label(start_at),
        'days': _sleep_days(local_now.date(), start_at.astimezone(zone).date()),
        'hours': [str(hour) for hour in range(1, 13)],
        'minutes': [f'{minute:02d}' for minute in range(60)],
        'ampm': ('AM', 'PM'),
        'act_url': reverse('pump-act'),
        'mode_key': str(uuid.uuid4()),
        'left_key': str(uuid.uuid4()),
        'right_key': str(uuid.uuid4()),
        'total_key': str(uuid.uuid4()),
        'idempotency_key': str(uuid.uuid4()),
    }


def _pump_error_overrides(request):
    overrides = {
        'notes': request.POST.get('notes') or '',
        'left_ml': (request.POST.get('left_ml') or '').strip(),
        'right_ml': (request.POST.get('right_ml') or '').strip(),
        'total_ml': (request.POST.get('total_ml') or '').strip(),
        'occurred_at': (request.POST.get('occurred_at') or '').strip(),
    }
    if (
        'total_hours' in request.POST
        or 'total_minutes' in request.POST
        or 'total_seconds' in request.POST
    ):
        overrides['total_hours'] = (request.POST.get('total_hours') or '').strip()
        overrides['total_minutes'] = (request.POST.get('total_minutes') or '').strip()
        overrides['total_seconds'] = (request.POST.get('total_seconds') or '').strip()
    return overrides


@require_GET
def pump_sheet(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_view(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    event = None
    raw = (request.GET.get('event') or '').strip()
    if raw:
        event = _event_for(request, raw)
        if event.kind != Event.Kind.PUMP:
            raise Http404()
    return render(
        request,
        'tracker/pump_sheet.html',
        _pump_sheet_context(request, event=event),
    )


@require_POST
def pump_act(request):
    denied = _require(request, next_url=reverse('history'))
    if denied:
        return denied
    if not can_create(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    baby = _baby(request)
    if baby is None:
        return HttpResponseForbidden('You cannot do that.')
    action = (request.POST.get('action') or 'save').strip()
    event_id = (request.POST.get('event_id') or '').strip() or None
    mode = (request.POST.get('mode') or 'sides').strip()
    record_functional_attributes(event_type='pump', role=request.membership.role)
    event = None
    replay = False
    try:
        version_raw = (request.POST.get('version') or '').strip()
        try:
            expected = int(version_raw) if version_raw else None
        except ValueError as exc:
            raise ValidationError({'version': 'Enter a valid version.'}) from exc
        key = request.POST.get('idempotency_key') or ''
        current = open_pump(baby)
        if action in {'press', 'mode'}:
            target = current
        elif event_id:
            try:
                target = (
                    Event.objects.filter(
                        pk=event_id, baby=baby, kind=Event.Kind.PUMP
                    ).first()
                    or current
                )
            except _LOOKUP_ERRORS:
                raise ValidationError(
                    {'event_id': 'Check your input and try again.'}
                ) from None
        else:
            target = current
        if target is not None and not can_edit_event(request.membership, target):
            return HttpResponseForbidden('You cannot do that.')
        if action == 'press':
            event, _replay = press_pump(
                actor=request.user,
                baby=baby,
                target=request.POST.get('side') or '',
                idempotency_key=key,
                expected_version=expected,
            )
        elif action == 'mode':
            event, _replay = set_pump_mode(
                actor=request.user,
                baby=baby,
                mode=mode,
                idempotency_key=key,
                expected_version=expected,
            )
            return render(
                request,
                'tracker/pump_sheet.html',
                _pump_sheet_context(request, event=event, mode=mode),
            )
        elif action == 'save':
            event, replay = save_pump(
                actor=request.user,
                baby=baby,
                occurred_at=_parse_when(request),
                mode=mode,
                notes=request.POST.get('notes') or '',
                left_ml=request.POST.get('left_ml') or '',
                right_ml=request.POST.get('right_ml') or '',
                total_ml=request.POST.get('total_ml') or '',
                total_seconds=_posted_duration(request),
                idempotency_key=key,
                event_id=event_id,
                expected_version=expected,
            )
        else:
            raise ValidationError({'action': 'Unknown pump action.'})
    except VersionConflict:
        record_functional_attributes(event_type='pump', outcome='conflict')
        return render(
            request,
            'tracker/pump_sheet.html',
            _pump_sheet_context(
                request,
                event=_pump_error_event(baby, event_id),
                error='This entry changed. Reload and try again.',
                mode=mode,
                overrides=_pump_error_overrides(request),
            ),
            status=409,
        )
    except (ValidationError, ValueError) as exc:
        record_functional_attributes(event_type='pump', outcome='failure')
        message = (
            ' '.join(exc.messages)
            if isinstance(exc, ValidationError)
            else 'Check your input and try again.'
        )
        return render(
            request,
            'tracker/pump_sheet.html',
            _pump_sheet_context(
                request,
                event=_pump_error_event(baby, event_id),
                error=message,
                mode=mode,
                overrides=_pump_error_overrides(request),
            ),
            status=400,
        )
    except Exception:
        log_pump_failure()
        record_functional_attributes(event_type='pump', outcome='save_failed')
        return render(
            request,
            'tracker/pump_sheet.html',
            _pump_sheet_context(
                request,
                event=_pump_error_event(baby, event_id),
                error='Not saved',
                mode=mode,
                overrides=_pump_error_overrides(request),
            ),
            status=500,
        )
    record_functional_attributes(event_type='pump', outcome='success')
    if action == 'save':
        if not request.headers.get('HX-Request'):
            return redirect('history')
        return _saved_toast(
            request,
            event=event,
            replay=replay,
            label='Pump',
            close='close-pump',
            created=not bool(event_id) and not replay and event.version == 1,
        )
    return render(
        request,
        'tracker/pump_sheet.html',
        _pump_sheet_context(request, event=event),
    )


def _export_or_deny(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_export(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    return None


def _export_response(body: str, content_type: str, filename: str):
    response = HttpResponse(body, content_type=content_type)
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Cache-Control'] = 'no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@require_GET
def export_csv(request):
    denied = _export_or_deny(request)
    if denied:
        return denied
    household = request.household
    body = csv_for_household(household)
    record_functional_attributes(
        event_type='export',
        outcome='success',
        role=request.membership.role,
    )
    return _export_response(
        body,
        'text/csv; charset=utf-8',
        export_filename(household, 'csv'),
    )


@require_GET
def export_json(request):
    denied = _export_or_deny(request)
    if denied:
        return denied
    household = request.household
    body = json_for_household(household)
    record_functional_attributes(
        event_type='export',
        outcome='success',
        role=request.membership.role,
    )
    return _export_response(
        body,
        'application/json',
        export_filename(household, 'json'),
    )


CSV_CONTENT_TYPES = frozenset(
    {
        'text/csv',
        'application/csv',
        'text/plain',
        'application/vnd.ms-excel',
        'application/octet-stream',
    }
)
PREVIEW_PAGE_SIZE = 100
BATCH_PAGE_SIZE = 20
ROLLBACK_PAGE_SIZE = 100
UPLOAD_OVERHEAD_BYTES = 65536
DECISION_CHOICES = frozenset({'keep', 'apply'})
ROLLBACK_CHOICES = frozenset({'keep', 'remove'})


def _import_or_deny(request):
    denied = _require(request)
    if denied:
        return denied, None
    if not can_import(request.membership):
        return HttpResponseForbidden('You cannot do that.'), None
    return None, _baby(request)


def _import_batch(request, batch_id):
    return ImportBatch.objects.filter(
        pk=batch_id,
        household=request.household,
    ).first()


def _page_number(raw) -> int:
    try:
        page = int(raw or '1')
    except ValueError:
        return 1
    return max(page, 1)


def _preview_page(request) -> int:
    return _page_number(request.GET.get('page'))


def _import_home_context(request, baby, *, error=''):
    qs = ImportBatch.objects.filter(household=request.household).order_by('-created_at')
    status_filter = (request.GET.get('status') or '').strip()
    if status_filter == ImportBatch.Status.COMMITTED:
        qs = qs.filter(status=ImportBatch.Status.COMMITTED)
    else:
        status_filter = ''
    total = qs.count()
    page_count = max((total + BATCH_PAGE_SIZE - 1) // BATCH_PAGE_SIZE, 1)
    page = min(_page_number(request.GET.get('page')), page_count)
    start = (page - 1) * BATCH_PAGE_SIZE
    batches = list(qs[start : start + BATCH_PAGE_SIZE])
    return {
        'batches': batches,
        'baby': baby,
        'error': error,
        'page': page,
        'page_count': page_count,
        'batch_count': total,
        'status_filter': status_filter,
        'active_tab': 'account',
    }


def _import_preview_context(request, batch, *, error=''):
    from tracker.extra_models import ImportFile

    members = list(
        request.household.memberships.filter(is_active=True).select_related('user')
    )
    name_map = batch.name_map or {}
    names = sorted(
        {
            (mapped or {}).get('caregiver_name') or ''
            for mapped in batch.rows.values_list('mapped', flat=True)
            if (mapped or {}).get('caregiver_name')
        }
    )
    name_rows = [
        {'name': name, 'mapped': str(name_map.get(name) or '')} for name in names
    ]
    rows_qs = batch.rows.order_by('record_type', 'row_number')
    row_count = rows_qs.count()
    page_count = max((row_count + PREVIEW_PAGE_SIZE - 1) // PREVIEW_PAGE_SIZE, 1)
    page = min(_preview_page(request), page_count)
    start = (page - 1) * PREVIEW_PAGE_SIZE
    page_rows = list(rows_qs[start : start + PREVIEW_PAGE_SIZE])
    decision_rows = batch.rows.filter(disposition__in={'changed', 'reimport'})
    changed_count = decision_rows.count()
    apply_count = decision_rows.filter(decision='apply').count()
    keep_count = decision_rows.filter(decision='keep').count()
    pending_changed_count = changed_count - apply_count - keep_count
    return {
        'batch': batch,
        'rows': page_rows,
        'changed_count': changed_count,
        'apply_count': apply_count,
        'keep_count': keep_count,
        'pending_changed_count': pending_changed_count,
        'members': members,
        'name_rows': name_rows,
        'error': error,
        'has_file': ImportFile.objects.filter(batch=batch).exists(),
        'page': page,
        'page_count': page_count,
        'row_count': row_count,
        'active_tab': 'account',
    }


def _upload_name(upload) -> str:
    raw = (getattr(upload, 'name', None) or '').replace('\\', '/')
    cleaned = ''.join(char for char in raw.rsplit('/', 1)[-1] if char.isprintable())
    return cleaned.strip()


def _request_too_large(request) -> bool:
    raw = request.META.get('CONTENT_LENGTH') or ''
    if not raw.isdigit():
        return False
    return int(raw) > settings.IMPORT_MAX_BYTES + UPLOAD_OVERHEAD_BYTES


def _csv_upload_error(upload) -> str:
    if upload is None:
        return 'Choose a CSV file.'
    name = _upload_name(upload)
    if not name.lower().endswith('.csv'):
        return 'Upload a .csv file.'
    content_type = (upload.content_type or '').split(';')[0].strip().lower()
    if content_type and content_type not in CSV_CONTENT_TYPES:
        return 'Upload a CSV file.'
    if upload.size > settings.IMPORT_MAX_BYTES:
        return 'That file is too large.'
    if upload.size == 0:
        return 'The file is empty.'
    return ''


def _safe_csv_filename(name: str) -> str:
    cleaned = ''.join(
        char
        for char in (name or '')
        if char.isprintable() and char not in {'"', '\\', '/'}
    ).strip()
    if not cleaned.lower().endswith('.csv'):
        return 'nara-import.csv'
    stem = cleaned[:-4][:251]
    return f'{stem}.csv'


@require_GET
def import_home(request):
    denied, baby = _import_or_deny(request)
    if denied:
        return denied
    return render(
        request,
        'tracker/import_home.html',
        _import_home_context(request, baby),
    )


@require_POST
def import_upload(request):
    denied, baby = _import_or_deny(request)
    if denied:
        return denied
    if baby is None:
        record_functional_attributes(
            event_type='import',
            outcome='failure',
            role=request.membership.role,
        )
        return render(
            request,
            'tracker/import_home.html',
            _import_home_context(
                request,
                baby,
                error='Add a baby before importing.',
            ),
            status=400,
        )
    if _request_too_large(request):
        record_functional_attributes(
            event_type='import',
            outcome='failure',
            role=request.membership.role,
        )
        return render(
            request,
            'tracker/import_home.html',
            _import_home_context(request, baby, error='That file is too large.'),
            status=400,
        )
    upload = request.FILES.get('export')
    error = _csv_upload_error(upload)
    if error:
        record_functional_attributes(
            event_type='import',
            outcome='failure',
            role=request.membership.role,
        )
        return render(
            request,
            'tracker/import_home.html',
            _import_home_context(request, baby, error=error),
            status=400,
        )
    try:
        text = upload.read().decode('utf-8-sig')
    except UnicodeDecodeError:
        record_functional_attributes(
            event_type='import',
            outcome='failure',
            role=request.membership.role,
        )
        return render(
            request,
            'tracker/import_home.html',
            _import_home_context(
                request,
                baby,
                error='The file could not be read.',
            ),
            status=400,
        )
    upload.seek(0)
    upload.name = _upload_name(upload)
    try:
        batch = stage_upload(
            actor=request.user,
            household=request.household,
            baby=baby,
            uploaded=upload,
            text=text,
        )
    except ValidationError as exc:
        record_functional_attributes(
            event_type='import',
            outcome='failure',
            role=request.membership.role,
        )
        return render(
            request,
            'tracker/import_home.html',
            _import_home_context(request, baby, error=' '.join(exc.messages)),
            status=400,
        )
    record_functional_attributes(
        event_type='import',
        outcome='success',
        role=request.membership.role,
    )
    return redirect('import-preview', batch_id=batch.pk)


def _apply_preview_choices(request, batch) -> None:
    allowed_rows = {str(pk) for pk in batch.rows.values_list('pk', flat=True)}
    allowed_names = {
        (mapped or {}).get('caregiver_name') or ''
        for mapped in batch.rows.values_list('mapped', flat=True)
        if (mapped or {}).get('caregiver_name')
    }
    decisions = {}
    posted_map = {}
    for key, value in request.POST.items():
        if key.startswith('decision-'):
            row_id = key.removeprefix('decision-')
            if row_id in allowed_rows and value in DECISION_CHOICES:
                decisions[row_id] = value
        elif key.startswith('map-'):
            name = key.removeprefix('map-')
            if name in allowed_names:
                posted_map[name] = value
    if decisions:
        set_decisions(batch, decisions)
    if posted_map:
        member_ids = {
            str(item.user_id)
            for item in request.household.memberships.filter(is_active=True)
        }
        merged_map = dict(batch.name_map or {})
        for name, user_id in posted_map.items():
            merged_map[name] = user_id if user_id in member_ids else ''
        set_name_map(batch, merged_map, actor=request.user)


@require_http_methods(['GET', 'POST'])
def import_preview(request, batch_id):
    denied, _baby_obj = _import_or_deny(request)
    if denied:
        return denied
    batch = _import_batch(request, batch_id)
    if batch is None:
        raise Http404()
    if request.method == 'POST':
        if batch.status != ImportBatch.Status.STAGED:
            return render(
                request,
                'tracker/import_preview.html',
                _import_preview_context(
                    request,
                    batch,
                    error='Only a staged batch can change choices.',
                ),
                status=400,
            )
        _apply_preview_choices(request, batch)
        next_page = request.POST.get('next_page')
        page = (
            _page_number(next_page) if next_page is not None else _preview_page(request)
        )
        target = reverse('import-preview', kwargs={'batch_id': batch.pk})
        if page > 1:
            target = f'{target}?page={page}'
        return redirect(target)
    return render(
        request,
        'tracker/import_preview.html',
        _import_preview_context(request, batch),
    )


@require_POST
def import_commit(request, batch_id):
    denied, _baby_obj = _import_or_deny(request)
    if denied:
        return denied
    batch = _import_batch(request, batch_id)
    if batch is None:
        raise Http404()
    if batch.status != ImportBatch.Status.STAGED:
        record_functional_attributes(
            event_type='import',
            outcome='failure',
            role=request.membership.role,
        )
        return render(
            request,
            'tracker/import_preview.html',
            _import_preview_context(
                request,
                batch,
                error='This batch is not staged.',
            ),
            status=400,
        )
    _apply_preview_choices(request, batch)
    batch.refresh_from_db()
    pending_changed = batch.rows.filter(
        disposition__in={'changed', 'reimport'},
        decision='pending',
    ).exclude(classification=ImportRow.Classification.ERROR)
    if pending_changed.exists():
        record_functional_attributes(
            event_type='import',
            outcome='failure',
            role=request.membership.role,
        )
        return render(
            request,
            'tracker/import_preview.html',
            _import_preview_context(
                request,
                batch,
                error=(
                    'Choose Keep existing or Apply update for every changed '
                    'record before committing.'
                ),
            ),
            status=400,
        )
    skip = request.POST.get('skip_errors') == '1'
    try:
        commit_batch(batch, actor=request.user, skip_errors=skip)
    except ValidationError as exc:
        record_functional_attributes(
            event_type='import',
            outcome='failure',
            role=request.membership.role,
        )
        batch.refresh_from_db()
        return render(
            request,
            'tracker/import_preview.html',
            _import_preview_context(
                request,
                batch,
                error=' '.join(exc.messages),
            ),
            status=400,
        )
    record_functional_attributes(
        event_type='import',
        outcome='success',
        role=request.membership.role,
    )
    return redirect('import-preview', batch_id=batch.pk)


@require_POST
def import_abandon(request, batch_id):
    denied, _baby_obj = _import_or_deny(request)
    if denied:
        return denied
    batch = _import_batch(request, batch_id)
    if batch is None:
        raise Http404()
    try:
        abandon(batch, actor=request.user)
    except ValidationError as exc:
        batch.refresh_from_db()
        return render(
            request,
            'tracker/import_preview.html',
            _import_preview_context(
                request,
                batch,
                error=' '.join(exc.messages),
            ),
            status=400,
        )
    return redirect('import-home')


def _save_rollback_choices(request, batch, edited) -> dict[str, str]:
    allowed_ids = {str(event.pk) for event in edited}
    by_choice: dict[str, list[str]] = {choice: [] for choice in ROLLBACK_CHOICES}
    for key, value in request.POST.items():
        if not key.startswith('choice-'):
            continue
        event_id = key.removeprefix('choice-')
        if event_id in allowed_ids and value in ROLLBACK_CHOICES:
            by_choice[value].append(event_id)
    for choice, event_ids in by_choice.items():
        if event_ids:
            batch.links.filter(event_id__in=event_ids).update(rollback_choice=choice)
    return {
        str(event_id): choice
        for event_id, choice in batch.links.filter(
            rollback_choice__in=ROLLBACK_CHOICES
        ).values_list('event_id', 'rollback_choice')
    }


def _rollback_context(request, batch, edited, *, error='', can_rollback=True):
    saved = {
        str(event_id): choice
        for event_id, choice in batch.links.filter(
            rollback_choice__in=ROLLBACK_CHOICES
        ).values_list('event_id', 'rollback_choice')
    }
    edited_count = len(edited)
    page_count = max((edited_count + ROLLBACK_PAGE_SIZE - 1) // ROLLBACK_PAGE_SIZE, 1)
    page = min(_page_number(request.GET.get('page')), page_count)
    start = (page - 1) * ROLLBACK_PAGE_SIZE
    page_events = edited[start : start + ROLLBACK_PAGE_SIZE]
    edited_rows = [
        {'event': event, 'choice': saved.get(str(event.pk), '')}
        for event in page_events
    ]
    remaining_count = sum(
        1 for event in edited if saved.get(str(event.pk)) not in ROLLBACK_CHOICES
    )
    return {
        'batch': batch,
        'edited': page_events,
        'edited_rows': edited_rows,
        'edited_count': edited_count,
        'remaining_count': remaining_count,
        'page': page,
        'page_count': page_count,
        'can_rollback': can_rollback,
        'error': error,
        'active_tab': 'account',
    }


@require_http_methods(['GET', 'POST'])
def import_rollback(request, batch_id):
    denied, _baby_obj = _import_or_deny(request)
    if denied:
        return denied
    batch = _import_batch(request, batch_id)
    if batch is None:
        raise Http404()
    if batch.status != ImportBatch.Status.COMMITTED:
        return render(
            request,
            'tracker/import_rollback.html',
            _rollback_context(
                request,
                batch,
                [],
                error='Only a committed batch can be rolled back.',
                can_rollback=False,
            ),
            status=400,
        )
    if batch.purged_at is not None:
        return render(
            request,
            'tracker/import_rollback.html',
            _rollback_context(
                request,
                batch,
                [],
                error='A purged batch cannot be rolled back.',
                can_rollback=False,
            ),
            status=400,
        )
    try:
        edited = rollback_preview(batch)
    except ValidationError as exc:
        return render(
            request,
            'tracker/import_rollback.html',
            _rollback_context(
                request,
                batch,
                [],
                error=' '.join(exc.messages),
                can_rollback=False,
            ),
            status=400,
        )
    error = ''
    status = 200
    if request.method == 'POST':
        decisions = _save_rollback_choices(request, batch, edited)
        next_page = request.POST.get('next_page')
        if request.POST.get('action') == 'save' or next_page is not None:
            page = (
                _page_number(next_page)
                if next_page is not None
                else _page_number(request.GET.get('page'))
            )
            target = reverse('import-rollback', kwargs={'batch_id': batch.pk})
            if page > 1:
                target = f'{target}?page={page}'
            return redirect(target)
        try:
            rollback_batch(batch, actor=request.user, decisions=decisions)
        except RollbackNeedsDecision as exc:
            edited = exc.events
            error = 'Choose keep or remove for each edited record.'
            status = 400
        except ValidationError as exc:
            error = ' '.join(exc.messages)
            status = 400
        else:
            record_functional_attributes(
                event_type='import',
                outcome='success',
                role=request.membership.role,
            )
            return redirect('import-home')
        record_functional_attributes(
            event_type='import',
            outcome='failure',
            role=request.membership.role,
        )
    return render(
        request,
        'tracker/import_rollback.html',
        _rollback_context(request, batch, edited, error=error),
        status=status,
    )


@require_GET
def import_file(request, batch_id):
    denied, _baby_obj = _import_or_deny(request)
    if denied:
        return denied
    batch = _import_batch(request, batch_id)
    if batch is None:
        raise Http404()
    payload = stored_bytes(batch)
    if payload is None:
        raise Http404()
    filename = _safe_csv_filename(batch.original_name)
    response = HttpResponse(payload, content_type='text/csv')
    response['Content-Disposition'] = content_disposition_header(
        True,
        filename,
    )
    response['Cache-Control'] = 'no-store'
    return response


@require_safe
def manifest(request):
    return JsonResponse(
        manifest_payload(),
        content_type='application/manifest+json',
    )


@require_safe
def service_worker(request):
    response = HttpResponse(
        service_worker_script(),
        content_type='application/javascript',
    )
    response['Service-Worker-Allowed'] = '/'
    response['Cache-Control'] = 'no-cache'
    return response
