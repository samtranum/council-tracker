"""
council_crawler.py - keeps the council document archive up to date, on the server
==================================================================================

Runs every night (council-crawl.timer). For each council it:
  1. lists the council's committees and their meetings (Modern.gov),
  2. fills in "council" and "committee_name" on documents that are missing them,
  3. downloads PDFs from meetings it hasn't crawled yet, extracts the text and adds
     them to the index, and re-checks meetings from the last 90 days for documents
     added later (e.g. minutes),
  4. saves the index safely (search page and Claude connector pick it up at once).

Usage (as root, on the server):
    python council_crawler.py --check          # can the server reach the council sites?
    python council_crawler.py                  # normal run (what the timer does)
    python council_crawler.py --full           # also read full meeting history (first run / backfill)
    python council_crawler.py --council dcc    # only one council

Based on crawler.py from council-document-search; changes: runs on the server
(no upload step), writes the index atomically, never marks a meeting as crawled
when it timed out, records council and committee on every document.
"""

import argparse
try:
    import fcntl  # not available on Windows
except ImportError:
    fcntl = None
import json
import os
import re
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

import logging
logging.getLogger("pypdf").setLevel(logging.ERROR)  # hide harmless 'Multiple definitions...' warnings

BASE_DIR = os.environ.get("COUNCIL_BASE_DIR", "/opt/dcc-search")

# Councils to crawl. "enabled": False skips it unless named with --council.
COUNCILS = {
    "dcc": {
        "name": "Dublin City Council",
        "base_url": "https://councilmeetings.dublincity.ie",
        "index": os.path.join(BASE_DIR, "index.json"),
        "data_dir": os.path.join(BASE_DIR, "data"),
        "enabled": True,
    },
    "fingal": {
        "name": "Fingal County Council",
        "base_url": "https://fingal.moderngov.co.uk",
        "index": os.path.join(BASE_DIR, "index-fingal.json"),
        "data_dir": os.path.join(BASE_DIR, "data-fingal"),
        "enabled": os.environ.get("CRAWL_FINGAL", "0") == "1",
    },
}

PAGE_PAUSE = float(os.environ.get("CRAWL_PAGE_PAUSE", "4"))
PDF_PAUSE = float(os.environ.get("CRAWL_PDF_PAUSE", "5"))
MAX_CONSECUTIVE_FAILURES = 15
MAX_REFUSED_DOWNLOADS = 6
RECHECK_DAYS = 90
MAX_PDF_BYTES = 80 * 1024 * 1024

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IE,en;q=0.9",
}
MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}

session = requests.Session()
session.headers.update(HEADERS)


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def get(url, timeout=45):
    """GET with one retry. Returns a Response with status 200, or None."""
    for attempt in range(2):
        try:
            r = session.get(url, timeout=timeout)
            if r.status_code == 200:
                return r
            log(f"  HTTP {r.status_code} for {url}")
            if r.status_code in (403, 404):
                return None
        except requests.RequestException as e:
            log(f"  {type(e).__name__} for {url}")
        time.sleep(10 * (attempt + 1))
    return None


def clean(text):
    """Tidy whitespace, including non-breaking spaces."""
    return " ".join((text or "").split())


def soup_of(r):
    """Parse HTML with the right character set (avoids '2026Â 3.00 pm')."""
    if "charset" in r.headers.get("content-type", "").lower():
        return BeautifulSoup(r.text, "html.parser")
    return BeautifulSoup(r.content, "html.parser")   # let BeautifulSoup detect it


class DownloadFailed(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.refused = status in (401, 403)


def meeting_date(title):
    m = re.search(r"(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\s+(\d{4})", title or "", re.I)
    if not m:
        return None
    try:
        return date(int(m.group(3)), MONTHS[m.group(2).lower()[:3]], int(m.group(1)))
    except ValueError:
        return None


# -------------------------------------------------------------------
# Index file
# -------------------------------------------------------------------
def load_index(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = {}
    data.setdefault("documents", [])
    data.setdefault("crawled_meetings", [])
    return data


def save_index(path, data):
    """Write to a temporary file, then swap it in, so readers never see half a file."""
    folder = os.path.dirname(path)
    st = os.stat(path) if os.path.exists(path) else None
    fd, tmp = tempfile.mkstemp(prefix=".index-", suffix=".json", dir=folder)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    if st:
        os.chmod(tmp, st.st_mode & 0o777)
        if hasattr(os, "chown"):
            try:
                os.chown(tmp, st.st_uid, st.st_gid)
            except PermissionError:
                pass
    else:
        os.chmod(tmp, 0o644)
    os.replace(tmp, path)


# -------------------------------------------------------------------
# Modern.gov discovery (same pages crawler.py reads)
# -------------------------------------------------------------------
def discover_committees(base):
    r = get(f"{base}/ieDocHome.aspx?bcr=1")
    if not r:
        return []
    soup = soup_of(r)
    committees, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        m = re.search(r"CId=(\d+)", href)
        if m and "MId=" not in href and m.group(1) not in seen:
            name = clean(a.get_text(" "))
            if name:
                seen.add(m.group(1))
                committees.append({"id": m.group(1), "name": name})
    return committees


def list_meetings(base, committee, full_history):
    """Meetings of one committee. Without full_history, only the first (most recent) page."""
    meetings, seen = [], set()
    url = f"{base}/ieListMeetings.aspx?CId={committee['id']}&Year=0"
    while url:
        r = get(url)
        if not r:
            break
        soup = soup_of(r)
        for a in soup.find_all("a", href=True):
            m = re.search(r"MId=(\d+)", a["href"])
            if m and m.group(1) not in seen:
                seen.add(m.group(1))
                meetings.append({"id": m.group(1), "title": clean(a.get_text(" ")),
                                 "committee_id": committee["id"], "committee_name": committee["name"]})
        url = None
        if full_history:
            for a in soup.find_all("a", href=True):
                if "earlier" in a.get_text(strip=True).lower() and "Act=earlier" in a["href"]:
                    url = urljoin(base + "/", a["href"])
                    break
        time.sleep(PAGE_PAUSE)
    return meetings


def list_pdfs(base, meeting):
    page = f"{base}/ieListDocuments.aspx?CId={meeting['committee_id']}&MId={meeting['id']}"
    r = get(page)
    if r is None:
        return None
    meeting["page_url"] = page   # PDFs are requested "from" this page, as a browser does
    soup = soup_of(r)
    pdfs, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.lower().split("?")[0].endswith(".pdf"):
            full = urljoin(base + "/", href)
            if full not in seen:
                seen.add(full)
                pdfs.append({"url": full, "title": clean(a.get_text(" ")) or os.path.basename(href)})
    return pdfs


def extract_text(path):
    import pypdf
    try:
        reader = pypdf.PdfReader(path)
        return "\n".join((p.extract_text() or "") for p in reader.pages)
    except Exception as e:
        log(f"  text extraction failed: {e}")
        return ""


def fetch_pdf(pdf, meeting, council, data_dir, taken):
    """Download one PDF and return a new index record, or None.

    The text is written under data_dir; the index records it under
    council["record_data_dir"] (the server's folder when crawling from a PC).
    `taken` holds 'meeting_id/filename' already used, so nothing is overwritten.
    """
    safe = re.sub(r"[^\w\-_.]", "_", pdf["title"])[:80] or "document"
    folder = os.path.join(data_dir, f"meeting_{meeting['id']}")
    os.makedirs(folder, exist_ok=True)
    fname, n = safe + ".txt", 2
    while f"{meeting['id']}/{fname}" in taken or os.path.exists(os.path.join(folder, fname)):
        fname = f"{safe}_{n}.txt"
        n += 1
    local_path = os.path.join(folder, fname)
    record_dir = council.get("record_data_dir") or data_dir
    txt_path = f"{record_dir.rstrip('/')}/meeting_{meeting['id']}/{fname}"
    try:
        r = session.get(pdf["url"], timeout=120, stream=True,
                        headers={"Referer": meeting.get("page_url", pdf["url"])})
        if r.status_code != 200:
            log(f"  PDF HTTP {r.status_code}: {pdf['title'][:60]}")
            raise DownloadFailed(r.status_code)
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            size = 0
            for chunk in r.iter_content(65536):
                size += len(chunk)
                if size > MAX_PDF_BYTES:
                    break
                tmp.write(chunk)
            tmp_path = tmp.name
        if size > MAX_PDF_BYTES:
            os.remove(tmp_path)
            log(f"  skipped (over {MAX_PDF_BYTES // 1048576} MB): {pdf['title'][:60]}")
            return None
        text = extract_text(tmp_path)
        os.remove(tmp_path)
    except requests.RequestException as e:
        log(f"  PDF download failed ({type(e).__name__}): {pdf['title'][:60]}")
        raise DownloadFailed(0)
    if not text.strip():
        log(f"  no text (probably a scanned image): {pdf['title'][:60]}")
        return None
    with open(local_path, "w", encoding="utf-8") as f:
        f.write(text)
    taken.add(f"{meeting['id']}/{fname}")
    return {
        "url": pdf["url"],
        "title": pdf["title"],
        "meeting_title": meeting["title"],
        "committee_name": meeting["committee_name"],
        "meeting_id": meeting["id"],
        "committee_id": meeting["committee_id"],
        "council": council["name"],
        "txt_path": txt_path,
        "indexed_at": datetime.now().isoformat(timespec="seconds"),
    }


# -------------------------------------------------------------------
# One council
# -------------------------------------------------------------------
def crawl_council(slug, council, full_history, check_only=False):
    base = council["base_url"]
    log(f"=== {council['name']} ({base}) ===")
    committees = discover_committees(base)
    log(f"Found {len(committees)} committees")
    if not committees:
        log("Could not read the committee list - the site may be down or blocking this server.")
        return False
    if check_only:
        meetings = list_meetings(base, committees[0], False)
        log(f"OK: '{committees[0]['name']}' lists {len(meetings)} meetings, e.g. "
            f"{meetings[0]['title'] if meetings else '-'}")
        return True

    index_path = council["index"]
    data = load_index(index_path)
    docs = data["documents"]
    crawled = set(str(m) for m in data["crawled_meetings"])
    log(f"Index: {len(docs)} documents, {len(crawled)} meetings crawled")

    # Read full history if any of our documents still lack a committee (one-off backfill).
    host = urlsplit(base).netloc
    ours = [d for d in docs if urlsplit(d.get("url", "")).netloc == host]
    missing = sum(1 for d in ours if not d.get("committee_name"))
    backfilled = data.get("committee_backfill_done", False)
    if missing and not full_history and not backfilled:
        log(f"{missing} documents have no committee name - reading full meeting history to fill them in")
        full_history = True
    if not full_history and not data.get("history_complete", False):
        log("Older meetings not all collected yet - reading full meeting history")
        full_history = True

    meetings = {}
    for i, c in enumerate(committees, 1):
        for m in list_meetings(base, c, full_history):
            meetings.setdefault(m["id"], m)
        if i % 10 == 0:
            log(f"  listed {i}/{len(committees)} committees, {len(meetings)} meetings so far")
    log(f"Listed {len(meetings)} meetings")

    # Backfill council and committee on existing documents.
    filled_council = filled_committee = 0
    for d in ours:
        if d.get("council") != council["name"]:
            d["council"] = council["name"]
            filled_council += 1
        m = meetings.get(str(d.get("meeting_id", "")))
        if m and not d.get("committee_name"):
            d["committee_name"] = m["committee_name"]
            d["committee_id"] = m["committee_id"]
            filled_committee += 1
    if full_history:
        data["committee_backfill_done"] = True
    still_missing = sum(1 for d in ours if not d.get("committee_name"))
    save_index(index_path, data)
    log(f"Filled in council on {filled_council} and committee on {filled_committee} documents"
        f" ({still_missing} still without a committee)")

    # Which meetings to (re)visit: never crawled, or recent ones that may have new papers.
    today = date.today()
    todo = []
    for m in meetings.values():
        d = meeting_date(m["title"])
        if m["id"] not in crawled:
            todo.append(m)
        elif d and today - timedelta(days=RECHECK_DAYS) <= d <= today + timedelta(days=30):
            todo.append(m)
    todo.sort(key=lambda m: meeting_date(m["title"]) or date.min, reverse=True)
    log(f"{len(todo)} meetings to check")

    # PDFs with no readable text (scans, empty files) are remembered, so they are
    # not downloaded again on every re-check; they're also the list for OCR later.
    no_text = data.setdefault("no_text_documents", [])
    known_urls = {d.get("url") for d in docs} | {d.get("url") for d in no_text}
    taken = {f"{d.get('meeting_id')}/" + (d.get("txt_path") or "").replace("\\", "/").split("/")[-1] for d in docs}
    # The batch limit counts only never-collected meetings; re-checks of recent
    # meetings (for late papers) always happen and don't use up the batch.
    max_meetings = int(council.get("max_meetings") or os.environ.get("CRAWL_MAX_MEETINGS") or 0)
    uncollected = [m for m in todo if m["id"] not in crawled]
    backlog_after_run = []
    if max_meetings and len(uncollected) > max_meetings:
        log(f"Collecting the newest {max_meetings} of {len(uncollected)} uncollected meetings this run")
        backlog_after_run = uncollected[max_meetings:]
        skip = {m["id"] for m in backlog_after_run}
        todo = [m for m in todo if m["id"] not in skip]
    new_docs = failures = refused = 0
    stop = False
    for m in todo:
        if failures >= MAX_CONSECUTIVE_FAILURES:
            log(f"Stopping: {failures} failures in a row - the site may be down. Will retry next run.")
            break
        if stop:
            break
        pdfs = list_pdfs(base, m)
        time.sleep(PAGE_PAUSE)
        if pdfs is None:
            failures += 1
            continue                      # not marked crawled, so it is retried next time
        failures = 0
        fresh = [p for p in pdfs if p["url"] not in known_urls]
        if fresh:
            log(f"{m['title']} | {m['committee_name']}: {len(fresh)} new PDF(s)")
        complete = True
        for p in fresh:
            try:
                rec = fetch_pdf(p, m, council, council["data_dir"], taken)
            except DownloadFailed as e:
                complete = False                # retry this meeting next run
                refused = refused + 1 if e.refused else refused
                if refused >= MAX_REFUSED_DOWNLOADS:
                    log(f"Stopping: {refused} downloads refused in a row - the council site is "
                        f"blocking downloads. Nothing more will be requested this run.")
                    stop = True
                    break
                time.sleep(PDF_PAUSE)
                continue
            refused = 0
            known_urls.add(p["url"])
            if not rec:
                no_text.append({"url": p["url"], "title": p["title"], "meeting_id": m["id"],
                                "meeting_title": m["title"], "committee_name": m["committee_name"],
                                "council": council["name"]})
            if rec:
                docs.append(rec)
                new_docs += 1
            time.sleep(PDF_PAUSE)
        if not complete:
            save_index(index_path, data)
            continue
        crawled.add(m["id"])
        data["crawled_meetings"] = sorted(crawled, key=lambda x: int(x) if x.isdigit() else 0)
        save_index(index_path, data)

    if full_history and not stop and failures == 0 and not backlog_after_run \
            and all(m["id"] in crawled for m in todo):
        if not data.get("history_complete"):
            log("All older meetings collected - later runs only check recent meetings")
        data["history_complete"] = True
        save_index(index_path, data)
    elif backlog_after_run:
        log(f"{len(backlog_after_run)} older meetings still to collect in later runs")
    log(f"Done: {new_docs} new documents; index now has {len(docs)}")
    council["new_documents"] = new_docs
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="only test that the council sites can be read")
    ap.add_argument("--full", action="store_true", help="read the full meeting history")
    ap.add_argument("--council", choices=sorted(COUNCILS), help="only this council")
    args = ap.parse_args()

    if fcntl:
        lock = open(os.path.join(BASE_DIR, ".crawler.lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("Another crawl is already running - exiting.")
            return 0

    ok = True
    for slug, council in COUNCILS.items():
        if args.council and slug != args.council:
            continue
        if not args.council and not council["enabled"]:
            log(f"Skipping {council['name']} (not enabled)")
            continue
        try:
            ok &= crawl_council(slug, council, args.full, args.check)
        except Exception as e:
            log(f"ERROR while crawling {council['name']}: {e!r}")
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
