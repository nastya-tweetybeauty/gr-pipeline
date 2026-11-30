#!/usr/bin/env python3
"""
Bulk triage of the Approved backlog (approved before the migration, not live in SellerSnap) — Nastya 2026-11-30.

Buckets (same data the app shows: Keepa / Apify figures + ROI in Decisions):
  take      selling (rank drops ≥ 1), supplier we can buy from, ROI ≥ market min, ROI ≤ 100%  → Listing status «Taken» (→ To list)
  review    ROI > 100% (likely size / Buy Box mismatch) · ROI within 5 pp below min · no Buy Box and no sellers but
            rank drops ≥ 1 (demand, no competition) · AU with ROI ≥ min but BSR > 50k · Amazon holds the Buy Box  → left in the backlog, comment added
  drop      no listing now → «No listing» · no Buy Box and no drops / 0 drops → «Low sales» · ROI < min → «Low ROI» ·
            no supplier we can buy from → «Few suppliers»  → Decision «no» with the reason's reopen trigger
  wait      no Keepa / Apify data yet → untouched

Usage: python3 sources/backlog_triage.py [--eans take|review|both] [--apply]
  --eans   print the EANs of a bucket (to refresh Keepa for them first) and stop
  --apply  write to the sheet (default: preview only)
"""
import argparse
import collections
import csv
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PIPE = os.path.dirname(HERE)
sys.path.insert(0, PIPE)
import gr_data as g  # noqa: E402

REVIEW_GAP = 5          # pp below the market min still worth a look
ROI_SUSPECT = 100       # % — above this the match is probably wrong
AU_BSR_OK = 50000       # Amazon AU has no rank-drop data (Apify); BSR in Beauty ≤ 50k = sells regularly


def num(v):
    m = re.search(r"-?\d+(?:[.,]\d+)?", str(v or ""))
    return float(m.group(0).replace(",", ".")) if m else None


def triggers():
    m = {}
    with open(os.path.join(PIPE, "reason_map.csv"), newline="") as f:
        for r in csv.DictReader(f):
            m.setdefault(r["new_reason"], r["reopen_trigger"])
    return m


def bucket(x, best):
    kc = x.get("Keepa checked") or ""
    drops, roi, thr = num(x.get("Rank drops 30d")), num(x.get("ROI")), num(x.get("Min ROI"))
    au = x["Market"] == "AU"
    if not kc:
        return "wait", "no Keepa / Apify data"
    if "no listing" in kc:
        return "drop", "No listing"
    if not x.get("Buy Box"):
        if (drops or 0) > 0 and not au:
            return "review", "no Buy Box and no sellers, but rank drops — demand without competition"
        return "drop", "Low sales"
    if not au and not drops:
        return "drop", "Low sales"
    if x["EAN"] not in best:
        return "drop", "Few suppliers"
    if roi is None or thr is None:
        return "wait", "ROI not calculated"
    if roi < thr:
        return ("review", f"ROI {roi:.1f}% just below min {thr:.0f}%") if roi >= thr - REVIEW_GAP else ("drop", "Low ROI")
    if roi > ROI_SUSPECT:
        return "review", f"ROI {roi:.0f}% looks too high — check size / Buy Box match"
    if "AMAZON SELLS" in kc:
        return "review", "Amazon itself holds the Buy Box"
    if au and not drops:
        bsr = num(x.get("BSR"))
        if bsr and bsr <= AU_BSR_OK:
            return "take", f"AU: ROI {roi:.1f}% ≥ min {thr:.0f}%, BSR {bsr:.0f}"
        return "review", "AU: ROI ≥ min but weak sales signal (BSR " + (f"{bsr:.0f}" if bsr else "—") + ")"
    return "take", f"ROI {roi:.1f}% ≥ min {thr:.0f}%"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--eans", choices=["take", "review", "both"])
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    today = g.today()
    d = g.read_all(("Decisions", "Offers", "Catalog", "Products"))
    live = g.live_set(d["Catalog"]["rows"])
    head, rows = d["Decisions"]["head"], d["Decisions"]["rows"]
    prods = {p["EAN"]: p for p in d["Products"]["rows"]}
    best = {}
    for o in d["Offers"]["rows"]:
        p = num(o["Price, € excl VAT"])
        if o["Can buy"] == "yes" and p and (o["EAN"] not in best or p < best[o["EAN"]]):
            best[o["EAN"]] = p
    backlog = [x for x in rows if g.is_backlog(x, live) and x.get("Listing status") not in ("Taken", "Listing created")]
    res = [(x, *bucket(x, best)) for x in backlog]

    if a.eans:
        want = {"take", "review"} if a.eans == "both" else {a.eans}
        print(" ".join(sorted({x["EAN"] for x, b, _ in res if b in want and x["Market"] != "AU"})))
        return

    cnt = collections.Counter((b, why if b == "drop" else why.split(" ")[0] if b != "review" else why.split(" —")[0][:40]) for x, b, why in res)
    print(f"backlog: {len(backlog)}")
    for b in ("take", "review", "drop", "wait"):
        sub = [(x, w) for x, bb, w in res if bb == b]
        print(f"\n{b.upper()} · {len(sub)} · " + str(dict(collections.Counter(x['Market'] for x, _ in sub))))
        for k, v in collections.Counter(w if b == "drop" else re.sub(r"[\d.]+%?", "#", w) for _, w in sub).most_common():
            print(f"   {v:4d}  {k}")
    if not a.apply:
        print("\npreview only — run with --apply to write")
        return

    trig = triggers()
    head = g.ensure_cols("Decisions", head, ["Listing status", "Listing status date"])
    data = []

    def put(x, k, v):
        data.append({"range": f"'Decisions'!{g.col(head.index(k))}{x['_row']}", "values": [[v]]})

    for x, b, why in res:
        old = (x.get("Comment") or "").strip()
        if b == "take":
            put(x, "Listing status", "Taken")
            put(x, "Listing status date", today)
            put(x, "Comment", (old + "\n" if old else "") + f"{today}: backlog triage → To list ({why})")
        elif b == "drop":
            put(x, "Decision", "no")
            put(x, "Reason", why)
            put(x, "Reopen trigger", trig.get(why, "—"))
            put(x, "Decided", today)
            put(x, "By", g.USER)
            put(x, "Comment", (old + "\n" if old else "") + f"{today}: dropped in backlog triage (was yes / {x.get('Reason')})")
        elif b == "review":
            put(x, "Comment", (old + "\n" if old else "") + f"{today}: backlog triage — review: {why}")
    for i in range(0, len(data), 500):
        g.svc().spreadsheets().values().batchUpdate(spreadsheetId=g.SID, body={"valueInputOption": "RAW", "data": data[i:i + 500]}).execute()
    print(f"\nwritten: {len(data)} cells")


if __name__ == "__main__":
    main()
