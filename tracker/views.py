"""Server-rendered pages. Authorization is checked again in each view."""

from __future__ import annotations

from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from config.telemetry import record_functional_attributes
from tracker.access import (
    accept_invitation,
    bind_session,
    clear_login_failures,
    create_invitation,
    drop_tracked_session,
    invitation_from_token,
    lockout_status,
    record_login_failure,
    revoke_other_sessions,
    sign_out_everywhere,
    update_membership,
)
from tracker.extra_models import Membership, Role, TrackedSession
from tracker.policy import can_admin


def _require(request):
    if not request.user.is_authenticated:
        if request.headers.get('HX-Request'):
            response = HttpResponse(status=401)
            response['HX-Redirect'] = reverse('login')
            return response
        nxt = request.get_full_path()
        return redirect(f'/login/?next={nxt}')
    if request.membership is None:
        return HttpResponseForbidden('You cannot do that.')
    return None


def _safe_next(value: str | None) -> str:
    if not value or not value.startswith('/') or value.startswith('//'):
        return reverse('home')
    return value


def home(request):
    # The site root stays a 200 for anonymous requests. Signed-in members
    # see the household they belong to. Care logging arrives in a later change.
    return render(request, 'tracker/home.html')


def healthz(request):
    return HttpResponse('ok', content_type='text/plain')


@require_http_methods(['GET', 'POST'])
def login_view(request):
    if request.user.is_authenticated and request.membership is not None:
        return redirect('home')
    error = ''
    status = 200
    if request.method == 'POST':
        username = (request.POST.get('username') or '').strip()
        password = request.POST.get('password') or ''
        if lockout_status(username):
            error = 'Too many attempts. Try again later.'
            status = 429
        else:
            user = authenticate(request, username=username, password=password)
            if user is None:
                record_login_failure(username)
                error = 'Those credentials were not accepted.'
                status = 400
            else:
                membership = (
                    Membership.objects.filter(user=user, is_active=True)
                    .select_related('household')
                    .first()
                )
                if membership is None:
                    error = 'This account is deactivated.'
                    status = 403
                else:
                    login(request, user)
                    bind_session(request, user, membership)
                    clear_login_failures(username)
                    record_functional_attributes(
                        event_type='account',
                        outcome='success',
                        role=membership.role,
                    )
                    return redirect(_safe_next(request.POST.get('next')))
        record_functional_attributes(event_type='account', outcome='failure')
    return render(
        request,
        'tracker/login.html',
        {
            'error': error,
            'next': _safe_next(request.GET.get('next') or request.POST.get('next')),
        },
        status=status,
    )


@require_POST
def logout_view(request):
    session_key = request.session.session_key
    logout(request)
    drop_tracked_session(session_key)
    return redirect('login')


def signup_closed(_request):
    raise Http404()


@require_http_methods(['GET', 'POST'])
def accept_invite(request, token):
    invitation = invitation_from_token(token)
    problem = ''
    if invitation is None:
        problem = 'This invitation link is not valid.'
    elif invitation.accepted_at is not None:
        problem = 'This invitation was already used.'
    elif invitation.expires_at <= timezone.now():
        problem = 'This invitation has expired.'
    if request.method == 'POST' and not problem:
        password = request.POST.get('new_password1') or ''
        confirm = request.POST.get('new_password2') or ''
        if password != confirm:
            problem = 'The two passwords did not match.'
        else:
            try:
                validate_password(password)
                user, membership = accept_invitation(token=token, password=password)
            except ValidationError as exc:
                problem = ' '.join(exc.messages)
            else:
                login(request, user)
                bind_session(request, user, membership)
                record_functional_attributes(
                    event_type='invite',
                    outcome='success',
                    role=membership.role,
                )
                return redirect('home')
    elif request.method == 'POST':
        record_functional_attributes(event_type='invite', outcome='failure')
    return render(
        request,
        'tracker/invite.html',
        {'problem': problem, 'invitation': invitation, 'token': token},
    )


@require_http_methods(['GET', 'POST'])
def password_change(request):
    denied = _require(request)
    if denied:
        return denied
    form = PasswordChangeForm(user=request.user, data=request.POST or None)
    if request.method == 'POST' and form.is_valid():
        user = form.save()
        update_session_auth_hash(request, user)
        bind_session(request, user, request.membership)
        return redirect('home')
    return render(request, 'tracker/password.html', {'form': form})


@require_GET
def session_list(request):
    denied = _require(request)
    if denied:
        return denied
    rows = TrackedSession.objects.filter(user=request.user).order_by('-created_at')
    return render(
        request,
        'tracker/sessions.html',
        {'rows': rows, 'current': request.session.session_key},
    )


@require_POST
def revoke_other_sessions_view(request):
    denied = _require(request)
    if denied:
        return denied
    revoke_other_sessions(
        request.user,
        keep_session_key=request.session.session_key,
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
    invite_link = ''
    error = ''
    if request.method == 'POST' and request.POST.get('form') == 'invite':
        try:
            _invitation, token = create_invitation(
                actor=request.user,
                household=request.household,
                email=request.POST.get('email') or '',
                role=request.POST.get('role') or '',
            )
        except ValidationError as exc:
            error = ' '.join(exc.messages)
        else:
            invite_link = request.build_absolute_uri(
                reverse('accept-invite', args=[token])
            )
            record_functional_attributes(event_type='invite', outcome='success')
    if request.method == 'POST' and request.POST.get('form') == 'timezone':
        zone_name = (request.POST.get('timezone') or '').strip()
        request.household.timezone = zone_name
        try:
            request.household.save(
                actor=request.user,
                expected_version=request.household.version,
            )
        except ValidationError as exc:
            error = ' '.join(exc.messages)
    members = (
        Membership.objects.filter(household=request.household)
        .select_related('user')
        .order_by('created_at')
    )
    return render(
        request,
        'tracker/portal.html',
        {
            'members': members,
            'invite_link': invite_link,
            'error': error,
            'roles': Role.choices,
        },
    )


@require_POST
def portal_member(request, membership_id):
    denied = _require(request)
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
            {
                'members': Membership.objects.filter(household=request.household),
                'error': ' '.join(exc.messages),
                'roles': Role.choices,
                'invite_link': '',
            },
            status=400,
        )
    if request.user.pk == membership.user_id and action == 'sign-out':
        return redirect('login')
    return redirect('portal')
