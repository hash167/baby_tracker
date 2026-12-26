from django.core.management.base import BaseCommand, CommandError

from tracker.nara import purge_expired


class Command(BaseCommand):
    help = 'Delete stored import files whose retention period has ended.'

    def handle(self, *args, **options):
        try:
            removed = purge_expired()
        except RuntimeError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f'purged {removed}')
