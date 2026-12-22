from django.urls import path

from . import views

urlpatterns = [
    path('', views.home, name='home'),
    path('activity/', views.activity, name='activity'),
    path('history/', views.history, name='history'),
    path('healthz', views.healthz, name='healthz'),
]
