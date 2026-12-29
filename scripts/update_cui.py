#!/usr/bin/env python3
"""Weekly SAM.gov CUI / NIST SP 800-171 tracker.

Streams the same public Contract Opportunities bulk CSVs as update.py (no API key), keeps notices posted
on/after START_DATE whose title or description names the GSA CUI guide, NIST SP 800-171 or 800-172, GSA's
IT security guide or CUI, records which revision of 800-171 the notice names, and writes
data/cui_notices.csv and docs/cui.json.

Every run rebuilds from the full files, so a notice that drops the language drops out. If any file can't
be read the run fails and the last good outputs stay: a partial count is never published.

  python scripts/update_cui.py
  python scripts/update_cui.py --since 2026-06-01 --file some.csv --out /tmp/x   # try it on a local file
"""
import argparse
import collections
import csv
import datetime as dt
import html
import io
import json
import os
import re
import sys
import urllib.request

START_DATE = "2026-01-05"  # GSA CIO-IT Security-21-112 Rev 1 issued
PERIODS = [
    {"id": "guide", "start": START_DATE, "label": "GSA CUI guide revised",
     "note": "CIO-IT Security-21-112 Revision 1 moves GSA to 800-171 Rev 3",
     "source": "https://www.gsa.gov/system/files/Protecting-Controlled-Unclassified-Information-%28CUI%29-in-Nonfederal-Systems-and-Organizations-Process-%5BCIO-IT-Security-21-112-Rev-1%5D.pdf"},
    {"id": "far", "start": "2026-06-23", "label": "FAR CUI rule proposed",
     "note": "FAR Case 2026-001 (91 FR 37550) proposes 800-171 Rev 3 government-wide; not final",
     "source": "https://www.federalregister.gov/citation/91-FR-37550"},
]
BASE = "https://sam.gov/api/prod/fileextractservices/v1/api/download/Contract%20Opportunities"
CURRENT_URL = f"{BASE}/datagov/ContractOpportunitiesFullCSV.csv?privacy=Public"
ARCHIVE_URL = BASE + "/Archived%20Data/FY{fy}_archived_opportunities.csv?privacy=Public"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

csv.field_size_limit(2**31 - 1)

D = r"[-\u2010-\u2015]"
N171 = rf"800\s?{D}\s?171A?"
REVW = r"(?:rev(?:ision)?\b\.?\s*|r)"
# What may stand between "800-171" and its revision: the document's own title, a date or note in
# parentheses, or a word or two such as "security requirements". Any other text means the revision may
# belong to something else (a drawing, a statement of work, another standard), so it isn't counted.
TITLE = (r"(?:\W{1,4}Protecting\s+(?:Controlled Unclassified Information|CUI)(?:\s*\(CUI\))?"
         r"\s+in\s+Non-?federal(?:\s+Information)?\s+Systems(?:\s+and\s+Organizations)?)?")
PAREN = r"(?:\s*\((?![^)]*\brev)[^)]{0,40}\))?"
FILL = r"(?:\W{1,3}(?:security|requirements?|standards?|controls?|version|dated|current))*"
REV_AFTER = re.compile(
    N171 + TITLE + PAREN + FILL + r"\W{0,4}" + REVW + r"([1-9])\b"
    # "Rev 2 or Rev 3", "Revision 2 and 3"
    r"(?:(?:\s*,)?\s*(?:/|&|and/or|and|or)\s*(?:rev(?:ision)?\b\.?\s*|r)?([1-9])\b(?!\s?[-\u2010-\u2015.]\s?\d|\s+CFR))?", re.I)
REV_BEFORE = re.compile(
    r"\brev(?:ision)?\b\.?\s*([1-9])\s+(?:of|to)\s+(?:the\s+)?(?:NIST\s+)?(?:SP\s+|special publication\s+)?" + N171, re.I)
RX = {
    "guide": re.compile(rf"\b21\s?{D}\s?112\b(?=.{{0,200}}(?:CUI|controlled unclassified|nonfederal))"
                        r"|(?:CIO[- ]IT|IT) Security\W{0,3}21\W{1,3}112", re.I | re.S),
    "n171": re.compile(N171, re.I),
    "n172": re.compile(rf"800\s?{D}\s?172", re.I),
    "gsa_it": re.compile(r"(?:CIO[- ]IT|IT) Security\W{0,3}09\W{1,3}48", re.I),
    "cui": re.compile(r"\bCUI\b|controlled unclassified information", re.I),
}
CMMC = re.compile(r"\bCMMC\b|cybersecurity maturity model", re.I)
BUCKETS = ["GSA CUI guide", "800-171 Rev 3", "800-171, other revision", "800-171, no revision stated",
           "800-172 only", "GSA IT guide 09-48 only", "CUI, no standard named"]
FIELDS = ["NoticeId", "Bucket", "Revisions", "CMMC", "Civilian", "PostedDate", "Type", "ResponseDeadLine", "Active",
          "Agency", "SubTier", "Office", "Title", "SolNumber", "NAICS", "SetAside", "Awardee", "AwardAmount",
          "OpportunityKey", "Link", "Snippet"]
JSON_FIELDS = [f for f in FIELDS if f not in ("Office", "NAICS", "SetAside", "Link")]


def clean(t):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(t or ""))).strip()


def classify(text):
    """(bucket, revisions, snippet), or None if the text has none of the language."""
    found = list(REV_AFTER.finditer(text)) + list(REV_BEFORE.finditer(text))
    revs = {g for m in found for g in m.groups() if g}
    if RX["guide"].search(text): b, m = 0, RX["guide"].search(text)
    elif "3" in revs: b, m = 1, next(m for m in found if "3" in m.groups())
    elif revs: b, m = 2, found[0]
    elif RX["n171"].search(text): b, m = 3, RX["n171"].search(text)
    elif RX["n172"].search(text): b, m = 4, RX["n172"].search(text)
    elif RX["gsa_it"].search(text): b, m = 5, RX["gsa_it"].search(text)
    elif RX["cui"].search(text): b, m = 6, RX["cui"].search(text)
    else: return None
    return BUCKETS[b], ";".join(sorted(revs)), text[max(0, m.start() - 140):m.start() + 220]


def rows(src, label):
    if src.startswith("http"):
        req = urllib.request.Request(src, headers={"User-Agent": "sam-cui-tracker (github.com/khanssen)"})
        raw = urllib.request.urlopen(req, timeout=600)
    else:
        raw = open(src, "rb")
    n = 0
    with raw:
        rd = csv.DictReader(io.TextIOWrapper(raw, encoding="cp1252", errors="replace", newline=""))
        if not {"NoticeId", "Description", "PostedDate"} <= set(rd.fieldnames or []):
            raise RuntimeError(f"{label}: not the expected SAM.gov file")
        for r in rd:
            n += 1
            yield r
    if not n:
        raise RuntimeError(f"{label}: no rows")
    print(f"{label}: scanned {n:,} rows", file=sys.stderr)


def collect(sources, since):
    hits, awards = {}, {}
    for url, label in sources:
        for r in rows(url, label):
            sol, agency = (r.get("Sol#") or "").strip(), r.get("Department/Ind.Agency") or ""
            if sol and (r.get("Awardee") or "").strip():
                awards[(sol.upper(), agency)] = (clean(r["Awardee"]), (r.get("Award$") or "").strip())
            if (r.get("PostedDate") or "")[:10] < since:
                continue
            nid = r["NoticeId"]
            text = clean((r.get("Title") or "") + " . " + (r.get("Description") or ""))
            c = classify(text)
            if not c:
                hits.pop(nid, None)  # a later version of the notice dropped the language
                continue
            hits[nid] = {
                "NoticeId": nid, "Bucket": c[0], "Revisions": c[1], "Snippet": c[2],
                "CMMC": "Y" if CMMC.search(text) else "", "Civilian": "" if "DEFENSE" in agency.upper() else "Y",
                "PostedDate": r["PostedDate"][:10], "Type": r.get("Type") or "",
                "ResponseDeadLine": (r.get("ResponseDeadLine") or "")[:10], "Active": r.get("Active") or "",
                "Agency": agency, "SubTier": r.get("Sub-Tier") or "", "Office": r.get("Office") or "",
                "Title": clean(r.get("Title")), "SolNumber": sol, "NAICS": r.get("NaicsCode") or "",
                "SetAside": r.get("SetAside") or "", "Link": f"https://sam.gov/opp/{nid}/view",
                "OpportunityKey": (sol.upper() or nid) + "|" + agency}
    for h in hits.values():
        h["Awardee"], h["AwardAmount"] = awards.get((h["SolNumber"].upper(), h["Agency"]), ("", ""))
    return sorted(hits.values(), key=lambda h: (h["PostedDate"], h["NoticeId"]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default=START_DATE)
    ap.add_argument("--file", action="append", help="read this CSV instead of downloading (repeatable)")
    ap.add_argument("--out", default=ROOT, help="folder holding data/ and docs/")
    a = ap.parse_args()
    fy = lambda d: d.year + (d.month >= 10)
    if a.file:
        sources = [(f, f) for f in a.file]
    else:  # current file last, so current versions win
        sources = [(ARCHIVE_URL.format(fy=y), f"FY{y} archive")
                   for y in range(fy(dt.date.fromisoformat(a.since)), fy(dt.date.today()) + 1)] + [(CURRENT_URL, "current")]
    recs = collect(sources, a.since)
    if not recs:
        sys.exit("No matching notices; outputs left alone.")

    for d in ("data", "docs"):
        os.makedirs(os.path.join(a.out, d), exist_ok=True)
    with open(os.path.join(a.out, "data", "cui_notices.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, FIELDS)
        w.writeheader()
        w.writerows(recs)
    # the page doesn't need a snippet for notices that only say "CUI"; they're the bulk, and the CSV has them
    slim = lambda r, k: "" if k == "Snippet" and r["Bucket"] == BUCKETS[-1] else r[k]
    path = os.path.join(a.out, "docs", "cui.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"), "startDate": a.since,
                   "periods": PERIODS, "buckets": BUCKETS, "fields": JSON_FIELDS,
                   "rows": [[slim(r, k) for k in JSON_FIELDS] for r in recs]}, fh, separators=(",", ":"), ensure_ascii=False)

    rank = {b: i for i, b in enumerate(BUCKETS)}
    opps = {}
    for r in recs:
        o = opps.setdefault(r["OpportunityKey"], r)
        if rank[r["Bucket"]] < rank[o["Bucket"]]:
            opps[r["OpportunityKey"]] = r
    n = collections.Counter((r["Bucket"], r["Civilian"]) for r in opps.values())
    print(f"{len(recs):,} notices, {len(opps):,} opportunities, cui.json {os.path.getsize(path) / 1e6:.1f} MB")
    for b in BUCKETS:
        print(f"  {b:30}{n[b, 'Y'] + n[b, '']:>7,}  ({n[b, 'Y']:,} civilian)")


if __name__ == "__main__":
    main()
