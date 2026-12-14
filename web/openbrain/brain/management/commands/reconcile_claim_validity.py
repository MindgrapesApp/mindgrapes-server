# ABOUTME: Management command for the claim-validity pass (#173): a dry run by default that
# ABOUTME: lists which works_at claims would end or reopen; --apply writes them in one transaction.
from django.core.management.base import BaseCommand
from django.db import connection, transaction

from openbrain.brain.services.claim_validity import (
    lock_claim_validity,
    plan_claim_validity,
    reconcile_claim_validity,
)


class Command(BaseCommand):
    help = (
        "Reconcile claims.valid_during: end works_at claims a later used_to_work_at "
        "claim ends, reopen ones no longer ended. A dry run unless --apply is given."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true", help="Write the changes (default: dry run)."
        )

    def handle(self, *args, **options):
        with transaction.atomic(), connection.cursor() as cursor:
            if options["apply"]:
                lock_claim_validity(cursor)
                plan = plan_claim_validity(cursor)
                result = reconcile_claim_validity(cursor)
            else:
                plan = plan_claim_validity(cursor)
                transaction.set_rollback(True)
                result = None
        for change in plan["changes"]:
            until = change["valid_until"]
            label = f"until {until.date().isoformat()}" if until else "reopened"
            self.stdout.write(f"{change['claim_id']} {change['predicate']} {label}")
        would_end = sum(1 for c in plan["changes"] if c["valid_until"] is not None)
        would_reopen = len(plan["changes"]) - would_end
        if result is None:
            self.stdout.write(
                f"would_end={would_end} would_reopen={would_reopen} ties={plan['ties']}"
            )
        else:
            self.stdout.write(
                f"ended={result['ended']} reopened={result['reopened']} "
                f"ties={result['ties']}"
            )
