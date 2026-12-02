#!/usr/bin/env python3
"""
SellerSnap listing status for the Restock list only (Nastya 2026-12-02): Active / Out of Stock / Inactive / Archived.

Reads all listings of each shop through the SellerSnap Listings data endpoint (read-only, same Playwright session as the
tag script, Mac only), matches Restock decisions by SKU (BW1_/A1CA/A1UK/A1AU + EAN) or by EAN, and writes Decisions
columns «SS status» + «SS status date». Nothing is changed in SellerSnap. If a shop has a saved search on its Listings page
(it filters the endpoint), that shop is skipped with a message — the saved search is left as it is.

Usage: python3 sources/ss_status.py [--dry-run]
"""
import argparse
import collections
import datetime as dt
import os
import sys
import warnings

warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import gr_data as g                                     # noqa: E402
import ss_catalog as C                                  # noqa: E402
from playwright.sync_api import sync_playwright         # noqa: E402

RESTOCK = ("In catalog", "Ordered")


def fetch_all(page, shop):
    end = dt.date.today() - dt.timedelta(days=1)
    start = end - dt.timedelta(days=29)
    f = lambda d: d.strftime("%m/%d/%Y")
    out, pg, last, saved = [], 1, 1, ""
    while pg <= last:
        url = (f"https://app.sellersnap.io/listings/data/{shop}?page={pg}&per_page=500"
               "&listing_state=active_amazon,out_of_stock,inactive,archived&repricing_state=all&fulfillment_channel=all"
               "&buybox_availability=all&buybox_eligibility=all&inventory=all&search="
               f"&startDate={f(start)}&endDate={f(end)}"
               f"&startDatePrev={f(start - dt.timedelta(days=30))}&endDatePrev={f(start - dt.timedelta(days=1))}")
        r = page.request.get(url, headers={"X-Requested-With": "XMLHttpRequest"}, timeout=300000)
        if r.status != 200:
            raise RuntimeError(f"SellerSnap shop {shop} page {pg}: HTTP {r.status}")
        d = r.json()
        saved = ((d.get("listings_filters") or {}).get("search") or "").strip()
        if saved:
            return None, saved
        last = d.get("last_page") or 1
        out += d.get("data") or []
        pg += 1
    return out, ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    d = g.read_all(("Decisions", "Catalog"))
    live = g.live_set(d["Catalog"]["rows"])
    rs = [x for x in d["Decisions"]["rows"] if x.get("Show") == "yes" and x["Decision"] == "yes"
          and x.get("Listing status") in RESTOCK and (x["EAN"], x["Market"]) not in live]
    need = collections.defaultdict(list)
    for x in rs:
        need[x["Market"]].append(x)
    print(f"Restock rows: {len(rs)} · " + str({k: len(v) for k, v in need.items()}))
    found = {}
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(user_data_dir=str(C.S.PROFILE_DIR), headless=True)
        page = ctx.new_page()
        C.S.login_sellersnap(page, C.S.USERNAME, C.S.PASSWORD)
        for mk, shop in C.SHOPS.items():
            if not need.get(mk):
                continue
            C.S.switch_market(page, shop)
            raw, saved = fetch_all(page, shop)
            if raw is None:
                print(f"[{mk}] skipped: the Listings page has a saved search «{saved}» — clear it in SellerSnap and rerun")
                continue
            by_sku, by_ean = {}, collections.defaultdict(list)
            for r in raw:
                x = C.parse(r)
                if x["SKU"]:
                    by_sku[x["SKU"].upper()] = x["State"]
                    e = C.ean_from_sku(x["SKU"])
                    if e:
                        by_ean[e].append(x["State"])
            pref = {"US": "BW1_", "CA": "A1CA", "UK": "A1UK", "AU": "A1AU"}[mk]
            rank = ["Active", "Out of Stock", "Inactive", "Archived"]
            for x in need[mk]:
                st = by_sku.get((pref + x["EAN"]).upper())
                if not st and by_ean.get(x["EAN"]):
                    st = sorted(by_ean[x["EAN"]], key=lambda s: rank.index(s) if s in rank else 9)[0]
                found[x["_row"]] = st or "not in SellerSnap"
            print(f"[{mk}] listings read: {len(raw)} · restock statuses: "
                  + str(dict(collections.Counter(found[x['_row']] for x in need[mk]))))
        ctx.close()
    if a.dry_run or not found:
        return
    head = g.ensure_cols("Decisions", d["Decisions"]["head"], ["SS status", "SS status date"])
    today = g.today()
    data = []
    for row, st in found.items():
        data.append({"range": f"'Decisions'!{g.col(head.index('SS status'))}{row}", "values": [[st]]})
        data.append({"range": f"'Decisions'!{g.col(head.index('SS status date'))}{row}", "values": [[today]]})
    for i in range(0, len(data), 500):
        g.svc().spreadsheets().values().batchUpdate(spreadsheetId=g.SID, body={"valueInputOption": "RAW", "data": data[i:i + 500]}).execute()
    print(f"written: {len(found)}")


if __name__ == "__main__":
    main()
