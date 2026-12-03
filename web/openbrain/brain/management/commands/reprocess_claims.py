# ABOUTME: Management command re-running claim extraction for older-stamped experiences (#131).
# ABOUTME: Extracts once to a JSONL cache, then replays it under spaCy review as a dry run or apply.
import logging
import uuid
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from openbrain.brain.consolidation import (
    CONSOLIDATION_EXTRACTED_BY,
    default_consolidation_extractor,
)
from openbrain.brain.services.reprocess import (
    IneligibleIds,
    extract_to_file,
    load_cache,
    new_run_id,
    parse_ids,
    run_reprocess,
    select_experiences,
)
from openbrain.mcp.boot import SchemaDriftError, assert_schema_up_to_date

logger = logging.getLogger("openbrain.brain.reprocess")


class Command(BaseCommand):
    help = (
        "Re-extract claims for experiences carrying older consolidation stamps. "
        "--extract-to builds the extraction cache (the only LLM spend); "
        "--extractions replays it as a dry run, or writes with --apply."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--extract-to",
            metavar="PATH",
            help="Append LLM extractions for the selection to this JSONL cache.",
        )
        parser.add_argument(
            "--extractions",
            metavar="PATH",
            help="Replay this JSONL cache; a dry run unless --apply is given.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write the replay (requires --extractions).",
        )
        parser.add_argument(
            "--report",
            metavar="PATH",
            help=(
                "JSONL report for a replay; the file must not already exist. Use a "
                "dated name, e.g. reprocess/dryrun-YYYYMMDD.jsonl."
            ),
        )
        parser.add_argument(
            "--ids",
            metavar="PATH_OR_LIST",
            help="Only these experience ids: a file of ids or a comma list.",
        )
        parser.add_argument(
            "--unreviewed",
            action="store_true",
            help="Only experiences with live claims stamped -unreviewed.",
        )
        parser.add_argument(
            "--limit", type=int, help="Process at most this many experiences."
        )
        parser.add_argument(
            "--older-stamp",
            action="append",
            default=[],
            metavar="STAMP",
            help="Also treat this extracted_by stamp as older (repeatable).",
        )
        parser.add_argument(
            "--keep-claims",
            metavar="PATH",
            help="File of older claim ids to keep live instead of retracting.",
        )
        parser.add_argument(
            "--skip-boot-gate",
            action="store_true",
            help="Skip the schema-drift gate — DEV ONLY.",
        )

    def handle(self, *args, **options):
        ids, keep_claim_ids = self._validate(options)

        run_id = new_run_id()
        self.stdout.write(f"reprocess run id: {run_id}")

        if not options["skip_boot_gate"]:
            self._boot_gate()
        # AC 64: spaCy is required at startup in every mode, so --extract-to builds
        # the reviewer too and discards it.
        review = self._load_review()

        older_stamps = frozenset(options["older_stamp"])
        if options["extract_to"]:
            self._extract(
                options["extract_to"],
                ids=ids,
                unreviewed=options["unreviewed"],
                older_stamps=older_stamps,
                limit=options["limit"],
            )
            return

        try:
            summary = run_reprocess(
                cache=load_cache(options["extractions"]),
                review=review,
                run_id=run_id,
                dry_run=not options["apply"],
                report_path=options["report"],
                ids=ids,
                unreviewed=options["unreviewed"],
                older_stamps=older_stamps,
                keep_claim_ids=keep_claim_ids,
                limit=options["limit"],
            )
        except IneligibleIds as exc:
            raise CommandError(
                f"ineligible experience ids: {', '.join(exc.ids)}"
            ) from exc
        self._print_summary(summary, options["report"])

    def _validate(self, options):
        """Every argument and file check, before the run id is printed."""
        extract_to = options["extract_to"]
        extractions = options["extractions"]
        if bool(extract_to) == bool(extractions):
            raise CommandError("give exactly one of --extract-to or --extractions")
        if options["apply"] and not extractions:
            raise CommandError("--apply requires --extractions")
        if extractions:
            _validate_replay_paths(extractions, options["report"])
        elif options["report"]:
            raise CommandError("--report applies only to --extractions")
        ids = None
        if options["ids"] is not None:
            ids = parse_ids(options["ids"])
            if not ids:
                raise CommandError("--ids resolved to no experience ids")
        keep_claim_ids = frozenset()
        if options["keep_claims"] is not None:
            keep_claim_ids = _parse_keep_claims(options["keep_claims"])
        if extract_to and not settings.OPENROUTER_API_KEY:
            self.stderr.write(
                self.style.ERROR(
                    "[reprocess] FATAL: OPENROUTER_API_KEY is empty; "
                    "--extract-to needs it"
                )
            )
            raise SystemExit(1)
        return ids, keep_claim_ids

    def _boot_gate(self):
        # Boot gate (#91/#115): refuse to touch claims against a drifted schema.
        try:
            assert_schema_up_to_date()
        except SchemaDriftError as exc:
            self.stderr.write(self.style.ERROR(f"[migrate] FATAL: {exc}"))
            raise SystemExit(1) from exc
        self.stdout.write("[migrate] schema up to date")

    def _load_review(self):
        # Loaded for every mode so a run without review fails at startup (AC 64);
        # imported here so the web container, which has no spaCy, can import this.
        try:
            from openbrain.brain.nlp.pipeline import (
                KnownNames,
                ModelNotInstalled,
                db_reviewer,
                load_known_names,
                load_pipeline,
            )
        except ImportError as exc:
            self.stderr.write(
                self.style.ERROR(
                    "[nlp] FATAL: spaCy is not installed; run the worker image"
                )
            )
            raise SystemExit(1) from exc

        try:
            nlp = load_pipeline(settings.SPACY_MODEL)
            with connection.cursor() as cursor:
                known = KnownNames(nlp, load_known_names(cursor))
        except ModelNotInstalled as exc:
            self.stderr.write(
                self.style.ERROR(
                    f"[nlp] FATAL: spaCy model '{settings.SPACY_MODEL}' is not installed"
                )
            )
            raise SystemExit(1) from exc
        logger.info(
            "reprocess: spaCy model %s loaded with %d known names",
            settings.SPACY_MODEL,
            len(known.names),
        )
        return db_reviewer(nlp, known, connection.cursor)

    def _extract(self, path, *, ids, unreviewed, older_stamps, limit):
        try:
            with connection.cursor() as cursor:
                selected = select_experiences(
                    cursor,
                    ids=ids,
                    unreviewed=unreviewed,
                    older_stamps=older_stamps,
                    limit=limit,
                )
        except IneligibleIds as exc:
            raise CommandError(
                f"ineligible experience ids: {', '.join(exc.ids)}"
            ) from exc
        result = extract_to_file(
            selected, path, extract=default_consolidation_extractor
        )
        self.stdout.write(
            f"extract-to {path}: selected={len(selected)} "
            + " ".join(f"{k}={v}" for k, v in result.items())
        )

    def _print_summary(self, summary, report):
        mode = "dry run" if summary["dry_run"] else "apply"
        self.stdout.write(
            f"reprocess {summary['run_id']} {mode} (writes {CONSOLIDATION_EXTRACTED_BY})"
        )
        self.stdout.write(f"selected: {summary['selected']}")
        self.stdout.write(f"statuses: {_pairs(summary['statuses'])}")
        self.stdout.write(f"skip reasons: {_pairs(summary['skip_reasons'])}")
        self.stdout.write(
            f"v4 claims: {summary['v4_claims']}  retracted: {summary['retracted']}  "
            f"junk candidates: {len(summary['junk_candidates'])}"
        )
        not_complete = summary["excluded_not_complete"]
        self.stdout.write(
            "excluded (default selection population, not this selection): "
            f"failed={not_complete['failed']} pending={not_complete['pending']} "
            f"in_progress={not_complete['in_progress']} "
            f"manifest={summary['excluded_has_manifest']} "
            f"v4={summary['excluded_has_v4']} "
            f"other_stamp={summary['excluded_other_stamp']}"
        )
        self.stdout.write(f"report: {report}")


def _pairs(counts: dict) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"


def _validate_replay_paths(extractions, report):
    if not report:
        raise CommandError("--extractions requires --report")
    if not Path(extractions).is_file():
        raise CommandError(f"--extractions {extractions} is not a readable file")
    if Path(report).exists():
        raise CommandError(f"--report {report}: report file exists; choose a new path")
    if not Path(report).parent.is_dir():
        raise CommandError(f"--report {report}: its directory does not exist")


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _parse_keep_claims(path) -> frozenset[str]:
    # parse_ids would read a missing path as one bogus id, and a typo matches no
    # claim, silently retracting claims the owner asked to keep.
    if not Path(path).is_file():
        raise CommandError(f"--keep-claims {path} is not a readable file")
    ids = frozenset(parse_ids(path))
    malformed = sorted(i for i in ids if not _is_uuid(i))
    if malformed:
        raise CommandError(
            f"--keep-claims has lines that are not claim ids: {', '.join(malformed)}"
        )
    return ids
