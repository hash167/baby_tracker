"""Server-rendered pages. Authorization is checked again in each view."""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseForbidden,
    JsonResponse,
)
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
from tracker.activity import SUMMARY_LABELS, activity_board, sheet, summary_range
from tracker.bottles import create_bottle, last_bottle_ml
from tracker.bottles import log_save_failure as log_bottle_failure
from tracker.clock import ensure_aware
from tracker.diapers import (
    COLORS,
    TEXTURES,
    create_diaper,
    flags_for,
    log_save_failure,
    normalize_color,
    normalize_texture,
    type_from_flags,
    update_diaper,
)
from tracker.exceptions import DeletedRecord, VersionConflict
from tracker.exporting import csv_for_household, export_filename, json_for_household
from tracker.extra_models import ImportBatch, Membership, Role
from tracker.feed_sheets import (
    press_side,
    save_bottle_sheet,
    save_breast,
    save_combo,
    save_solids,
)
from tracker.feeds import (
    apply_timer,
    create_manual_feed,
    current_side,
    display_totals,
    log_timer_failure,
    open_feed,
    update_feed_totals,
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
    ARCHIVED_KINDS,
    can_admin,
    can_create,
    can_delete_event,
    can_edit_event,
    can_import,
    can_restore_event,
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
from tracker.quicklog import create_pump
from tracker.quicklog import log_save_failure as log_quick_failure
from tracker.sleeps import open_sleep, save_sleep, start_sleep, stop_sleep
from tracker.summary import (
    HISTORY_FILTER_LABELS,
    HISTORY_PAGE_SIZE,
    PAGED_RANGES,
    RANGE_LABELS,
    RANGE_LINKS,
    change_marker,
    day_feed_totals,
    diaper_counts,
    events_in_range,
    events_on_day,
    history_kinds,
    last_side_used,
    latest_diaper,
    latest_feed,
    slice_history,
    summarize_history,
    time_since,
)
from tracker.trends import TREND_LENGTHS, build_trends, empty_trends, trend_length


def _log_saved(request, event, replay, label):
    from tracker.activity import when_span, when_stamp

    if event is not None and event.kind == Event.Kind.FEED and event.feed_ended_at:
        when = when_span(event.occurred_at, event.feed_ended_at)
    elif event is not None:
        when = when_stamp(event.occurred_at)
    else:
        when = ''
    response = render(
        request,
        'tracker/save_result.html',
        {
            'saved': True,
            'event': event,
            'replay': replay,
            'label': label,
            'when': when,
        },
    )
    response['HX-Trigger'] = 'refresh-timeline'
    return response


def _role(request) -> str:
    membership = getattr(request, 'membership', None)
    if membership is None:
        return 'anonymous'
    return membership.role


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


def _baby(request):
    babies = list(request.household.babies.all())
    if not babies:
        return None
    selected = request.session.get('baby_id')
    for baby in babies:
        if str(baby.pk) == str(selected):
            return baby
    request.session['baby_id'] = str(babies[0].pk)
    return babies[0]


def _event_for(request, event_id, *, allow_deleted=False):
    manager = Event.all_objects if allow_deleted else Event.objects
    event = manager.filter(pk=event_id, household=request.household).first()
    if event is None:
        raise Http404()
    return event


def _parse_when(request):
    raw = (request.POST.get('occurred_at') or '').strip()
    zone = ZoneInfo(request.household.timezone)
    if not raw:
        return timezone.now()
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError({'occurred_at': 'Enter a valid time.'}) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    return ensure_aware(parsed, 'occurred_at')


def _minutes_to_seconds(raw, field):
    text = (raw or '').strip()
    if text == '':
        return None
    try:
        minutes = float(text)
    except ValueError as exc:
        raise ValidationError({field: 'Enter a number of minutes.'}) from exc
    return int(round(minutes * 60))


def _posted_side_seconds(request, side):
    """Minutes plus optional seconds from the breastfeed clock."""
    minutes_raw = request.POST.get(f'{side}_minutes')
    seconds_key = f'{side}_seconds'
    if request.POST.get('clock_edited') != '1':
        return None
    if seconds_key not in request.POST:
        return _minutes_to_seconds(minutes_raw, f'{side}_minutes')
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
    return int(round(minutes * 60 + seconds))


def _clock_number(text, field):
    try:
        return float(text)
    except ValueError as exc:
        raise ValidationError({field: 'Enter a number.'}) from exc


def _activity_context(request):
    baby = _baby(request)
    board = activity_board(baby) if baby is not None else None
    return {
        'board': board,
        'baby': baby,
        'babies': list(request.household.babies.all()),
        'marker': change_marker(baby) if baby else '0',
    }


def home(request):
    if not (request.user.is_authenticated and request.membership is not None):
        return redirect('login')
    context = _activity_context(request)
    if context['board'] is None:
        return render(request, 'tracker/activity.html', context)
    context.update(context['board'])
    return render(request, 'tracker/activity.html', context)


@require_GET
def activity_partial(request):
    denied = _require(request)
    if denied:
        return denied
    context = _activity_context(request)
    if context['board'] is not None:
        context.update(context['board'])
    return render(request, 'tracker/activity_cards.html', context)


@require_GET
def activity_summary(request):
    denied = _require(request)
    if denied:
        return denied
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


@require_GET
def guides(request):
    denied = _require(request)
    if denied:
        return denied
    return render(request, 'tracker/guides.html')


def healthz(request):
    return HttpResponse('ok', content_type='text/plain')


def readyz(request):
    from tracker.health import readyz as probe

    return probe(request)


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


def _day_from(request, day_text=None):
    if day_text:
        try:
            return date.fromisoformat(day_text)
        except ValueError as exc:
            raise Http404() from exc
    zone = ZoneInfo(request.household.timezone)
    return timezone.now().astimezone(zone).date()


def _range_key(request) -> str:
    key = request.GET.get('range') or '24h'
    if key not in RANGE_LABELS:
        return '24h'
    return key


def _history_kind(request) -> str:
    raw = (request.GET.get('kind') or '').strip().lower()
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


def _range_context(request, key):
    baby = _baby(request)
    now = timezone.now()
    kind = _history_kind(request)
    rows = (
        events_in_range(baby, key, now=now, kinds=history_kinds(kind))
        if baby
        else Event.objects.none()
    )
    limit = HISTORY_PAGE_SIZE if key in PAGED_RANGES else None
    events, next_before = slice_history(
        rows, before_pk=_before_pk(request), limit=limit
    )
    summary = (
        summarize_history(rows)
        if request.GET.get('more') != '1'
        else {
            'diapers': {'total': 0, 'wet': 0, 'dirty': 0, 'both': 0, 'dry': 0},
            'feeds': {'total': 0, 'left': 0, 'right': 0, 'duration': 0},
            'bottles': {'total': 0, 'volume_ml': None},
            'pumps': {'total': 0, 'volume_ml': None},
            'other': [],
        }
    )
    active = open_feed(baby) if baby else None
    last_diaper = latest_diaper(baby) if baby else None
    last_feed = latest_feed(baby) if baby else None
    return {
        'range_mode': True,
        'range_key': key,
        'kind': kind,
        'kind_label': HISTORY_FILTER_LABELS.get(kind, ''),
        'kind_choices': (
            ('', 'All'),
            ('feed', 'Feed'),
            ('pump', 'Pump'),
            ('diaper', 'Diaper'),
            ('sleep', 'Sleep'),
        ),
        'next_before': next_before,
        'more_rows': request.GET.get('more') == '1',
        'range_label': RANGE_LABELS[key],
        'range_choices': RANGE_LINKS,
        'baby': baby,
        'babies': list(request.household.babies.all()),
        'events': events,
        'summary': summary,
        'active_feed': active,
        'active_side': current_side(active) if active else '',
        'last_side': last_side_used(baby) if baby else '',
        'since_diaper': time_since(last_diaper.occurred_at, now=now)
        if last_diaper
        else None,
        'since_feed_start': time_since(last_feed.occurred_at, now=now)
        if last_feed
        else None,
        'since_feed_end': (
            time_since(last_feed.feed_ended_at, now=now)
            if last_feed and last_feed.feed_ended_at
            else None
        ),
        'marker': change_marker(baby) if baby else '0',
    }


def _timeline_context(request, day):
    baby = _baby(request)
    kind = request.GET.get('type') or ''
    if kind not in ('', Event.Kind.DIAPER, Event.Kind.FEED):
        kind = ''
    events = []
    if baby is not None:
        events = list(events_on_day(baby, day, kind=kind or None))
    today = timezone.now().astimezone(ZoneInfo(request.household.timezone)).date()
    today_events = list(events_on_day(baby, today)) if baby else []
    left, right, feed_count = day_feed_totals(today_events)
    active = open_feed(baby) if baby else None
    last_diaper = latest_diaper(baby) if baby else None
    last_feed = latest_feed(baby) if baby else None
    return {
        'baby': baby,
        'babies': list(request.household.babies.all()),
        'day': day,
        'previous_day': day - timedelta(days=1),
        'next_day': day + timedelta(days=1),
        'kind': kind,
        'events': events,
        'diaper_counts': diaper_counts(events),
        'today_left': left,
        'today_right': right,
        'today_feed_count': feed_count,
        'active_feed': active,
        'active_side': current_side(active) if active else '',
        'last_side': last_side_used(baby) if baby else '',
        'since_diaper': time_since(last_diaper.occurred_at) if last_diaper else None,
        'since_feed_start': time_since(last_feed.occurred_at) if last_feed else None,
        'since_feed_end': (
            time_since(last_feed.feed_ended_at)
            if last_feed and last_feed.feed_ended_at
            else None
        ),
        'marker': change_marker(baby) if baby else '0',
    }


def _trends_context(request):
    days = trend_length(request.GET.get('days'))
    baby = _baby(request)
    if baby is None:
        report = empty_trends(request.household, days)
    else:
        report = build_trends(baby, days)
    report['lengths'] = TREND_LENGTHS
    return report


@require_GET
def trends(request):
    denied = _require(request)
    if denied:
        return denied
    return render(request, 'tracker/trends.html', _trends_context(request))


@require_GET
def trends_partial(request):
    denied = _require(request)
    if denied:
        return denied
    return render(request, 'tracker/trends_panel.html', _trends_context(request))


@require_GET
def timeline(request, day=None):
    denied = _require(request)
    if denied:
        return denied
    if day is None:
        return render(
            request,
            'tracker/timeline.html',
            _range_context(request, _range_key(request)),
        )
    try:
        selected = _day_from(request, day)
    except Http404:
        raise
    context = _timeline_context(request, selected)
    context['range_mode'] = False
    return render(request, 'tracker/timeline.html', context)


@require_GET
def timeline_partial(request):
    denied = _require(request)
    if denied:
        return denied
    day_text = request.GET.get('day')
    if not day_text:
        context = _range_context(request, _range_key(request))
        if request.GET.get('more') == '1':
            return render(request, 'tracker/history_more.html', context)
        return render(request, 'tracker/range_panel.html', context)
    try:
        selected = _day_from(request, day_text)
    except Http404:
        selected = _day_from(request, None)
    context = _timeline_context(request, selected)
    return render(request, 'tracker/timeline_partial.html', context)


@require_GET
def timeline_marker(request):
    denied = _require(request)
    if denied:
        return denied
    baby = _baby(request)
    marker = change_marker(baby) if baby else '0'
    if request.headers.get('If-None-Match') == marker:
        response = HttpResponse(status=304)
        response['ETag'] = marker
        response['Cache-Control'] = 'no-store'
        return response
    response = JsonResponse({'marker': marker})
    response['ETag'] = marker
    response['Cache-Control'] = 'no-store'
    return response


@require_POST
def select_baby(request):
    denied = _require(request)
    if denied:
        return denied
    baby_id = request.POST.get('baby_id')
    if request.household.babies.filter(pk=baby_id).exists():
        request.session['baby_id'] = baby_id
    return redirect('timeline')


@require_POST
def bottle_create(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_create(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    baby = _baby(request)
    if baby is None:
        return HttpResponseForbidden('You cannot do that.')
    record_functional_attributes(event_type='bottle', role=_role(request))
    try:
        _event, replay = create_bottle(
            actor=request.user,
            baby=baby,
            bottle_type=request.POST.get('bottle_type') or '',
            volume=request.POST.get('volume') or '',
            unit=request.POST.get('unit') or '',
            occurred_at=_parse_when(request),
            idempotency_key=request.POST.get('idempotency_key') or '',
        )
    except ValidationError as exc:
        record_functional_attributes(event_type='bottle', outcome='failure')
        return render(
            request,
            'tracker/save_result.html',
            {'error': ' '.join(exc.messages), 'saved': False},
            status=400,
        )
    except Exception:
        log_bottle_failure()
        record_functional_attributes(event_type='bottle', outcome='save_failed')
        return render(
            request,
            'tracker/save_result.html',
            {'saved': False},
            status=500,
        )
    record_functional_attributes(event_type='bottle', outcome='success')
    kind = {
        'breast_milk': 'Breast milk bottle',
        'formula': 'Formula bottle',
        'mixed': 'Mixed bottle',
    }.get(request.POST.get('bottle_type') or '', 'Bottle')
    return _log_saved(request, _event, replay, kind)


@require_POST
def pump_create(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_create(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    baby = _baby(request)
    if baby is None:
        return HttpResponseForbidden('You cannot do that.')
    record_functional_attributes(event_type='pump', role=_role(request))
    try:
        _event, replay = create_pump(
            actor=request.user,
            baby=baby,
            volume=request.POST.get('volume') or '',
            occurred_at=_parse_when(request),
            idempotency_key=request.POST.get('idempotency_key') or '',
        )
    except ValidationError as exc:
        record_functional_attributes(event_type='pump', outcome='failure')
        return render(
            request,
            'tracker/save_result.html',
            {'error': ' '.join(exc.messages), 'saved': False},
            status=400,
        )
    except Exception:
        log_quick_failure('pump')
        record_functional_attributes(event_type='pump', outcome='save_failed')
        return render(request, 'tracker/save_result.html', {'saved': False}, status=500)
    record_functional_attributes(event_type='pump', outcome='success')
    return _log_saved(request, _event, replay, 'Pump')


def _local_input(instant):
    if instant is None:
        return ''
    return timezone.localtime(instant).strftime('%Y-%m-%dT%H:%M')


def _edit_context(event, **extra):
    context = {'event': event, **extra}
    if event.kind == Event.Kind.SLEEP:
        from tracker.activity import _sleep_end

        end = None if event.sleep_active else _sleep_end(event)
        context['sleep_end_value'] = _local_input(end)
    return context


def _parse_optional_when(request, name):
    raw = (request.POST.get(name) or '').strip()
    if not raw:
        return None
    zone = ZoneInfo(request.household.timezone)
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError({name: 'Enter a valid time.'}) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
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


def _sleep_days(today, extra=None):
    dates = [today - timedelta(days=offset) for offset in range(14, -1, -1)]
    if extra is not None and extra not in dates:
        dates.append(extra)
        dates.sort()
    days = []
    for day in dates:
        if day == today:
            label = 'Today'
        else:
            label = f'{day.strftime("%a %b")} {day.day}'
        days.append({'value': day.isoformat(), 'label': label})
    return days


def _sleep_sheet_context(request, *, event=None, error=''):
    from tracker.activity import when_stamp

    baby = _baby(request)
    now = timezone.now()
    zone = ZoneInfo(request.household.timezone)
    local_now = now.astimezone(zone)
    if event is None and baby is not None:
        event = open_sleep(baby)
    start_at = event.occurred_at if event is not None else now
    end_at = None
    if event is not None and not event.sleep_active:
        from tracker.activity import _sleep_end

        end_at = _sleep_end(event)
    running = bool(event and event.sleep_active)
    editable = event is None or can_edit_event(request.membership, event)
    return {
        'event': event,
        'error': error,
        'running': running,
        'editable': editable,
        'zone': request.household.timezone,
        'server_now': now.isoformat(),
        'start_iso': start_at.isoformat() if running or end_at else '',
        'end_iso': end_at.isoformat() if end_at else '',
        'start': _clock_parts(start_at, zone),
        'end': _clock_parts(end_at, zone) if end_at else None,
        'start_label': when_stamp(start_at, now=now),
        'end_label': when_stamp(end_at, now=now) if end_at else '',
        'notes': event.notes if event is not None else '',
        'days': _sleep_days(local_now.date(), start_at.astimezone(zone).date()),
        'hours': [str(hour) for hour in range(1, 13)],
        'minutes': [f'{minute:02d}' for minute in range(60)],
        'ampm': ('AM', 'PM'),
        'act_url': reverse('sleep-act'),
    }


@require_GET
def sleep_sheet(request):
    denied = _require(request)
    if denied:
        return denied
    event = None
    raw = (request.GET.get('event') or '').strip()
    if raw:
        event = _event_for(request, raw)
        if event.kind != Event.Kind.SLEEP or event.deleted_at is not None:
            raise Http404()
    return render(
        request,
        'tracker/sleep_sheet.html',
        _sleep_sheet_context(request, event=event),
    )


@require_POST
def sleep_act(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_create(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    baby = _baby(request)
    if baby is None:
        return HttpResponseForbidden('You cannot do that.')
    action = (request.POST.get('action') or '').strip()
    record_functional_attributes(event_type='sleep', role=_role(request))
    try:
        event_id = (request.POST.get('event_id') or '').strip() or None
        version_raw = (request.POST.get('version') or '').strip()
        expected = int(version_raw) if version_raw else None
        if action == 'start':
            event, replay = start_sleep(
                actor=request.user,
                baby=baby,
                occurred_at=_parse_when(request),
                idempotency_key=request.POST.get('idempotency_key') or '',
            )
        elif action == 'stop':
            event = open_sleep(baby)
            if event is not None and not can_edit_event(request.membership, event):
                return HttpResponseForbidden('You cannot do that.')
            event, replay = stop_sleep(
                actor=request.user,
                baby=baby,
                idempotency_key=request.POST.get('idempotency_key') or '',
                expected_version=expected,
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
                error='This entry changed. Reload and try again.',
            ),
            status=409,
        )
    except ValidationError as exc:
        record_functional_attributes(event_type='sleep', outcome='failure')
        return render(
            request,
            'tracker/sleep_sheet.html',
            _sleep_sheet_context(request, error=' '.join(exc.messages)),
            status=400,
        )
    except Exception:
        log_quick_failure('sleep')
        record_functional_attributes(event_type='sleep', outcome='save_failed')
        return render(
            request,
            'tracker/sleep_sheet.html',
            _sleep_sheet_context(request, error='Not saved'),
            status=500,
        )
    record_functional_attributes(event_type='sleep', outcome='success')
    if action == 'save':
        response = _log_saved(request, event, replay, 'Sleep')
        response['HX-Retarget'] = '#log-toast'
        response['HX-Reswap'] = 'innerHTML'
        response['HX-Trigger'] = '{"refresh-timeline": true, "close-sleep": true}'
        return response
    return render(
        request,
        'tracker/sleep_sheet.html',
        _sleep_sheet_context(request, event=event),
    )


def _sheet_event(request, baby, kind):
    raw = (request.POST.get('event_id') or request.GET.get('event') or '').strip()
    if not raw or baby is None:
        return None
    event = _event_for(request, raw)
    if event.kind != kind or event.deleted_at is not None:
        raise Http404()
    return event


def _posted_flag(request, name) -> bool:
    return request.POST.get(name) in ('1', 'on', 'true')


def _posts_diaper_detail(request) -> bool:
    return any(name in request.POST for name in ('texture', 'color', 'blowout', 'rash'))


def _posted_diaper_type(request) -> str:
    if any(name in request.POST for name in ('wet', 'dirty', 'dry')):
        return type_from_flags(
            wet=request.POST.get('wet') == '1',
            dirty=request.POST.get('dirty') == '1',
            dry=request.POST.get('dry') == '1',
        )
    return request.POST.get('diaper_type') or ''


def _posted_duration(request):
    hours = (request.POST.get('total_hours') or '').strip()
    minutes = (request.POST.get('total_minutes') or '').strip()
    if hours == '' and minutes == '':
        return None
    try:
        hour_count = int(hours or '0')
        minute_count = int(minutes or '0')
    except ValueError as exc:
        raise ValidationError(
            {'total_minutes': 'Enter hours and minutes as whole numbers.'}
        ) from exc
    if hour_count < 0 or minute_count < 0:
        raise ValidationError({'total_minutes': 'Duration cannot be negative.'})
    return hour_count * 3600 + minute_count * 60


def _amount_text(value) -> str:
    if value in (None, ''):
        return ''
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return str(number)


def _pump_sheet_context(request, event=None, error='', mode=None):
    now = timezone.now()
    archive = (event.archive or {}) if event is not None else {}
    if mode not in ('sides', 'total'):
        mode = archive.get('mode') or 'sides'
    if mode not in ('sides', 'total'):
        mode = 'sides'
    left = right = total = 0
    running = ''
    if event is not None:
        left, right, total, running = pump_elapsed(event, now=now)
        seconds = shown_duration(event, now=now)
    else:
        seconds = 0
    hours, remainder = divmod(int(seconds), 3600)
    minutes = remainder // 60
    start_at = event.occurred_at if event is not None else now
    context = _picker_bits(request, start_at)
    volume = archive.get('volume_ml')
    context.update(
        {
            'event': event,
            'error': error,
            'mode': mode,
            'show_timer': event is None or event.feed_state in ('active', 'paused'),
            'running': running,
            'left_seconds': left,
            'right_seconds': right,
            'total_seconds': total,
            'duration_hours': hours,
            'duration_minutes': minutes,
            'left_ml': _amount_text(archive.get('left_ml')),
            'right_ml': _amount_text(archive.get('right_ml')),
            'total_ml': _amount_text(volume if mode == 'total' else None),
            'volume_label': '—'
            if volume in (None, '')
            else f'{_amount_text(volume)} mL',
            'notes': event.notes if event is not None else '',
            'act_url': reverse('pump-sheet'),
        }
    )
    return context


def _diaper_sheet_context(request, event=None, error=''):
    now = timezone.now()
    flags = (
        flags_for(event.diaper_type)
        if event is not None
        else {
            'wet': False,
            'dirty': False,
            'dry': False,
        }
    )
    archive = (event.archive or {}) if event is not None else {}
    when = event.occurred_at if event is not None else now
    return {
        'event': event,
        'error': error,
        'wet': flags['wet'],
        'dirty': flags['dirty'],
        'dry': flags['dry'],
        'texture': normalize_texture(archive.get('dirty_texture') or ''),
        'color': normalize_color(archive.get('dirty_color') or ''),
        'blowout': bool(archive.get('blowout')),
        'rash': bool(archive.get('rash')),
        'notes': event.notes if event is not None else '',
        'when_value': _local_input(when),
        'textures': TEXTURES,
        'colors': COLORS,
    }


@require_http_methods(['GET', 'POST'])
def pump_sheet(request):
    denied = _require(request)
    if denied:
        return denied
    if request.method == 'POST' and not can_create(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    baby = _baby(request)
    if baby is None:
        return HttpResponseForbidden('You cannot do that.')
    event = _sheet_event(request, baby, Event.Kind.PUMP)
    if request.method == 'GET':
        if event is None:
            event = open_pump(baby)
        return render(
            request,
            'tracker/pump_sheet.html',
            _pump_sheet_context(request, event),
        )
    action = (request.POST.get('action') or 'save').strip()
    record_functional_attributes(event_type='pump', role=_role(request))
    mode = (request.POST.get('mode') or 'sides').strip()
    try:
        version_raw = (request.POST.get('version') or '').strip()
        expected = int(version_raw) if version_raw else None
        key = request.POST.get('idempotency_key') or ''
        raw_id = (request.POST.get('event_id') or '').strip()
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
                _pump_sheet_context(request, event, mode=mode),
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
                event_id=raw_id or None,
                expected_version=expected,
            )
            response = _log_saved(request, event, replay, 'Pump')
            response['HX-Retarget'] = '#log-toast'
            response['HX-Reswap'] = 'innerHTML'
            response['HX-Trigger'] = '{"refresh-timeline": true, "close-pump": true}'
            record_functional_attributes(event_type='pump', outcome='success')
            return response
        else:
            raise ValidationError({'action': 'Unknown pump action.'})
    except VersionConflict:
        record_functional_attributes(event_type='pump', outcome='conflict')
        return render(
            request,
            'tracker/pump_sheet.html',
            _pump_sheet_context(
                request,
                event,
                error='This entry changed. Reload and try again.',
            ),
            status=409,
        )
    except ValidationError as exc:
        record_functional_attributes(event_type='pump', outcome='failure')
        return render(
            request,
            'tracker/pump_sheet.html',
            _pump_sheet_context(request, event, error=' '.join(exc.messages)),
            status=400,
        )
    except Exception:
        log_pump_failure()
        record_functional_attributes(event_type='pump', outcome='save_failed')
        return render(
            request,
            'tracker/pump_sheet.html',
            _pump_sheet_context(request, event, error='Not saved'),
            status=500,
        )
    record_functional_attributes(event_type='pump', outcome='success')
    return render(
        request,
        'tracker/pump_sheet.html',
        _pump_sheet_context(request, event),
    )


@require_GET
def diaper_sheet(request):
    denied = _require(request)
    if denied:
        return denied
    baby = _baby(request)
    event = _sheet_event(request, baby, Event.Kind.DIAPER) if baby else None
    return render(
        request,
        'tracker/diaper_sheet.html',
        _diaper_sheet_context(request, event),
    )


@require_POST
def diaper_create(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_create(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    baby = _baby(request)
    if baby is None:
        return HttpResponseForbidden('You cannot do that.')
    record_functional_attributes(
        event_type='diaper',
        role=_role(request),
    )
    sheet = request.POST.get('sheet') == '1'
    raw_id = (request.POST.get('event_id') or '').strip()
    try:
        version_raw = (request.POST.get('version') or '').strip()
        expected = int(version_raw) if version_raw else None
        detail = _posts_diaper_detail(request)
        if raw_id:
            event = _event_for(request, raw_id)
            if event.kind != Event.Kind.DIAPER:
                raise Http404()
            if not can_edit_event(request.membership, event):
                return HttpResponseForbidden('You cannot do that.')
            event = update_diaper(
                actor=request.user,
                event=event,
                diaper_type=_posted_diaper_type(request),
                occurred_at=_parse_when(request),
                notes=request.POST.get('notes') or '',
                expected_version=expected if expected is not None else event.version,
                texture=request.POST.get('texture') or '',
                color=request.POST.get('color') or '',
                blowout=_posted_flag(request, 'blowout'),
                rash=_posted_flag(request, 'rash'),
                replace_detail=detail or sheet,
            )
            replay = False
        else:
            event, replay = create_diaper(
                actor=request.user,
                baby=baby,
                diaper_type=_posted_diaper_type(request),
                occurred_at=_parse_when(request),
                notes=request.POST.get('notes') or '',
                idempotency_key=request.POST.get('idempotency_key') or '',
                texture=request.POST.get('texture') or '',
                color=request.POST.get('color') or '',
                blowout=_posted_flag(request, 'blowout'),
                rash=_posted_flag(request, 'rash'),
            )
    except ValidationError as exc:
        record_functional_attributes(event_type='diaper', outcome='failure')
        if sheet:
            return render(
                request,
                'tracker/diaper_sheet.html',
                _diaper_sheet_context(
                    request,
                    None,
                    error=' '.join(exc.messages),
                ),
                status=400,
            )
        return render(
            request,
            'tracker/save_result.html',
            {'error': ' '.join(exc.messages), 'saved': False},
            status=400,
        )
    except VersionConflict:
        record_functional_attributes(event_type='diaper', outcome='conflict')
        message = 'This entry changed. Reload and try again.'
        if sheet:
            return render(
                request,
                'tracker/diaper_sheet.html',
                _diaper_sheet_context(request, None, error=message),
                status=409,
            )
        return render(
            request,
            'tracker/save_result.html',
            {'error': message, 'saved': False},
            status=409,
        )
    except Exception:
        log_save_failure()
        record_functional_attributes(event_type='diaper', outcome='save_failed')
        return render(
            request,
            'tracker/save_result.html',
            {'error': 'Not saved', 'saved': False},
            status=500,
        )
    record_functional_attributes(
        event_type=event.diaper_type or 'diaper',
        outcome='success',
    )
    from tracker.diapers import DIAPER_LABELS

    label = f'{DIAPER_LABELS.get(event.diaper_type, "Diaper")} diaper'
    response = _log_saved(request, event, replay, label)
    if sheet:
        response['HX-Retarget'] = '#log-toast'
        response['HX-Reswap'] = 'innerHTML'
        response['HX-Trigger'] = '{"refresh-timeline": true, "close-diaper": true}'
    return response


@require_http_methods(['GET', 'POST'])
def event_edit(request, event_id):
    denied = _require(request)
    if denied:
        return denied
    event = _event_for(request, event_id, allow_deleted=True)
    if event.deleted_at is not None:
        raise Http404()
    if not can_edit_event(request.membership, event):
        record_functional_attributes(outcome='failure', role=_role(request))
        return HttpResponseForbidden('You cannot do that.')
    error = ''
    status = 200
    if request.method == 'POST':
        try:
            expected = int(request.POST.get('version') or '0')
        except ValueError:
            expected = -1
        try:
            if event.kind == Event.Kind.FEED:
                update_feed_totals(
                    actor=request.user,
                    event=event,
                    expected_version=expected,
                    left_seconds=_minutes_to_seconds(
                        request.POST.get('left_minutes'),
                        'left_minutes',
                    ),
                    right_seconds=_minutes_to_seconds(
                        request.POST.get('right_minutes'),
                        'right_minutes',
                    ),
                    notes=request.POST.get('notes') or '',
                    occurred_at=_parse_when(request),
                )
            elif event.kind == Event.Kind.SLEEP:
                from tracker.sleeps import save_sleep

                save_sleep(
                    actor=request.user,
                    baby=event.baby,
                    occurred_at=_parse_when(request),
                    ended_at=_parse_optional_when(request, 'ended_at'),
                    notes=request.POST.get('notes') or '',
                    idempotency_key=request.POST.get('idempotency_key')
                    or f'edit-{event.pk}-{expected}',
                    expected_version=expected,
                    event_id=event.pk,
                )
            elif event.kind == Event.Kind.DIAPER:
                update_diaper(
                    actor=request.user,
                    event=event,
                    diaper_type=_posted_diaper_type(request),
                    occurred_at=_parse_when(request),
                    notes=request.POST.get('notes') or '',
                    expected_version=expected,
                    texture=request.POST.get('texture') or '',
                    color=request.POST.get('color') or '',
                    blowout=_posted_flag(request, 'blowout'),
                    rash=_posted_flag(request, 'rash'),
                    replace_detail=_posts_diaper_detail(request),
                )
            else:
                event.notes = request.POST.get('notes') or ''
                event.occurred_at = _parse_when(request)
                event.save(actor=request.user, expected_version=expected)
        except VersionConflict:
            event.refresh_from_db()
            record_functional_attributes(outcome='conflict', role=_role(request))
            return render(
                request,
                'tracker/event_form.html',
                _edit_context(event, conflict=True, error=''),
                status=409,
            )
        except (ValidationError, DeletedRecord) as exc:
            event.refresh_from_db()
            error = ' '.join(getattr(exc, 'messages', []) or [str(exc)])
            status = 400
        else:
            record_functional_attributes(outcome='success', role=_role(request))
            return redirect('timeline')
    return render(
        request,
        'tracker/event_form.html',
        _edit_context(event, conflict=False, error=error),
        status=status,
    )


@require_POST
def event_delete(request, event_id):
    denied = _require(request)
    if denied:
        return denied
    event = _event_for(request, event_id)
    if not can_delete_event(request.membership, event):
        return HttpResponseForbidden('You cannot do that.')
    intent = (request.POST.get('intent') or '').strip()
    try:
        expected = int(request.POST.get('version') or event.version)
        with transaction.atomic():
            if intent == 'delete':
                event, wrote = clear_open_timer(
                    event,
                    actor=request.user,
                    expected_version=expected,
                )
                delete_version = event.version if wrote else expected
            else:
                delete_version = expected
            event.delete(actor=request.user, expected_version=delete_version)
    except VersionConflict:
        event.refresh_from_db()
        if request.headers.get('HX-Request'):
            return render(
                request,
                'tracker/save_result.html',
                {'saved': False, 'error': 'This entry changed. Reload and try again.'},
                status=409,
            )
        return render(
            request,
            'tracker/event_form.html',
            _edit_context(event, conflict=True, error=''),
            status=409,
        )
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
        response = render(request, 'tracker/save_result.html', {'undone': True})
        response['HX-Trigger'] = 'refresh-timeline'
        return response
    return redirect('timeline')


@require_POST
def event_restore(request, event_id):
    denied = _require(request)
    if denied:
        return denied
    event = _event_for(request, event_id, allow_deleted=True)
    if not can_restore_event(request.membership, event):
        return HttpResponseForbidden('You cannot do that.')
    try:
        event.restore(actor=request.user, expected_version=event.version)
    except VersionConflict:
        return HttpResponse('This entry changed. Reload and try again.', status=409)
    if request.headers.get('HX-Request'):
        response = render(request, 'tracker/save_result.html', {'restored': True})
        response['HX-Trigger'] = 'refresh-timeline'
        return response
    return redirect('timeline')


@require_GET
def event_history(request, event_id):
    denied = _require(request)
    if denied:
        return denied
    event = _event_for(request, event_id, allow_deleted=True)
    if not can_edit_event(request.membership, event) and not can_admin(
        request.membership
    ):
        if request.membership.role == Role.CAREGIVER and event.created_by_id != (
            request.user.pk
        ):
            return HttpResponseForbidden('You cannot do that.')
    entries = list(event.history().select_related('actor'))
    return render(
        request,
        'tracker/history.html',
        {'event': event, 'entries': entries},
    )


def _feed_payload(session):
    now = timezone.now()
    left, right = display_totals(session, now=now) if session else (0, 0)
    segments = []
    if session is not None:
        for segment in session.segments.order_by('started_at'):
            segments.append(
                {
                    'side': segment.side,
                    'started_at': segment.started_at.isoformat(),
                    'ended_at': (
                        segment.ended_at.isoformat() if segment.ended_at else None
                    ),
                }
            )
    return {
        'server_now': now.isoformat(),
        'state': session.feed_state if session else '',
        'version': session.version if session else 0,
        'session_id': str(session.pk) if session else '',
        'side': current_side(session, now=now) if session else '',
        'left_seconds': left,
        'right_seconds': right,
        'segments': segments,
        'source': session.feed_source if session else '',
    }


def _picker_bits(request, instant):
    from tracker.activity import when_stamp

    now = timezone.now()
    zone = ZoneInfo(request.household.timezone)
    today = now.astimezone(zone).date()
    moment = instant or now
    return {
        'zone': request.household.timezone,
        'server_now': now.isoformat(),
        'start': _clock_parts(moment, zone),
        'start_label': when_stamp(moment, now=now),
        'days': _sleep_days(today, moment.astimezone(zone).date()),
        'hours': [str(hour) for hour in range(1, 13)],
        'minutes': [f'{minute:02d}' for minute in range(60)],
        'ampm': ('AM', 'PM'),
    }


def _feed_sheet_context(request, kind, event=None, error=''):
    baby = _baby(request)
    now = timezone.now()
    session = open_feed(baby) if baby else None
    editing = event if event is not None else None
    if kind == 'breast' and editing is None and session is not None:
        editing = session
    start_at = editing.occurred_at if editing is not None else now
    context = _picker_bits(request, start_at)
    left = right = 0
    running_side = ''
    if editing is not None and editing.kind == Event.Kind.FEED:
        shown_left, shown_right = display_totals(editing, now=now)
        left = int(shown_left or 0)
        right = int(shown_right or 0)
        if editing.feed_state == Event.FeedState.ACTIVE:
            running_side = current_side(editing, now=now)
    last_ml = last_bottle_ml(baby, exclude=getattr(editing, 'pk', None))
    context.update(
        {
            'kind': kind,
            'event': editing if kind != 'menu' else None,
            'error': error,
            'baby': baby,
            'show_timer': kind == 'breast'
            and (editing is None or editing.feed_state in ('active', 'paused')),
            'running_side': running_side,
            'left_seconds': left,
            'right_seconds': right,
            'left_minutes': left // 60,
            'right_minutes': right // 60,
            'left_remainder': left % 60,
            'right_remainder': right % 60,
            'total_minutes': (left + right) // 60,
            'total_remainder': (left + right) % 60,
            'last_side': last_side_used(baby) if baby else '',
            'notes': editing.notes if editing is not None else '',
            'bottle_type': (
                (editing.archive or {}).get('bottle_type') if editing else ''
            )
            or 'breast_milk',
            'amount': '',
            'unit': 'ml',
            'foods': '',
            'reaction': '',
            'last_ml': None if last_ml is None else int(round(last_ml)),
            'act_url': reverse('feed-sheet'),
        }
    )
    if editing is not None and editing.kind == Event.Kind.BOTTLE:
        archive = editing.archive or {}
        volume = archive.get('volume') or {}
        context['bottle_type'] = archive.get('bottle_type') or 'breast_milk'
        context['amount'] = '' if volume.get('amount') is None else volume.get('amount')
        context['unit'] = volume.get('unit') or 'ml'
    if editing is not None and editing.kind == Event.Kind.SOLIDS:
        archive = editing.archive or {}
        context['foods'] = archive.get('foods') or ''
        context['amount'] = archive.get('amount') or ''
        context['reaction'] = archive.get('reaction') or ''
    return context


@require_GET
def feed_menu(request):
    denied = _require(request)
    if denied:
        return denied
    return render(request, 'tracker/feed_menu.html', {})


@require_http_methods(['GET', 'POST'])
def feed_sheet(request):
    denied = _require(request)
    if denied:
        return denied
    if request.method == 'POST' and not can_create(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    baby = _baby(request)
    if baby is None:
        return HttpResponseForbidden('You cannot do that.')
    kind = (request.POST.get('kind') or request.GET.get('kind') or 'breast').strip()
    if kind not in {'breast', 'bottle', 'solids', 'combo'}:
        raise Http404()
    event = None
    raw_id = (request.POST.get('event_id') or request.GET.get('event') or '').strip()
    if raw_id:
        event = _event_for(request, raw_id)
    if request.method == 'GET':
        return render(
            request,
            _feed_template(kind),
            _feed_sheet_context(request, kind, event),
        )
    action = (request.POST.get('action') or 'save').strip()
    record_functional_attributes(event_type='feed', role=_role(request))
    try:
        version_raw = (request.POST.get('version') or '').strip()
        expected = int(version_raw) if version_raw else None
        key = request.POST.get('idempotency_key') or ''
        if action in {'start', 'pause', 'switch', 'resume'}:
            press_side(
                actor=request.user,
                baby=baby,
                side=request.POST.get('side') or '',
                idempotency_key=key,
                expected_version=expected,
            )
            kind = 'breast'
            event = None
        elif kind == 'breast' or action == 'save' and kind == 'breast':
            event, _replay = save_breast(
                actor=request.user,
                baby=baby,
                occurred_at=_parse_when(request),
                left_seconds=_posted_side_seconds(request, 'left'),
                right_seconds=_posted_side_seconds(request, 'right'),
                notes=request.POST.get('notes') or '',
                idempotency_key=key,
                event_id=raw_id or None,
                expected_version=expected,
            )
            return _feed_saved(request, event, 'Breastfeed')
        elif kind == 'bottle':
            event, _replay = save_bottle_sheet(
                actor=request.user,
                baby=baby,
                bottle_type=request.POST.get('bottle_type') or '',
                volume=request.POST.get('volume') or '',
                unit=request.POST.get('unit') or 'ml',
                occurred_at=_parse_when(request),
                notes=request.POST.get('notes') or '',
                idempotency_key=key,
                event_id=raw_id or None,
                expected_version=expected,
            )
            return _feed_saved(request, event, 'Bottle')
        elif kind == 'solids':
            event, _replay = save_solids(
                actor=request.user,
                baby=baby,
                foods=request.POST.get('foods') or '',
                amount=request.POST.get('amount') or '',
                reaction=request.POST.get('reaction') or '',
                occurred_at=_parse_when(request),
                notes=request.POST.get('notes') or '',
                idempotency_key=key,
                event_id=raw_id or None,
                expected_version=expected,
            )
            return _feed_saved(request, event, 'Solids')
        elif kind == 'combo':
            feed, _bottle = save_combo(
                actor=request.user,
                baby=baby,
                occurred_at=_parse_when(request),
                left_seconds=_minutes_to_seconds(
                    request.POST.get('left_minutes'), 'left_minutes'
                ),
                right_seconds=_minutes_to_seconds(
                    request.POST.get('right_minutes'), 'right_minutes'
                ),
                bottle_type=request.POST.get('bottle_type') or 'breast_milk',
                volume=request.POST.get('volume') or '',
                unit=request.POST.get('unit') or 'ml',
                notes=request.POST.get('notes') or '',
                idempotency_key=key,
            )
            return _feed_saved(request, feed, 'Combo feed')
        else:
            raise ValidationError({'action': 'Unknown feed action.'})
    except VersionConflict:
        record_functional_attributes(event_type='feed', outcome='conflict')
        return render(
            request,
            _feed_template(kind),
            _feed_sheet_context(
                request,
                kind,
                event,
                error='This entry changed. Reload and try again.',
            ),
            status=409,
        )
    except ValidationError as exc:
        record_functional_attributes(event_type='feed', outcome='failure')
        return render(
            request,
            _feed_template(kind),
            _feed_sheet_context(request, kind, event, error=' '.join(exc.messages)),
            status=400,
        )
    except Exception:
        log_timer_failure()
        record_functional_attributes(event_type='feed', outcome='save_failed')
        return render(
            request,
            _feed_template(kind),
            _feed_sheet_context(request, kind, event, error='Not saved'),
            status=500,
        )
    record_functional_attributes(event_type='feed', outcome='success')
    return render(
        request,
        _feed_template('breast'),
        _feed_sheet_context(request, 'breast'),
    )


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


def _feed_template(kind):
    return {
        'breast': 'tracker/feed_breast.html',
        'bottle': 'tracker/feed_bottle.html',
        'solids': 'tracker/feed_solids.html',
        'combo': 'tracker/feed_combo.html',
    }.get(kind, 'tracker/feed_breast.html')


def _feed_saved(request, event, label):
    record_functional_attributes(event_type='feed', outcome='success')
    response = _log_saved(request, event, False, label)
    response['HX-Retarget'] = '#log-toast'
    response['HX-Reswap'] = 'innerHTML'
    response['HX-Trigger'] = '{"refresh-timeline": true, "close-feed": true}'
    return response


@require_GET
def feed_page(request):
    denied = _require(request)
    if denied:
        return denied
    baby = _baby(request)
    session = open_feed(baby) if baby else None
    return render(
        request,
        'tracker/feed.html',
        {'baby': baby, 'session': session, 'payload': _feed_payload(session)},
    )


@require_GET
def feed_state(request):
    denied = _require(request)
    if denied:
        return denied
    baby = _baby(request)
    session = open_feed(baby) if baby else None
    response = JsonResponse(_feed_payload(session))
    response['Cache-Control'] = 'no-store'
    return response


@require_POST
def feed_act(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_create(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    baby = _baby(request)
    if baby is None:
        return HttpResponseForbidden('You cannot do that.')
    record_functional_attributes(event_type='feed', role=_role(request))
    try:
        raw_version = request.POST.get('version')
        expected = int(raw_version) if raw_version not in (None, '') else None
        session, replay = apply_timer(
            actor=request.user,
            baby=baby,
            action=request.POST.get('action') or '',
            side=request.POST.get('side') or '',
            idempotency_key=request.POST.get('idempotency_key') or '',
            expected_version=expected,
        )
    except VersionConflict:
        session = open_feed(baby)
        record_functional_attributes(event_type='feed', outcome='conflict')
        response = JsonResponse(_feed_payload(session), status=409)
        response['Cache-Control'] = 'no-store'
        return response
    except ValidationError as exc:
        record_functional_attributes(event_type='feed', outcome='failure')
        return JsonResponse(
            {'error': ' '.join(exc.messages), 'state': _feed_payload(open_feed(baby))},
            status=400,
        )
    except Exception:
        log_timer_failure()
        record_functional_attributes(event_type='feed', outcome='save_failed')
        return JsonResponse(
            {'error': 'Not applied', 'state': _feed_payload(open_feed(baby))},
            status=500,
        )
    record_functional_attributes(event_type='feed', outcome='success')
    payload = _feed_payload(session)
    payload['replay'] = replay
    if request.headers.get('HX-Request'):
        response = render(
            request,
            'tracker/feed_panel.html',
            {'baby': baby, 'session': session, 'payload': payload},
        )
        response['HX-Trigger'] = 'refresh-timeline'
        return response
    return JsonResponse(payload)


@require_http_methods(['GET', 'POST'])
def feed_manual(request):
    denied = _require(request)
    if denied:
        return denied
    if not can_create(request.membership):
        return HttpResponseForbidden('You cannot do that.')
    error = ''
    status = 200
    if request.method == 'POST':
        baby = _baby(request)
        try:
            create_manual_feed(
                actor=request.user,
                baby=baby,
                occurred_at=_parse_when(request),
                left_seconds=_minutes_to_seconds(
                    request.POST.get('left_minutes'),
                    'left_minutes',
                ),
                right_seconds=_minutes_to_seconds(
                    request.POST.get('right_minutes'),
                    'right_minutes',
                ),
                start_side=request.POST.get('start_side') or '',
                end_side=request.POST.get('end_side') or '',
                notes=request.POST.get('notes') or '',
                idempotency_key=request.POST.get('idempotency_key') or '',
            )
        except ValidationError as exc:
            error = ' '.join(exc.messages)
            status = 400
            record_functional_attributes(event_type='feed', outcome='failure')
        else:
            record_functional_attributes(event_type='feed', outcome='success')
            return redirect('timeline')
    return render(
        request,
        'tracker/feed_manual.html',
        {'error': error},
        status=status,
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
        return redirect('timeline')
    return render(request, 'tracker/password.html', {'form': form})


@require_GET
def session_list(request):
    denied = _require(request)
    if denied:
        return denied
    from tracker.extra_models import TrackedSession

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


def _export_response(body: str, content_type: str, filename: str):
    response = HttpResponse(body, content_type=content_type)
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Cache-Control'] = 'no-store'
    return response


@require_GET
def export_csv(request):
    denied = _require(request)
    if denied:
        return denied
    record_functional_attributes(
        event_type='export', outcome='success', role=_role(request)
    )
    household = request.household
    return _export_response(
        csv_for_household(household),
        'text/csv; charset=utf-8',
        export_filename(household, 'csv'),
    )


@require_GET
def export_json(request):
    denied = _require(request)
    if denied:
        return denied
    record_functional_attributes(
        event_type='export', outcome='success', role=_role(request)
    )
    household = request.household
    return _export_response(
        json_for_household(household),
        'application/json',
        export_filename(household, 'json'),
    )


@require_GET
def archive(request):
    denied = _require(request)
    if denied:
        return denied
    baby = _baby(request)
    rows = []
    if baby is not None:
        rows = Event.objects.filter(baby=baby, kind__in=ARCHIVED_KINDS).order_by(
            '-occurred_at'
        )
    return render(request, 'tracker/archive.html', {'rows': rows, 'baby': baby})


def _import_or_deny(request):
    denied = _require(request)
    if denied:
        return denied, None
    if not can_import(request.membership):
        return HttpResponseForbidden('You cannot do that.'), None
    return None, _baby(request)


@require_GET
def import_home(request):
    denied, baby = _import_or_deny(request)
    if denied:
        return denied
    batches = ImportBatch.objects.filter(household=request.household)[:20]
    return render(
        request,
        'tracker/import_home.html',
        {'batches': batches, 'baby': baby},
    )


@require_POST
def import_upload(request):
    denied, baby = _import_or_deny(request)
    if denied:
        return denied
    upload = request.FILES.get('export')
    if upload is None or baby is None:
        return render(
            request,
            'tracker/import_home.html',
            {'error': 'Choose a CSV file.', 'baby': baby, 'batches': []},
            status=400,
        )
    from django.conf import settings

    if upload.size > settings.IMPORT_MAX_BYTES:
        return HttpResponse('That file is too large.', status=400)
    try:
        text = upload.read().decode('utf-8')
    except UnicodeDecodeError:
        record_functional_attributes(event_type='import', outcome='failure')
        return HttpResponse('The file could not be read.', status=400)
    upload.seek(0)
    try:
        batch = stage_upload(
            actor=request.user,
            household=request.household,
            baby=baby,
            uploaded=upload,
            text=text,
        )
    except Exception:
        record_functional_attributes(event_type='import', outcome='save_failed')
        return HttpResponse('Not saved', status=500)
    record_functional_attributes(event_type='import', outcome='success')
    return redirect('import-preview', batch_id=batch.pk)


@require_http_methods(['GET', 'POST'])
def import_preview(request, batch_id):
    denied, _baby_obj = _import_or_deny(request)
    if denied:
        return denied
    batch = ImportBatch.objects.filter(
        pk=batch_id,
        household=request.household,
    ).first()
    if batch is None:
        raise Http404()
    if request.method == 'POST':
        decisions = {}
        name_map = {}
        for key, value in request.POST.items():
            if key.startswith('decision-'):
                decisions[key.removeprefix('decision-')] = value
            elif key.startswith('map-'):
                name_map[key.removeprefix('map-')] = value
        set_decisions(batch, decisions)
        member_ids = {
            str(item.user_id)
            for item in request.household.memberships.filter(is_active=True)
        }
        safe_map = {
            name: (user_id if user_id in member_ids else '')
            for name, user_id in name_map.items()
        }
        set_name_map(batch, safe_map)
        return redirect('import-preview', batch_id=batch.pk)
    members = request.household.memberships.filter(is_active=True).select_related(
        'user'
    )
    names = sorted(
        {
            (row.mapped or {}).get('caregiver_name') or ''
            for row in batch.rows.all()
            if (row.mapped or {}).get('caregiver_name')
        }
    )
    return render(
        request,
        'tracker/import_preview.html',
        {
            'batch': batch,
            'rows': batch.rows.order_by('record_type', 'row_number'),
            'members': members,
            'names': names,
        },
    )


@require_POST
def import_commit(request, batch_id):
    denied, _baby_obj = _import_or_deny(request)
    if denied:
        return denied
    batch = ImportBatch.objects.filter(
        pk=batch_id,
        household=request.household,
    ).first()
    if batch is None:
        raise Http404()
    skip = request.POST.get('skip_errors') == '1'
    try:
        commit_batch(batch, actor=request.user, skip_errors=skip)
    except ValidationError as exc:
        record_functional_attributes(event_type='import', outcome='failure')
        return render(
            request,
            'tracker/import_preview.html',
            {
                'batch': batch,
                'rows': batch.rows.order_by('record_type', 'row_number'),
                'members': request.household.memberships.filter(is_active=True),
                'names': [],
                'error': ' '.join(exc.messages),
            },
            status=400,
        )
    record_functional_attributes(event_type='import', outcome='success')
    return redirect('timeline')


@require_POST
def import_abandon(request, batch_id):
    denied, _baby_obj = _import_or_deny(request)
    if denied:
        return denied
    batch = ImportBatch.objects.filter(
        pk=batch_id,
        household=request.household,
    ).first()
    if batch is None:
        raise Http404()
    abandon(batch, actor=request.user)
    return redirect('import-home')


@require_http_methods(['GET', 'POST'])
def import_rollback(request, batch_id):
    denied, _baby_obj = _import_or_deny(request)
    if denied:
        return denied
    batch = ImportBatch.all_objects.filter(
        pk=batch_id,
        household=request.household,
    ).first()
    if batch is None:
        raise Http404()
    edited = rollback_preview(batch)
    error = ''
    if request.method == 'POST':
        decisions = {
            key.removeprefix('choice-'): request.POST.get(key)
            for key in request.POST
            if key.startswith('choice-')
        }
        try:
            rollback_batch(batch, actor=request.user, decisions=decisions)
        except RollbackNeedsDecision as exc:
            edited = exc.events
            error = 'Choose keep or remove for each edited record.'
        except ValidationError as exc:
            error = ' '.join(exc.messages)
        else:
            return redirect('import-home')
    return render(
        request,
        'tracker/import_rollback.html',
        {'batch': batch, 'edited': edited, 'error': error},
    )


@require_GET
def import_file(request, batch_id):
    denied, _baby_obj = _import_or_deny(request)
    if denied:
        return denied
    batch = ImportBatch.all_objects.filter(
        pk=batch_id,
        household=request.household,
    ).first()
    if batch is None:
        raise Http404()
    payload = stored_bytes(batch)
    if payload is None:
        raise Http404()
    response = HttpResponse(payload, content_type='text/csv')
    response['Content-Disposition'] = 'attachment'
    response['Cache-Control'] = 'no-store'
    return response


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


@require_GET
def manifest(request):
    payload = {
        'name': 'Baby Tracker',
        'short_name': 'Baby',
        'start_url': '/',
        'scope': '/',
        'display': 'standalone',
        'background_color': '#f6f1e7',
        'theme_color': '#1f6f6a',
        'icons': [
            {
                'src': '/static/icons/icon-192.png',
                'sizes': '192x192',
                'type': 'image/png',
                'purpose': 'any',
            },
            {
                'src': '/static/icons/icon-512.png',
                'sizes': '512x512',
                'type': 'image/png',
                'purpose': 'any',
            },
        ],
    }
    return JsonResponse(payload, content_type='application/manifest+json')


@require_GET
def service_worker(request):
    script = """
const SHELL = [
  '/static/css/app.css',
  '/static/js/app.js',
  '/static/js/sleep.js',
  '/static/js/feed_sheet.js',
  '/static/js/pump_sheet.js',
  '/static/js/diaper_sheet.js',
  '/static/js/htmx.min.js',
  '/static/icons/icon-192.png',
];
self.addEventListener('install', (event) => {
  event.waitUntil(caches.open('shell-v14').then((cache) => cache.addAll(SHELL)));
  self.skipWaiting();
});
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((key) => key !== 'shell-v14').map((key) => caches.delete(key)))
    ).then(() => self.clients.claim())
  );
});
self.addEventListener('fetch', (event) => {
  if (event.request.method !== 'GET') {
    return;
  }
  const url = new URL(event.request.url);
  if (SHELL.indexOf(url.pathname) === -1) {
    return;
  }
  event.respondWith(
    caches.match(event.request).then((cached) => cached || fetch(event.request))
  );
});
""".strip()
    response = HttpResponse(script, content_type='application/javascript')
    response['Service-Worker-Allowed'] = '/'
    response['Cache-Control'] = 'no-cache'
    return response
