#!/usr/bin/env python3
"""
One-off backfill (Nastya 2026-12-02): «no / Gated» decisions whose brand is now allowed in the Brand Approval Matrix
(both tabs, same rule as everywhere: brand_check) → refresh Keepa + ROI, then
  - no listing on the market now        → no / No listing
  - no sales (0 rank drops)             → no / Low sales
  - no supplier we can buy from         → no / Few suppliers
  - ROI more than 5 pp below the min    → no / Low ROI
  - brand closed on the market in our catalog (only Deactivated listings) → stays Gated
  - otherwise (selling, ROI ≥ min − 5, or ROI unknown e.g. AU) → reopened → Pending
The old decision/reason is kept in Comment. Daily from now on: apps_script/morning.gs runUngated_().

Usage: python3 sources/reopen_ungated.py [--apply]       (without --apply: preview, nothing written, no Keepa)
"""
import argparse
import collections
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PIPE = os.path.dirname(HERE)
sys.path.insert(0, PIPE)
sys.path.insert(0, HERE)
import gr_data as g                                            # noqa: E402
from keepa_new_asins import load_selling, brand_check, Catalog, _norm_brand   # noqa: E402
from gcp import load_catalog_gating                           # noqa: E402

REVIEW_GAP = 5


def num(v):
    m = re.search(r"-?\d+(?:[.,]\d+)?", str(v or ""))
    return float(m.group(0).replace(",", ".")) if m else None


def candidates():
    svc = g.svc()
    selling, matrix = load_selling(svc), load_catalog_gating(svc)
    d = g.read_all(("Decisions", "Products", "Catalog", "Offers"))
    prods = {p["EAN"]: p for p in d["Products"]["rows"]}
    cat = Catalog(d["Catalog"]["rows"], d["Products"]["rows"])
    out = []
    for x in d["Decisions"]["rows"]:
        if x.get("Show") != "yes" or x["Decision"] != "no" or x["Reason"] != "Gated":
            continue
        b = prods.get(x["EAN"], {}).get("Brand", "")
        if b and brand_check(b, x["Market"], selling, matrix)[0]:
            out.append((x, b, (_norm_brand(b), x["Market"]) in cat.blocked))
    return d, out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    today = g.today()
    d, cand = candidates()
    print(f"Gated decisions with the brand now allowed: {len(cand)} · " + str(dict(collections.Counter(x['Market'] for x, _, _ in cand))))
    print(f"  of them brand closed in our catalog on that market (stay Gated): {sum(1 for *_, c in cand if c)}")
    if not a.apply:
        print("preview only — run with --apply (refreshes Keepa + ROI, then writes)")
        return
    todo = [(x, b) for x, b, closed in cand if not closed]
    eans = sorted({x["EAN"] for x, _ in todo if x["Market"] != "AU"})
    py = sys.executable
    for i in range(0, len(eans), 150):                      # Keepa + ROI for exactly these EANs
        subprocess.run([py, os.path.join(HERE, "recheck_keepa.py"), "--ean", *eans[i:i + 150]], check=False)
        subprocess.run([py, os.path.join(HERE, "roi.py"), "--ean", *eans[i:i + 150]], check=False)

    d = g.read_all(("Decisions", "Offers"))
    rows = {r["_row"]: r for r in d["Decisions"]["rows"]}
    best = set()
    for o in d["Offers"]["rows"]:
        if o["Can buy"] == "yes" and num(o["Price, € excl VAT"]):
            best.add(o["EAN"])
    trig = g.reason_triggers()
    head = d["Decisions"]["head"]
    data, res = [], collections.Counter()

    def put(x, k, v):
        data.append({"range": f"'Decisions'!{g.col(head.index(k))}{x['_row']}", "values": [[v]]})

    for x0, b in todo:
        x = rows[x0["_row"]]
        kc = x.get("Keepa checked") or ""
        drops, roi, thr = num(x.get("Rank drops 30d")), num(x.get("ROI")), num(x.get("Min ROI"))
        au = x["Market"] == "AU"
        if "no listing" in kc:
            new = "No listing"
        elif not au and kc[:10] == today and not drops:
            new = "Low sales"
        elif x["EAN"] not in best:
            new = "Few suppliers"
        elif roi is not None and thr is not None and roi < thr - REVIEW_GAP:
            new = "Low ROI"
        else:
            new = ""                                          # reopen → Pending
        old = (x.get("Comment") or "").strip()
        note = f"{today}: brand {b} now allowed in the matrix ({x['Market']}) — " + (f"rechecked: {new}" if new else "reopened")
        put(x, "Comment", (old + "\n" if old else "") + note)
        if new:
            put(x, "Reason", new)
            put(x, "Reopen trigger", trig.get(new, "—"))
            put(x, "Decided", today)
        else:
            for k in ("Decision", "Reason", "Reopen trigger", "Recheck on"):
                put(x, k, "")
        res[new or "reopened → Pending"] += 1
    for i in range(0, len(data), 500):
        g.svc().spreadsheets().values().batchUpdate(spreadsheetId=g.SID, body={"valueInputOption": "RAW", "data": data[i:i + 500]}).execute()
    print("result:", dict(res))


if __name__ == "__main__":
    main()
