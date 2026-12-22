import logging

from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from listings.models import Listing, ScrapeRun
from listings.scraping.client import BOT_CHALLENGE, RATE_LIMITED, fetch
from listings.scraping.sites import alonhadat, homedy
from listings.upsert import upsert

logger = logging.getLogger(__name__)

# Codes that describe a page rather than a malfunction, so they must not
# inflate error_count. ldp_404/ldp_soft_gone mean the LDP is not real content;
# ldp_no_anchor/unmapped_breadcrumb are nullable-field parse
# failures, which are neither a skip nor an error. unmapped_district is a homedy
# label outside the known districts: the row is kept, with no district.
NON_ERROR_CODES = {
    "ldp_404", "ldp_soft_gone", "ldp_no_anchor", "unmapped_breadcrumb",
    "unmapped_district",
}

SITES = {"alonhadat": alonhadat, "homedy": homedy}

# What run_scraper.ps1 passes to --types on every day but the land and villa days.
DAILY_TYPES = "apartment"

# A wall answers every later page the same way, so one is enough to stop on.
STOP_CRAWL = {BOT_CHALLENGE, RATE_LIMITED}


def record(run, code):
    """Bump one status code on the run, and error_count unless it's benign.

    Each failure increments exactly one key, so status_counts values always
    sum to the number of failures.
    """
    counts = run.status_counts or {}
    counts[code] = counts.get(code, 0) + 1
    run.status_counts = counts
    if code in NON_ERROR_CODES:
        logger.info(f"{run.source_site}: {code}")
    else:
        # A bot wall or an abort at INFO is under-levelled; these are the lines
        # someone greps for after a bad night.
        run.error_count += 1
        logger.warning(f"{run.source_site}: {code}")


def prior_run(run):
    """Latest earlier finished run of the same source that crawled the same types."""
    same_types = Q(types=run.types) if run.types else Q(types__isnull=True)
    # alonhadat runs from before the types column never crawled land and their
    # totals were almost all apartments, so they are a fair baseline for the daily run.
    if run.types == DAILY_TYPES:
        same_types |= Q(types__isnull=True)
    return (
        ScrapeRun.objects.filter(
            same_types, source_site=run.source_site, finished_at__isnull=False
        )
        .exclude(pk=run.pk)
        .order_by("-started_at")
        .first()
    )


def sweep_delistings(run):
    # An SRP fetch error ends pagination the same way exhaustion does, so a
    # truncated crawl reaches here looking complete. Sweeping after one
    # delists every live listing past the cut-off: run 69 (2026-09-28) did
    # that to 127. LDP codes don't shorten the crawl and don't block this.
    truncated = sorted(code for code in run.status_counts or {} if code.startswith("srp_"))
    if truncated:
        logger.warning(f"skipping delist sweep: SRP crawl cut short by {truncated}")
        return
    # Same blocked-crawl floor as the old batdongsan crawler, scoped per
    # source and types: a run that saw under half of its own prior run looks
    # broken, and sweeping after it would mass-delist the active table.
    prior = prior_run(run)
    # The zero case needs its own guard, not just the ratio: when a prior run
    # was itself blocked (listings_seen=0), `0 < 0/2` is False and the sweep
    # proceeds, delisting the whole active table. Two consecutive walled runs
    # is the normal shape of an alonhadat wall incident, not a corner case.
    if not run.listings_seen or (
        prior and run.listings_seen < prior.listings_seen / 2
    ):
        logger.warning(
            f"skipping delist sweep: listings_seen={run.listings_seen}, prior run "
            f"saw {prior.listings_seen if prior else 'n/a'} -- crawl looks broken"
        )
        return
    stale = Listing.objects.filter(
        source_site=run.source_site,
        is_active=True,
        last_seen_at__lt=run.started_at,
    )
    # A run limited to some types never looked for the others, so their
    # absence says nothing.
    if run.types:
        stale = stale.filter(property_type__in=run.types.split(","))
    stale.update(is_active=False, delisted_at=run.finished_at)


def check_posted_date_nulls(run):
    # A renamed date label/attribute parses to null with no error (the
    # nullable-field path), so error_count stays clean while the full
    # overwrite nulls posted_date across the whole source. Warn on the run
    # where the null rate first jumps past 80%; stay quiet while the prior
    # run was already that broken (chronic, e.g. a source that never
    # exposes dates), so a break warns once instead of every run forever.
    if not run.listings_seen:
        return
    rate = run.posted_date_nulls / run.listings_seen
    if rate < 0.8:
        return
    prior = prior_run(run)
    if prior and prior.listings_seen and prior.posted_date_nulls / prior.listings_seen >= 0.8:
        return
    logger.warning(
        f"posted_date null rate {rate:.0%} ({run.posted_date_nulls}/{run.listings_seen}) "
        f"for {run.source_site} -- date parsing looks broken (label/markup change?)"
    )


class Command(BaseCommand):
    help = (
        "SRP crawl of one source's HCMC tracked scope with plain requests "
        "(no browser), upsert per (source_site, source_id). One run = one source."
    )

    def add_arguments(self, parser):
        parser.add_argument("--source", required=True, choices=sorted(SITES))
        parser.add_argument(
            "--pages",
            type=int,
            default=None,
            help="cap pages per category root; a capped run is a partial crawl, "
            "so it skips the delisting sweep",
        )
        parser.add_argument(
            "--types",
            nargs="+",
            choices=["apartment", "house", "villa", "land"],
            help="crawl only the category roots of these property types; "
            "the delisting sweep then covers only them. Default: every root",
        )
        # Cap of 40. The wall was triggered once by ~30 LDP fetches back to
        # back from a bulk verification script; a crawl interleaves them with
        # SRP pages at normal pacing and has run 20 LDP + 41 SRP daily for a month
        # clean. 40 is one measured step, not a leap -- raise further only
        # after a run at 40 proves safe.
        parser.add_argument(
            "--max-ldp-visits",
            type=int,
            default=40,
            help="cap actual LDP fetches per run; items past the cap keep "
            "their SRP fields, skip enrichment this run, and stay eligible "
            "next run (null images)",
        )
        parser.add_argument(
            "--no-ldp-enrich",
            action="store_true",
            help="SRP-only crawl: no LDP fetches at all; takes precedence "
            "over --max-ldp-visits",
        )

    # class defaults so direct _enrich_from_ldp calls (tests) work without
    # handle(); handle() overwrites them per run from the CLI flags.
    # backfill None means "no priority set", i.e. any unenriched row may spend
    # budget -- the pre-2026-08-12 behaviour.
    ldp_budget = 40
    backfill = None

    def _enrich_from_ldp(self, item, run):
        # SRP category is provisional (vip cards can be cross-category), so
        # property_type/listing_intent are only ever written from the LDP
        # breadcrumb. LDP is visited once, on first insert; images IS NULL
        # marks a failed/never-done visit and gets retried next pass.
        row = (
            Listing.objects.filter(
                source_site=item.source_site, source_id=item.source_id
            )
            .values_list("pk", "images")
            .first()
        )
        if row:
            item.fields.pop("property_type", None)
            item.fields.pop("listing_intent", None)
            if row[1] is not None:
                return
            # Backlog is served oldest-first, not in crawl order. The crawl is
            # newest-first and new inserts alone can exhaust the budget, so
            # without this gate the same front-of-crawl rows win every run and
            # the tail is never reached -- id 36 sat unenriched for five weeks
            # while 525 of 799 active rows had null images. New rows are never
            # gated: their LDP visit is the only chance to confirm
            # property_type from the breadcrumb before upsert writes the
            # provisional SRP category.
            if self.backfill is not None and item.source_id not in self.backfill:
                return
        # budget gate sits here, not around the call: the pop above must run
        # for every existing row even when no LDP fetch is allowed, or upsert
        # would overwrite LDP-confirmed types with the provisional SRP
        # category. Skipping is not an error; the row self-heals next run.
        if self.ldp_budget <= 0:
            return
        self.ldp_budget -= 1
        response, error = fetch(item.fields["url"])
        if error:
            # http_404 -> ldp_404, bot_challenge -> ldp_bot_challenge, etc.
            code = "ldp_404" if error == "http_404" else f"ldp_{error}"
            self.stderr.write(f"ldp {error} for {item.fields['url']}")
            record(run, code)
            return
        extras = alonhadat.parse_ldp_extras(response.text)
        if extras["soft_gone"]:
            # A placeholder shell, not a listing: leave images null so the row
            # stays retry-eligible instead of parsing as a zero-photo LDP. No
            # delisting -- the SRP listed it this run, and upsert() reactivates
            # unconditionally moments later anyway.
            self.stderr.write(f"soft-gone placeholder at {item.fields['url']}")
            record(run, "ldp_soft_gone")
            return
        if extras["images"] is None:
            self.stderr.write(
                f"no article.property anchor on {item.fields['url']}; "
                "images left null for retry (markup change?)"
            )
            record(run, "ldp_no_anchor")
        item.fields["images"] = extras["images"]
        if extras["property_type"]:
            item.fields["property_type"] = extras["property_type"]
            item.fields["listing_intent"] = extras["listing_intent"]
        else:
            self.stderr.write(
                f"unmapped breadcrumb category on {item.fields['url']}, "
                "property_type left as-is"
            )
            record(run, "unmapped_breadcrumb")

    def handle(self, *args, **options):
        types = options["types"]
        run = ScrapeRun.objects.create(
            source_site=options["source"],
            started_at=timezone.now(),
            types=",".join(types) if types else None,
        )
        site = SITES[options["source"]]
        # A site with no listing-page parser is read from search pages only.
        ldp_off = options["no_ldp_enrich"] or not hasattr(site, "parse_ldp_extras")
        self.ldp_budget = 0 if ldp_off else options["max_ldp_visits"]
        max_visits = self.ldp_budget
        # Ordered by id, not last_seen_at: every active row is re-stamped on
        # every pass, so last_seen_at carries no age information. id is
        # insert order, which is how long the row has been waiting.
        self.backfill = set(
            Listing.objects.filter(
                source_site=options["source"], is_active=True, images__isnull=True
            )
            .order_by("id")
            .values_list("source_id", flat=True)[:max_visits]
        )
        seen = set()
        duplicates = 0
        # try/finally, not try/except: an unexpected exception must still
        # surface, but the run's counters must survive it. Before this, `run`
        # was saved only on the last line, so anything raising mid-loop
        # discarded the whole run's numbers rather than just the tail.
        walled = False
        try:
            for root, (property_type, listing_intent) in site.CATEGORY_ROOTS.items():
                if walled:
                    break
                if types and property_type not in types:
                    continue
                page = 1
                while options["pages"] is None or page <= options["pages"]:
                    response, error = fetch(site.page_url(root, page))
                    if error:
                        record(run, f"srp_{error}")
                        walled = error in STOP_CRAWL
                        break
                    parsed, skips = site.parse_srp(
                        response.text, property_type, listing_intent
                    )
                    # A first page with nothing on it is a changed page or a
                    # block page served as 200, not an empty category.
                    if page == 1 and not parsed and not skips:
                        record(run, "srp_no_cards")
                    for ref, field in skips:
                        self.stderr.write(
                            f"skipped {ref}: required field missing: {field}"
                        )
                        run.skipped += 1
                        record(run, "required_field_missing")
                    # out-of-range trang-N pages re-serve earlier content, so a
                    # page with no unseen ids means the category is exhausted
                    new = [p for p in parsed if p.source_id not in seen]
                    duplicates += len(parsed) - len(new)
                    if not new:
                        break
                    for item in new:
                        seen.add(item.source_id)
                        run.listings_seen += 1
                        if item.fields.get("posted_date") is None:
                            run.posted_date_nulls += 1
                        if site is homedy and item.fields.get("district") is None:
                            record(run, "unmapped_district")
                        try:
                            self._enrich_from_ldp(item, run)
                            if upsert(item):
                                run.inserted += 1
                            else:
                                run.updated += 1
                        except Exception as exc:
                            self.stderr.write(f"error {item.fields['url']}: {exc}")
                            record(run, "upsert_exception")
                    page += 1
            # set before the sweep: sweep_delistings stamps delisted_at from it
            run.finished_at = timezone.now()
            if options["pages"] is None:
                sweep_delistings(run)
        except BaseException:
            # A partial crawl must not sweep, so the sweep above sits inside
            # the try. finished_at is deliberately left null here: it means
            # "completed", and an aborted run did not. That also keeps the run
            # out of sweep_delistings' prior-run baseline, which filters on
            # finished_at -- stamping it would let a 4-listing abort become the
            # floor the next run is measured against.
            record(run, "run_aborted")
            raise
        finally:
            check_posted_date_nulls(run)
            run.save()
        self.stdout.write(
            f"seen={run.listings_seen} inserted={run.inserted} "
            f"updated={run.updated} skipped={run.skipped} "
            f"duplicates={duplicates} errors={run.error_count} "
            f"ldp_visits={max_visits - self.ldp_budget} "
            f"status={run.status_counts or '{}'}"
        )
