"""Fill imported fields that an older parser left empty.

Prints counts only. Does not print names, notes, or measured values.
"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from tracker.nara import backfill_import_fields


class Command(BaseCommand):
    help = 'Fill null imported durations and related blank fields from stored CSV rows.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Count rows that would change without writing.',
        )
        parser.add_argument(
            '--batch',
            default='',
            help='Limit the fill to one import batch id.',
        )
        parser.add_argument(
            '--actor',
            default='',
            help='Username of the operator to record on backfill audit entries.',
        )

    def handle(self, *args, **options):
        actor = None
        actor_name = (options.get('actor') or '').strip()
        if actor_name:
            user_model = get_user_model()
            actor = user_model.objects.filter(username=actor_name).first()
            if actor is None:
                raise CommandError(f'Unknown actor username: {actor_name}')
        elif not options['dry_run']:
            raise CommandError('--actor is required unless --dry-run is set.')
        counts = backfill_import_fields(
            dry_run=options['dry_run'],
            batch_id=options['batch'] or None,
            actor=actor,
        )
        self.stdout.write(
            'examined={examined} updated={updated} '
            'skipped_edited={skipped_edited} unchanged={unchanged} '
            'failed={failed} dry_run={dry_run}'.format(
                dry_run=int(bool(options['dry_run'])),
                **counts,
            )
        )
