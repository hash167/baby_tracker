"""Household role, session generation, and display timezone.

The role is read from the database on every request. It is not cached in
the session beyond the household id and the session generation.
"""

from __future__ import annotations

from urllib.parse import urlencode

from django.contrib.auth import logout
from django.http import HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone

from tracker.access import drop_tracked_session
from tracker.babies import active_baby_for
from tracker.days import zone_or_utc
from tracker.extra_models import AccountControl
from tracker.policy import membership_for


class HouseholdMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.membership = None
        request.household = None
        request.baby = None
        # Django admin keeps its own staff login. Household sessions are
        # bound by the product login, which admin does not call.
        if request.path.startswith('/admin/'):
            return self.get_response(request)
        # Read the session key directly. Touching request.user would load the
        # session on requests that never asked who is signed in.
        signed_in = bool(request.session.get('_auth_user_id'))
        household_login = False
        if signed_in:
            user = request.user
            if not user.is_authenticated:
                return _reject(request)
            if not _household_bound(request):
                # A staff session from Django admin has no household binding.
                # Leave that login alone. A product session that lost its
                # binding is rejected.
                if not (user.is_staff or user.is_superuser):
                    return _reject(request)
            else:
                if not _generation_matches(request, user):
                    return _reject(request)
                membership = _load_membership(request, user)
                if membership is None:
                    return _reject(request)
                request.membership = membership
                request.household = membership.household
                request.baby = active_baby_for(membership)
                user.role = membership.role
                household_login = True
                timezone.activate(zone_or_utc(membership.household.timezone))
        try:
            response = self.get_response(request)
        finally:
            timezone.deactivate()
        if household_login:
            response['Cache-Control'] = 'no-store'
        return response


def _household_bound(request) -> bool:
    return bool(request.session.get('household_id')) and (
        request.session.get('session_generation') is not None
    )


def _generation_matches(request, user) -> bool:
    control, _created = AccountControl.objects.get_or_create(user=user)
    stored = request.session.get('session_generation')
    return stored == control.generation


def _load_membership(request, user):
    household_id = request.session.get('household_id')
    if not household_id:
        return None
    from tracker.models import Household

    household = Household.objects.filter(pk=household_id).first()
    return membership_for(user, household)


def _reject(request):
    session_key = request.session.session_key
    logout(request)
    drop_tracked_session(session_key)
    if request.headers.get('HX-Request'):
        target = reverse('login')
        if request.method in ('GET', 'HEAD'):
            query = urlencode({'next': request.get_full_path()})
            target = f'{target}?{query}'
        response = HttpResponse(status=401)
        response['HX-Redirect'] = target
        return response
    return redirect('login')
