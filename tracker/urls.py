from django.urls import path

from . import views

urlpatterns = [
    path('', views.home, name='home'),
    path('healthz', views.healthz, name='healthz'),
    path('login/', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    path('signup/', views.signup_closed, name='signup'),
    path('accounts/signup/', views.signup_closed, name='accounts-signup'),
    path('invite/<str:token>/', views.accept_invite, name='accept-invite'),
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
]
