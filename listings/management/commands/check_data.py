import sys

from django.core.management.base import BaseCommand
from django.db.models import Q

from listings.models import Listing, ScoringRun, ScrapeRun
from listings.scraping.parsers import PHONE_RE

MAX_IDS = 10
TEXT_FIELDS = ("title", "address_raw", "district", "ward", "project_name", "description")


def bad_numbers():
    return list(
        Listing.objects.filter(
            Q(price__lte=0) | Q(price_per_sqm__lte=0) | Q(area_sqm__lte=0)
        ).order_by("pk").values_list("pk", flat=True)
    )


def phone_numbers():
    # Reports the id and field name only. The number itself must never be printed.
    bad = []
    rows = Listing.objects.order_by("pk").values("pk", "specs_raw", *TEXT_FIELDS)
    for row in rows.iterator():
        hits = [field for field in TEXT_FIELDS if PHONE_RE.search(row[field] or "")]
        specs = (row["specs_raw"] or {}).values()
        if any(isinstance(value, str) and PHONE_RE.search(value) for value in specs):
            hits.append("specs_raw")
        if hits:
            bad.append(f"{row['pk']} {'+'.join(hits)}")
    return bad


def latest(runs):
    return runs.order_by("-started_at").first()


def bad_runs():
    # Scrape errors are not checked: a crawl that ends on HTTP 429 is normal.
    # One that saw no listings at all was blocked or offline.
    bad = []
    for source in ("alonhadat", "homedy"):
        run = latest(ScrapeRun.objects.filter(source_site=source))
        if run and (run.finished_at is None or run.listings_seen == 0):
            bad.append(f"ScrapeRun {run.pk}")
    run = latest(ScoringRun.objects)
    if run and (run.finished_at is None or run.error_count):
        bad.append(f"ScoringRun {run.pk}")
    return bad


def stale_scores():
    scrape = latest(ScrapeRun.objects.filter(source_site="alonhadat"))
    score = latest(ScoringRun.objects)
    if scrape is None:
        return []
    if score is None:
        return [f"ScrapeRun {scrape.pk}"]
    if scrape.finished_at is None or score.started_at < scrape.finished_at:
        return [f"ScrapeRun {scrape.pk}, ScoringRun {score.pk}"]
    return []


RULES = [
    ("numbers", bad_numbers),
    ("phone numbers", phone_numbers),
    ("finished runs", bad_runs),
    ("fresh scores", stale_scores),
]


class Command(BaseCommand):
    help = (
        "Check stored listings and runs before a database copy. Prints one line per "
        "rule and exits 1 if any rule fails. Reads only, fixes nothing."
    )

    def handle(self, *args, **options):
        failed = False
        for name, find_bad in RULES:
            bad = find_bad()
            if bad:
                failed = True
                ids = ", ".join(map(str, bad[:MAX_IDS]))
                self.stdout.write(f"FAIL {name}: {len(bad)} ({ids})")
            else:
                self.stdout.write(f"PASS {name}: 0")
        if failed:
            sys.exit(1)
