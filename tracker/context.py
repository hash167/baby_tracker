from django.utils import timezone

from tracker.days import local_date, zone_or_utc
from tracker.policy import can_admin, can_export, can_import


def shell(request):
    membership = getattr(request, 'membership', None)
    household = getattr(request, 'household', None)
    baby = None
    today = ''
    if household is not None:
        babies = list(household.babies.all())
        selected = request.session.get('baby_id')
        for item in babies:
            if str(item.pk) == str(selected):
                baby = item
                break
        if baby is None and babies:
            baby = babies[0]
        day = local_date(timezone.now(), zone_or_utc(household.timezone))
        today = f'{day.strftime("%A, %b")} {day.day}'
    return {
        'nav_membership': membership,
        'nav_baby': baby,
        'nav_today': today,
        'can_import': can_import(membership),
        'can_export': can_export(membership),
        'can_admin_portal': can_admin(membership),
    }
