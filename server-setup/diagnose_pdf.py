"""
diagnose_pdf.py - why do Dublin City PDF downloads return HTTP 403?

Read-only: fetches one meeting page and one PDF a few different ways and reports
what the council's site answers. Uses the index.json that pc_update.py downloaded.
"""
import json
import os
import re

import requests

WORK = os.path.join(os.path.expanduser("~"), "council-crawl")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA,
           "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
           "Accept-Language": "en-IE,en;q=0.9"}


def show(label, r):
    body = r.content[:300]
    kind = "PDF" if body.startswith(b"%PDF") else ("HTML" if b"<" in body[:50] else "other")
    hints = [h for h in ("cf-ray", "cf-mitigated", "server", "content-type") if h in r.headers]
    print(f"{label:<42} HTTP {r.status_code}  {kind}  " + "  ".join(f"{h}={r.headers[h]}" for h in hints))
    if kind == "HTML" and r.status_code != 200:
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text))[:200]
        print(f"{'':<42} page says: {text}")


data = json.load(open(os.path.join(WORK, "index.json"), encoding="utf-8"))
docs = [d for d in data["documents"] if "dublincity.ie" in d.get("url", "")]
old = docs[-1]  # the most recently added document: downloaded fine before
pdf = old["url"]
meeting = f"https://councilmeetings.dublincity.ie/ieListDocuments.aspx?MId={old['meeting_id']}"
print(f"Test PDF:     {pdf}\nTest meeting: {meeting}\n")

show("1. meeting page (plain)", requests.get(meeting, headers=HEADERS, timeout=60))
show("2. PDF (plain, like the old crawler)", requests.get(pdf, headers=HEADERS, timeout=60))
show("3. PDF with Referer: meeting page", requests.get(pdf, headers=dict(HEADERS, Referer=meeting), timeout=60))
s = requests.Session()
s.headers.update(HEADERS)
s.get(meeting, timeout=60)
show("4. PDF after visiting meeting (cookies)", s.get(pdf, headers={"Referer": meeting}, timeout=60))
show("5. PDF with Accept: application/pdf",
     requests.get(pdf, headers=dict(HEADERS, Accept="application/pdf,*/*"), timeout=60))
print("\nDone. Nothing was changed.")
