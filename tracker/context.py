from django.utils import timezone

from tracker.babies import household_babies
from tracker.days import local_date, zone_or_utc
from tracker.policy import can_admin, can_export, can_import


def shell(request):
    membership = getattr(request, 'membership', None)
    household = getattr(request, 'household', None)
    baby = getattr(request, 'baby', None)
    babies = []
    today = ''
    if household is not None:
        babies = household_babies(household)
        day = local_date(timezone.now(), zone_or_utc(household.timezone))
        today = f'{day.strftime("%A, %b")} {day.day}'
    return {
        'nav_membership': membership,
        'nav_baby': baby,
        'nav_babies': babies,
        'nav_today': today,
        'can_import': can_import(membership),
        'can_export': can_export(membership),
        'can_admin_portal': can_admin(membership),
    }
