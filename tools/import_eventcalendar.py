#!/usr/bin/env python3
"""
Import shows from Velour's current calendar feed (eventcalendarapp.com).

Velour moved its website in 2026. The old monthly pages at
velourlive.com/calendar/month.php now 404; the site's "Shows" calendar is an
Event Calendar App widget that reads a public, paged JSON feed. This script
reads that feed, parses artists with the same ArtistParser as migrate_data.py,
and appends new shows to data/clean (existing shows and artist merges are
left as they are).

Usage:
    cd tools
    python import_eventcalendar.py --dry-run         # show what would be added
    python import_eventcalendar.py                   # add shows up to today
    python import_eventcalendar.py --until 2027-01-31

Then run export_website_data.py to update the website data.
"""

import argparse
import html
import json
import os
import re
import shutil
import sys
import time
import urllib.request
from datetime import date, datetime
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

from data_model import DataStore, Show, ShowArtist, ShowMedia  # noqa: E402
from llm_parser import ArtistParser  # noqa: E402

FEED = "https://api.eventcalendarapp.com/events?id=10761&widgetUuid=02e112b7-44aa-41fc-9d2d-1d0fe0e960d0&page={page}"
USER_AGENT = "provo-music-museum-archive/1.0"
ROOT = Path(__file__).parent.parent

# Non-music events that show up on the calendar (film festival days, rentals, closed nights)
NON_MUSIC = re.compile(r"film\s*quest|prep day|private event|private rental|\bclosed\b|holiday break", re.I)


def fetch_page(page: int) -> dict:
    req = urllib.request.Request(FEED.format(page=page), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def fetch_all_events() -> list[dict]:
    """Walk every page of the feed. Page 1 is the oldest."""
    first = fetch_page(1)
    total = int(first["pages"]["total"])
    events = list(first["events"])
    for page in range(2, total + 1):
        time.sleep(1)  # be gentle with their API
        events.extend(fetch_page(page)["events"])
    # The same event can appear on two pages; key on id + start time
    unique = {f"{e['id']}|{e['timezoneStart']}": e for e in events}
    return sorted(unique.values(), key=lambda e: e["timezoneStart"])


def plain(text) -> str:
    if not text or text == "None":
        return ""
    text = re.sub(r"<br\s*/?>|</p>", "\n", str(text))
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"\s+", " ", text).strip()


def ticket_price(event: dict):
    costs = re.findall(r"'cost':\s*([0-9.]+)", str(event.get("ticketTypes", "")))
    if not costs:
        return None
    lo = min(float(c) for c in costs)
    return f"${lo:g}" if lo > 0 else None


def build_show(event: dict, parser: ArtistParser, store: DataStore) -> Show:
    show_date = event["timezoneStart"][:10]
    title = plain(event.get("summary"))
    # shortDescription is cut off at ~80 characters, so prefer the full text
    description = plain(event.get("longDescription")) or plain(event.get("shortDescription"))
    result = parser.parse(title, description, show_date)
    if NON_MUSIC.search(title):
        kind = "closed" if re.search(r"\bclosed\b|holiday break", title, re.I) else "other"
        result.is_music_event, result.event_type, result.artists = False, kind, []
        result.needs_review, result.review_reason = False, None
    elif result.event_type == "concert" and not result.artists:
        result.needs_review, result.review_reason = True, "No artists found in the listing"

    show = Show(
        date=show_date,
        title=title,
        genre=result.genre,
        description=description or None,
        is_music_event=result.is_music_event,
        event_type=result.event_type,
        ticket_price=result.ticket_price or ticket_price(event),
        sold_out=result.sold_out,
        raw_artists_text=f"{title} | {description}" if description else title,
        parse_confidence=result.confidence,
        needs_review=result.needs_review,
        review_notes=result.review_reason,
        original_extracted_at=datetime.now().isoformat(),
    )

    image = event.get("image")
    if image and image != "None":
        show.media.append(ShowMedia(media_type="poster", url=image, caption="Event image from velourlive.com"))

    for parsed in result.artists:
        artist = store.get_or_create_artist(parsed.name)
        show.artists.append(ShowArtist(
            artist_id=artist.id,
            billing_order=0 if parsed.is_headliner else len(show.artists) + 1,
            is_headliner=parsed.is_headliner,
            set_notes=parsed.notes,
        ))
    return show


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--until", default=date.today().isoformat(), help="Last show date to import (default: today)")
    ap.add_argument("--since", default="2026-01-01", help="First show date to import (default: 2026-01-01)")
    ap.add_argument("--dry-run", action="store_true", help="Parse and print, save nothing")
    ap.add_argument("--require-llm", action="store_true", help="Stop if no ANTHROPIC_API_KEY (the rules parser mangles names)")
    ap.add_argument("--no-backup", action="store_true", help="Skip the data/clean backup (CI runs are throwaway anyway)")
    ap.add_argument("--summary", help="Write a Markdown summary of what was added to this file (used as the PR body)")
    args = ap.parse_args()

    store = DataStore()
    parser = ArtistParser()
    print(f"Artist parsing: {'Claude API' if parser.use_llm else 'rules only (no API key)'}")
    if args.require_llm and not parser.use_llm:
        print("No ANTHROPIC_API_KEY, stopping (--require-llm).")
        return 1

    print("Reading the Velour calendar feed...")
    events = [e for e in fetch_all_events() if args.since <= e["timezoneStart"][:10] <= args.until]
    print(f"{len(events)} events between {args.since} and {args.until}")

    # Dates already in the archive before this run. Checked against this set, not the
    # live store, so a second event on the same night (early + late show) still comes in.
    existing = {e["timezoneStart"][:10] for e in events if store.find_shows_by_date(e["timezoneStart"][:10])}
    new_events = [e for e in events if e["timezoneStart"][:10] not in existing]

    if new_events and not args.dry_run and not args.no_backup:
        backup = ROOT / "data" / "backups" / datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.copytree(ROOT / "data" / "clean", backup)
        print(f"Backed up data/clean to {backup.relative_to(ROOT)}")

    added, skipped, review = 0, 0, 0
    rows = []
    for e in events:
        show_date = e["timezoneStart"][:10]
        if show_date in existing:
            skipped += 1
            print(f"  skip {show_date}: already in the archive")
            continue
        show = build_show(e, parser, store) if not args.dry_run else None
        if args.dry_run:
            result = parser.parse(plain(e.get("summary")), plain(e.get("longDescription")) or plain(e.get("shortDescription")), show_date)
            names = ", ".join(("*" if a.is_headliner else "") + a.name for a in result.artists)
            flag = "  REVIEW" if result.needs_review else ""
            print(f"  {show_date} [{result.event_type}] {plain(e.get('summary'))[:60]}  ->  {names}{flag}")
            continue
        store.add_show(show)
        added += 1
        review += show.needs_review
        names = ", ".join(store.get_artist(sa.artist_id).name for sa in show.artists)
        print(f"  add  {show_date} [{show.event_type}] {names or show.title}{'  (needs review)' if show.needs_review else ''}")
        rows.append((show_date, show.event_type, names or show.title, (show.review_notes or "yes") if show.needs_review else ""))

    set_output("added", added)
    if args.dry_run:
        print("\nDry run: nothing saved.")
        return 0
    if not added:
        print(f"\nNothing new (skipped {skipped} already in the archive).")
        return 0
    store.save()
    print(f"\nAdded {added} shows, skipped {skipped}, {review} flagged for review in the admin tool.")
    print("Next: python export_website_data.py")
    if args.summary:
        write_summary(Path(args.summary), rows, review)
    return 0


def set_output(name: str, value) -> None:
    """Pass a value to later GitHub Actions steps (no-op outside Actions)."""
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"{name}={value}\n")


def write_summary(path: Path, rows: list, review: int) -> None:
    md = "Shows from Velour's calendar feed (`tools/import_eventcalendar.py`), parsed by Claude.\n\n"
    if review:
        md += f"**{review} flagged for review.** Check them in the admin tool, or fix names in this PR before merging.\n\n"
    md += "| Date | Type | Artists | Review |\n|---|---|---|---|\n"
    for d, kind, names, why in rows:
        md += f"| {d} | {kind} | {names.replace('|', '/')} | {why.replace('|', '/')} |\n"
    md += "\nMerging updates the live site. Close without merging to skip these.\n"
    path.write_text(md)


if __name__ == "__main__":
    sys.exit(main())
