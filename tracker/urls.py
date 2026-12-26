from django.urls import path

from . import views

urlpatterns = [
    path('', views.home, name='home'),
    path('activity/', views.activity, name='activity'),
    path('history/', views.history, name='history'),
    path('timeline/', views.timeline, name='timeline'),
    path('timeline/marker/', views.timeline_marker, name='timeline-marker'),
    path('timeline/partial/', views.timeline_partial, name='timeline-partial'),
    path('timeline/<str:day>/', views.timeline, name='timeline-day'),
    path('diapers/', views.diaper_create, name='diaper-create'),
    path('diapers/sheet/', views.diaper_sheet, name='diaper-sheet'),
    path('pumps/', views.pump_act, name='pump-act'),
    path('pumps/sheet/', views.pump_sheet, name='pump-sheet'),
    path('sleeps/', views.sleep_act, name='sleep-act'),
    path('sleeps/sheet/', views.sleep_sheet, name='sleep-sheet'),
    path('feeds/', views.feed_act, name='feed-act'),
    path('feeds/sheet/', views.feed_sheet, name='feed-sheet'),
    path('events/<uuid:event_id>/delete/', views.event_delete, name='event-delete'),
    path('events/<uuid:event_id>/restore/', views.event_restore, name='event-restore'),
    path('events/<uuid:event_id>/history/', views.event_history, name='event-history'),
    path('healthz', views.healthz, name='healthz'),
    path('login/', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    path('signup/', views.signup_closed, name='signup'),
    path('accounts/signup/', views.signup_closed, name='accounts-signup'),
    path('invite/', views.accept_invite, name='invite'),
    path('invite/accept/', views.accept_invite, name='accept-invite'),
    path('password/', views.password_change, name='password-change'),
    path('sessions/', views.session_list, name='session-list'),
    path(
        'sessions/others/',
        views.revoke_other_sessions_view,
        name='revoke-other-sessions',
    ),
    path('portal/', views.portal, name='portal'),
    path(
        'portal/members/<uuid:membership_id>/',
        views.portal_member,
        name='portal-member',
    ),
    path(
        'portal/invites/<uuid:invitation_id>/revoke/',
        views.portal_invite_revoke,
        name='portal-invite-revoke',
    ),
    path(
        'portal/invites/<uuid:invitation_id>/reissue/',
        views.portal_invite_reissue,
        name='portal-invite-reissue',
    ),
]
