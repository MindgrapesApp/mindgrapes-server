# ABOUTME: Management command filling brain.experiences rows left without an embedding (#74).
# ABOUTME: Dry run by default; --apply embeds and writes, oldest first, never overwriting a vector.
from django.core.management.base import BaseCommand, CommandError

from openbrain.brain.consolidation import FILL_EMBEDDING_SQL
from openbrain.brain.db import brain_cursor, dictfetchall, to_vector_literal
from openbrain.brain.embeddings import EmbeddingError, embed_query

_SELECT_SQL = """
    select id::text as id, content
      from brain.experiences
     where embedding is null
     order by captured_at
     limit %s
"""

_COUNT_SQL = "select count(*) from brain.experiences where embedding is null"


class Command(BaseCommand):
    help = (
        "Embed experiences that were captured during an embeddings outage. The "
        "consolidation worker normally does this; use it for rows that ran out of "
        "attempts. A dry run unless --apply is given."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true", help="Embed and write the rows."
        )
        parser.add_argument(
            "--limit", type=int, default=100, help="At most this many rows (100)."
        )

    def handle(self, *args, **options):
        limit = options["limit"]
        if limit < 1:
            raise CommandError("--limit must be at least 1")
        with brain_cursor() as cursor:
            cursor.execute(_SELECT_SQL, [limit])
            rows = dictfetchall(cursor)
            cursor.execute(_COUNT_SQL)
            total = cursor.fetchone()[0]

        for row in rows:
            self.stdout.write(row["id"])
        if not options["apply"]:
            self.stdout.write(
                f"dry run: {len(rows)} of {total} rows without an embedding; "
                "pass --apply to write them"
            )
            return

        written = 0
        for row in rows:
            try:
                vector = to_vector_literal(embed_query(row["content"]))
            except EmbeddingError as err:
                raise CommandError(
                    f"embedding failed after {written} rows; {total - written} "
                    f"still without an embedding ({err})"
                ) from err
            with brain_cursor() as cursor:
                cursor.execute(FILL_EMBEDDING_SQL, [vector, row["id"]])
                written += cursor.rowcount
        self.stdout.write(
            f"wrote {written} embeddings; {total - written} rows still without one"
        )
