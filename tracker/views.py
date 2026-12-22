from django.http import HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_safe


@require_safe
def home(request):
    return activity(request)


@require_safe
def activity(request):
    return render(request, 'tracker/activity.html', {'active_tab': 'activity'})


@require_safe
def history(request):
    return render(request, 'tracker/history.html', {'active_tab': 'history'})


def healthz(request):
    return HttpResponse('ok', content_type='text/plain')
