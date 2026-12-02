"""
GR Pipeline — экран Today.

Запуск (из папки gr-pipeline):
    python3 -m streamlit run app.py

При первом открытии за день приложение само запускает источник «Keepa: новый ASIN»
за все дни с прошлого запуска (автозапуска в фоне нет — решение Насти: без Full Disk Access).
"""
import datetime as dt
import os
import json
import subprocess
import sys

import streamlit as st

import gr_data as g  # noqa: E402


st.set_page_config(page_title="GR Pipeline", page_icon="◎", layout="wide", initial_sidebar_state="expanded")

# Streamlit Cloud: the service account lives in secrets; hand it to the source scripts,
# which run as subprocesses and cannot read st.secrets (see gcp.py). Locally there are no secrets.
try:
    if sys.platform != "darwin" and "gcp_service_account" in st.secrets and not os.environ.get("GCP_SA_JSON"):
        os.environ["GCP_SA_JSON"] = json.dumps(dict(st.secrets["gcp_service_account"]))
except Exception:
    pass

# Who is deciding: on Streamlit Cloud the signed-in viewer's email, locally Nastya.
try:
    _email = (st.experimental_user.get("email") or "") if hasattr(st, "experimental_user") else ""
except Exception:
    _email = ""
if _email and "@" in _email and not _email.startswith("test@"):
    g.USER = _email.split("@")[0].capitalize()

HERE = os.path.dirname(os.path.abspath(__file__))
KEEPA_SOURCE = "Keepa: new ASIN"
REOPEN_SOURCE = "Reopened"
SUPPLIER_SOURCE = "Supplier: new releases"   # novedades-scout (~/ub-automations), weekly
MIN_ROI = {"US": 17, "CA": 20, "UK": 15}       # = engine/core.py ROI_THRESHOLDS
REASONS = g.reason_triggers()
REASON_LIST = ["Approved", "Approved: by request"] + sorted(r for r in REASONS if not r.startswith("Approved"))
CUR = {"US": "$", "CA": "C$", "UK": "£", "AU": "A$"}


# ───────────────────────── данные ─────────────────────────
@st.cache_data(ttl=600, show_spinner="Loading sheet…")
def load():
    return g.read_all()


# AMZ US blocked stock list (ops, weekly tab «Blocked_stock_current»): EANs Amazon US won't let us sell/ship
BLOCKED_SHEET = "142xP5smUOHQXMk8-8QrsgXV-1iHp7xcssnMIS-6WQ4k"


@st.cache_data(ttl=3600, show_spinner=False)
def load_blocked_us():
    try:
        v = g.svc().spreadsheets().values().get(spreadsheetId=BLOCKED_SHEET, range="'Blocked_stock_current'!A3:G400").execute().get("values", [])
    except Exception:
        return {}
    head = [h.strip().lower() for h in (v[0] if v else [])]
    ie, ir = (head.index("barcode") if "barcode" in head else 0), (head.index("block reason") if "block reason" in head else 5)
    out = {}
    for r in v[1:]:
        e = (r[ie] if len(r) > ie else "").strip()
        if e:
            out[e.zfill(13) if 8 < len(e) < 13 else e] = (r[ir] if len(r) > ir else "").strip() or "blocked"
    return out


@st.cache_data(ttl=600, show_spinner=False)
def load_photos():
    try:
        return g.read_all(("Photos",))["Photos"]["rows"]
    except Exception:
        return []


def refresh():
    load.clear()
    load_photos.clear()
    st.rerun()


def run_script(name, *args):
    r = subprocess.run([sys.executable, os.path.join(HERE, "sources", name), *map(str, args)],
                       capture_output=True, text=True, cwd=HERE, timeout=900)
    lines = [l for l in (r.stdout + r.stderr).splitlines() if "Warning" not in l and "warnings.warn" not in l]
    return r.returncode == 0, f"── {name}\n" + "\n".join(lines[-25:])


def run_keepa(days):
    """New listings → Keepa figures for pending/due decisions → ROI (Vika's core.py)."""
    steps = [run_script("keepa_new_asins.py", "--days", days), run_script("recheck_keepa.py"),
             run_script("au_prices.py", "--scope", "all"), run_script("roi.py")]
    return all(ok for ok, _ in steps), "\n\n".join(log for _, log in steps)


def enrich_ean(ean):
    run_script("recheck_keepa.py", "--ean", ean)
    run_script("au_prices.py", "--scope", "pending")
    run_script("roi.py", "--ean", ean)


def keepa_last_run(data):
    for s in data["Sources"]["rows"]:
        if s.get("Source") == KEEPA_SOURCE and s.get("Last run"):
            try:
                return dt.date.fromisoformat(s["Last run"][:10])
            except ValueError:
                return None
    return None


data = load()

# Автообновление: раз в день при открытии — за все дни с прошлого запуска
last = keepa_last_run(data)
if "auto_checked" not in st.session_state:
    st.session_state.auto_checked = True
    if last != dt.date.today():
        days = 30   # всегда 30 дней: листинг часто начинает продаваться не сразу; повторы режутся по Inbox
        with st.spinner(f"Checking Keepa for new listings (last {days} days, first run today)…"):
            ok, log = run_keepa(days)
        st.session_state.keepa_log = (ok, log)
        load.clear()
        data = load()

P, O, D, B, I, S = (data[t] for t in ("Products", "Offers", "Decisions", "Brands", "Inbox", "Settings"))
BLOCKED_US = load_blocked_us()
prod_by_ean = {p["EAN"]: p for p in P["rows"]}
offers_by_ean = {}
for o in O["rows"]:
    offers_by_ean.setdefault(o["EAN"], []).append(o)
brand_by_name = {b["Brand"].strip().lower(): b for b in B["rows"]}
dec_by_key = {(d["EAN"], d["Market"]): d for d in D["rows"]}
allowed_sup = {s["Supplier"]: s["Can buy?"] for s in S["rows"] if s.get("Supplier")}


def best_offer(ean):
    ok = []
    for o in offers_by_ean.get(ean, []):
        try:
            price = float(str(o["Price, € excl VAT"]).replace(",", "."))
        except ValueError:
            continue
        if o["Can buy"] == "yes":
            ok.append((price, o["Supplier"]))
    return min(ok) if ok else None


def brand_status(brand, mk):
    b = brand_by_name.get((brand or "").strip().lower())
    return (b or {}).get(mk, "") if b else "not in matrix"


def suggest(ean, mk, d, brand):
    if mk == "US" and ean in BLOCKED_US:
        return ":red[●]", f"blocked on AMZ US (blocked stock list): {BLOCKED_US[ean]}", "Gated"
    st_ = brand_status(brand, mk)
    if ("gated" in st_ and not st_.startswith(("ok", "ungated"))) or st_ in ("ba - need approve to sell", "gs 1 issue"):
        return ":red[●]", f"brand: {st_}", "Gated"
    if "no listing" in (d.get("Keepa checked") or ""):
        return ":orange[●]", "no listing on Amazon (Keepa " + d["Keepa checked"][:10] + ")", "No listing"
    if "AMAZON SELLS" in (d.get("Keepa checked") or ""):
        return ":red[●]", "Amazon itself sells this listing (Keepa " + d["Keepa checked"][:10] + ")", "Amazon sells"
    if not d.get("ASIN"):
        return ":orange[●]", "no listing", "No listing"
    if d.get("ROI") and d.get("Min ROI"):
        roi, thr = float(d["ROI"].rstrip("%")), float(d["Min ROI"].rstrip("%"))
        if roi >= thr:
            return ":gray[○]", f"Approve? ROI {d['ROI']} ≥ min {d['Min ROI']}", "Approved"
        return ":red[●]", f"low ROI: {d['ROI']} < min {d['Min ROI']}", "Low ROI"
    if not best_offer(ean):
        hint = f" · max buy {d['Max Buy Price']}" if d.get("Max Buy Price", "").startswith("€") else ""
        return ":orange[●]", "no approved supplier" + hint, "Few suppliers"
    if not d.get("Buy Box"):
        return ":gray[○]", "no Buy Box from Keepa yet — ROI not calculated", "Approved"
    return ":gray[○]", "ROI not calculated yet (AU / no data)", "Approved"


# ───────────────────────── действия ─────────────────────────
SKIP_REASONS = ["Low sales", "Low ROI / price", "Brand gated / problematic", "Amazon sells", "Tester / mini / sample",
                "Not our category", "Already in catalog", "Batteries / hazmat", "Duplicate / wrong match", "Other"]


def triage(row, decision, why=""):
    head = g.ensure_cols("Inbox", I["head"], ["Skip reason"]) if why else I["head"]
    g.update_cells("Inbox", head, row["_row"], {"Triage": decision, **({"Skip reason": why} if why else {})})
    if decision != "research":
        return
    ean, mk, asin = row["EAN"], row["Signal market"], row["ASIN"]
    if row["Source"] == REOPEN_SOURCE and (ean, mk) in dec_by_key:
        d = dec_by_key[(ean, mk)]
        g.update_cells("Decisions", D["head"], d["_row"], {
            "ASIN": asin, "Decision": "", "Reason": "", "Reopen trigger": "", "Recheck on": "",
            "Comment": f"{g.today()}: reopened — {row['Source detail']}; was {d['Decision']} / {d['Reason']}"})
        return
    if ean and ean not in prod_by_ean:
        g.append_rows("Products", P["head"], [{
            "EAN": ean, "ASIN": asin, "Brand": row["Brand"], "Product": row["Product"],
            "Added": g.today(), "First source": row["Source"]}])
    new = []
    for m in g.MARKETS:
        if (ean, m) in dec_by_key:
            continue
        new.append({"EAN": ean, "Market": m, "ASIN": asin if m == mk else "", "Show": "yes",
                    "Comment": f"{g.today()}: from Inbox ({row['Source']}, signal {mk})"})
    if new:
        g.append_rows("Decisions", D["head"], new)
    if row["Source"] == SUPPLIER_SOURCE and ean:
        offers = [o for o in supplier_offers(row) if o["price"]]
        have = {(o["EAN"], o["Supplier"]) for o in O["rows"]}
        recs = [{"EAN": ean, "Supplier": o["supplier"], "Price, € excl VAT": f"{o['price'] / 1.21:.2f}", "Price date": g.today(),
                 "Can buy": allowed_sup.get(o["supplier"], "yes"), "Source": f"novedades · site price {o['price']:.2f}€ incl VAT"}
                for o in offers if (ean, o["supplier"]) not in have]
        if recs:
            g.append_rows("Offers", O["head"], recs)


def decide(d, decision, reason):
    upd = {"Decision": decision, "Reason": reason, "Decided": g.today(), "By": g.USER,
           "Reopen trigger": REASONS.get(reason, "—") if decision != "yes" else "—",
           "Recheck on": (dt.date.today() + dt.timedelta(days=7)).isoformat() if decision == "recheck" else ""}
    g.update_cells("Decisions", D["head"], d["_row"], upd)


def add_offer(ean, supplier, price):
    g.append_rows("Offers", O["head"], [{
        "EAN": ean, "Supplier": supplier, "Price, € excl VAT": price, "Price date": g.today(),
        "Can buy": allowed_sup.get(supplier, "yes"), "Source": "manual (app)"}])


# ───────────────────────── экран ─────────────────────────
pending_inbox = [r for r in I["rows"] if not r.get("Triage") and (r.get("ASIN") or r.get("Source") == SUPPLIER_SOURCE)]
shown = [d for d in D["rows"] if d.get("Show") == "yes"]
pending = [d for d in shown if not d.get("Decision")]
due = [d for d in shown if d.get("Decision") == "recheck" and d.get("Recheck on") and d["Recheck on"] <= g.today()]

# После «yes»: статус листинга. Live определяется сам — EAN живой на маркете в каталоге SellerSnap (вкладка Catalog).
LIST_STATUSES = ["Approved", "Taken", "Listing created"]
live_now = {(r["EAN"], r["Market"]) for r in data.get("Catalog", {"rows": []})["rows"] if r.get("State") in ("Active", "Out of Stock")}
RESTOCK_STATUSES = ("In catalog", "Ordered")   # our SKU already exists on Amazon (inactive, no stock) → buy, don't list
to_list = [d for d in shown if d.get("Decision") == "yes" and (d["EAN"], d["Market"]) not in live_now
           and d.get("Listing status") not in RESTOCK_STATUSES
           and (d.get("Decided") not in ("", "before migration") or d.get("Listing status") in ("Taken", "Listing created"))]
restock = [d for d in shown if d.get("Decision") == "yes" and (d["EAN"], d["Market"]) not in live_now
           and d.get("Listing status") in RESTOCK_STATUSES]
def brand_closed(ean, mk):
    st_ = brand_status(prod_by_ean.get(ean, {}).get("Brand", ""), mk)
    return ("gated" in st_ and not st_.startswith(("ok", "ungated"))) or st_ in ("ba - need approve to sell", "gs 1 issue")


backlog_all = [d for d in shown if g.is_backlog(d, live_now) and d.get("Listing status") not in ("Taken", "Listing created", *RESTOCK_STATUSES)]
backlog = [d for d in backlog_all if not brand_closed(d["EAN"], d["Market"])]
backlog_gated = len(backlog_all) - len(backlog)


def _num(v):
    try:
        return float(str(v).replace(" ", "").rstrip("%"))
    except ValueError:
        return None


def backlog_key(d):
    drops, bsr = _num(d.get("Rank drops 30d")) or 0, _num(d.get("BSR")) or 10 ** 9
    return (-drops, bsr)


def drop_backlog(d):
    roi, thr = _num(d.get("ROI")), _num(d.get("Min ROI"))
    if "no listing" in (d.get("Keepa checked") or ""):
        reason = "No listing"
    elif roi is not None and thr is not None and roi < thr:
        reason = "Low ROI"
    else:
        reason = "Low sales"
    g.update_cells("Decisions", D["head"], d["_row"], {
        "Decision": "no", "Reason": reason, "Reopen trigger": REASONS.get(reason, "—"), "Decided": g.today(),
        "By": g.USER, "Comment": f"{g.today()}: dropped from approved backlog (was yes / {d.get('Reason')})"})


def set_listing_status(d, status):
    head = g.ensure_cols("Decisions", D["head"], ["Listing status", "Listing status date"])
    g.update_cells("Decisions", head, d["_row"], {"Listing status": status, "Listing status date": g.today()})

# ───────────────────────── оформление: ночное небо, золото, рамка рукописи ─────────────────────────
STYLE = """
<style>
/* HUD over a dark Japanese garden: thin lines, mono labels, corner brackets, one mint accent */
@import url('https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@400;500;600&family=IBM+Plex+Sans:wght@300;400;500;600&family=IBM+Plex+Mono:wght@400;500&display=swap');
:root{
  --ink:#04070A; --panel:rgba(5,9,10,.84); --line:rgba(214,226,222,.14); --line-hi:rgba(214,226,222,.28);
  --mist:#D3DCD8; --mist-2:#9AA8A3; --text:#F2F4F1;
  --mint:#E9E0D2; --mint-lo:rgba(233,224,210,.10); --mint-mid:rgba(233,224,210,.34); --good:#A9C7A0; --red:#FF7A6B;
  --display:'Cormorant Garamond', Georgia, 'Times New Roman', serif;
  --sans:'IBM Plex Sans', 'Helvetica Neue', Helvetica, Arial, sans-serif;
  --mono:'IBM Plex Mono', ui-monospace, Menlo, monospace;
}
.stApp{
  background:
    radial-gradient(ellipse at 55% 40%, rgba(4,7,10,.05) 0%, rgba(4,7,10,.45) 65%, rgba(4,7,10,.85) 100%),
    linear-gradient(180deg, rgba(4,7,10,.35) 0%, rgba(4,7,10,.05) 40%, rgba(4,7,10,.65) 100%),
    url('app/static/koi.jpg') center 40% / cover no-repeat,
    var(--ink);
  background-attachment: fixed; color: var(--text);
}
/* faint technical grid over the photo */
.stApp::before{
  content:""; position: fixed; inset: 0; pointer-events: none; z-index: 0;
  background-image: linear-gradient(rgba(214,226,222,.035) 1px, transparent 1px), linear-gradient(90deg, rgba(214,226,222,.035) 1px, transparent 1px);
  background-size: 64px 64px;
}
html, body, .stApp, p, li, label, input, textarea, select, button, .stCaption { font-family: var(--sans) !important; }
.stMarkdown p, .stMarkdown li { font-size: .97rem; line-height: 1.55; }
[data-testid="stCaptionContainer"], .stCaption { color: var(--mist-2) !important; font-family: var(--mono) !important; font-size: .74rem !important; }
code { font-family: var(--mono) !important; background: rgba(94,230,196,.07) !important; color: var(--mist) !important;
  font-size: .82em !important; border-radius: 0; }
a, a:visited { color: var(--mint) !important; text-decoration: none; border-bottom: 1px solid var(--mint-lo); }
a:hover { border-bottom-color: var(--mint); }
del, s { text-decoration-color: var(--red) !important; text-decoration-thickness: 1.5px; color: var(--mist-2); }
[data-testid="stHeader"] { background: transparent; }
[data-testid="stDecoration"] { display: none; }
.block-container { padding-top: 3rem; max-width: 1180px; position: relative; z-index: 1; }

/* titles: wide display face; kicker in brackets */
h1, h2, h3 { font-family: var(--sans) !important; font-weight: 600 !important; color: var(--text) !important; }
h4 { font-family: var(--mono) !important; font-weight: 500 !important; letter-spacing: .14em; font-size: .76rem !important;
  text-transform: uppercase; color: var(--mist) !important; }
.gr-kicker { font-family: var(--mono); font-size: .7rem; letter-spacing: .16em; color: var(--mist-2); text-transform: uppercase; margin-bottom: .55rem; }
.gr-title { font-family: var(--display); font-weight: 500; font-size: 3.1rem; line-height: 1.02; color: var(--text);
  letter-spacing: -.005em; margin: 0 0 .9rem; text-shadow: 0 2px 20px rgba(0,0,0,.6); }
.gr-title .dot { color: var(--mint); }
.gr-sub { color: var(--mist); max-width: 68ch; font-size: .9rem; line-height: 1.6; margin-bottom: 1.7rem;
  padding: .1rem 0 .1rem .9rem; border-left: 1px solid var(--mint-mid); text-shadow: 0 1px 10px rgba(0,0,0,.6); }
.gr-sub b { color: var(--text); font-weight: 500; }
.dot-red { color: var(--red); } .dot-peach { color: #FFBD45; } .dot-mist { color: var(--mist-2); }

/* cards: dark glass + mint corner brackets */
[data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"],
[data-testid="stLayoutWrapper"] > [data-testid="stVerticalBlock"] {   /* newer Streamlit (cloud) */
  --c: rgba(233,224,210,.45); --s: 10px;
  background:
    linear-gradient(var(--c),var(--c)) top left / var(--s) 1px no-repeat,
    linear-gradient(var(--c),var(--c)) top left / 1px var(--s) no-repeat,
    linear-gradient(var(--c),var(--c)) top right / var(--s) 1px no-repeat,
    linear-gradient(var(--c),var(--c)) top right / 1px var(--s) no-repeat,
    linear-gradient(var(--c),var(--c)) bottom left / var(--s) 1px no-repeat,
    linear-gradient(var(--c),var(--c)) bottom left / 1px var(--s) no-repeat,
    linear-gradient(var(--c),var(--c)) bottom right / var(--s) 1px no-repeat,
    linear-gradient(var(--c),var(--c)) bottom right / 1px var(--s) no-repeat,
    var(--panel);
  backdrop-filter: blur(12px);
  border: 1px solid var(--line) !important; border-radius: 0 !important;
  box-shadow: 0 20px 44px rgba(0,0,0,.35);
  padding: 1.15rem 1.3rem 1.3rem !important; margin-bottom: 1rem;
}
[data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:hover,
[data-testid="stLayoutWrapper"] > [data-testid="stVerticalBlock"]:hover { border-color: var(--line-hi) !important; }

/* buttons: mono, square, mint on hover */
.stButton > button, [data-testid="stPopover"] button {
  font-family: var(--mono) !important; font-weight: 500; letter-spacing: .12em; text-transform: uppercase; font-size: .7rem !important;
  border-radius: 0 !important; border: 1px solid var(--line-hi) !important; background: rgba(4,7,10,.4) !important;
  color: var(--mist) !important; white-space: nowrap;
}
.stButton > button p, [data-testid="stPopover"] button p { white-space: nowrap; font-size: .7rem !important; font-family: var(--mono) !important; }
.stButton > button:hover { border-color: var(--mint) !important; color: var(--mint) !important; }
.stButton > button[kind="primary"], [data-testid="stBaseButton-primary"] {
  background: rgba(233,224,210,.10) !important; color: var(--text) !important; border-color: var(--mint-mid) !important;
}
.stButton > button[kind="primary"]:hover { background: rgba(233,224,210,.18) !important; color: var(--text) !important; border-color: var(--mint) !important; }
.stButton > button:disabled { opacity: .3; }
[data-baseweb="select"] > div, [data-baseweb="input"], .stTextInput input { background: rgba(4,7,10,.55) !important;
  border-color: var(--line) !important; border-radius: 0 !important; }
[data-baseweb="input"]:focus-within { border-color: var(--mint-mid) !important; }

/* metric */
[data-testid="stMetricValue"] { font-family: var(--display) !important; font-weight: 500; font-size: 2.4rem !important; color: var(--text) !important; }
[data-testid="stMetricLabel"] p { font-family: var(--mono) !important; letter-spacing: .14em; text-transform: uppercase; font-size: .66rem !important; color: var(--mist-2) !important; }

/* sidebar: near-black panel, numbered sections */
[data-testid="stSidebar"] { background: rgba(4,7,10,.94) !important; backdrop-filter: blur(12px); border-right: 1px solid var(--line); }
.gr-brand { font-family: var(--sans); font-weight: 500; font-size: .9rem; letter-spacing: .22em; text-transform: uppercase; color: var(--text); line-height: 1; }
.gr-brand .mark { color: var(--mint); margin-right: .45rem; }
.gr-date { margin: .8rem 0 1.5rem; font-family: var(--mono); color: var(--mist-2); font-size: .7rem; letter-spacing: .12em; text-transform: uppercase; line-height: 1.6; }
.gr-date b { color: var(--mint); font-weight: 500; }
[data-testid="stSidebar"] [role="radiogroup"] { gap: 0; counter-reset: sec; }
[data-testid="stSidebar"] [role="radiogroup"] label { padding: .55rem .2rem .55rem .7rem; border-left: 1px solid var(--line); width: 100%; counter-increment: sec; }
[data-testid="stSidebar"] [role="radiogroup"] label > div:first-child { display: none; }
[data-testid="stSidebar"] [data-testid="stRadioOption"] > div > div:first-child:not([data-testid]) { display: none; }   /* newer Streamlit (cloud) */
[data-testid="stToolbarActions"] { display: none; }   /* cloud: hide Fork / GitHub buttons */
[data-testid="stSidebar"] [role="radiogroup"] label p { font-size: .9rem !important; color: var(--mist-2) !important; }
[data-testid="stSidebar"] [role="radiogroup"] label p::before { content: counter(sec, decimal-leading-zero); font-family: var(--mono);
  font-size: .66rem; color: rgba(154,168,163,.6); margin-right: .7rem; letter-spacing: .05em; }
[data-testid="stSidebar"] [role="radiogroup"] label:hover p { color: var(--mist) !important; }
[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) { border-left: 1px solid var(--mint); background: linear-gradient(90deg, var(--mint-lo), transparent 70%); }
[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) p { color: var(--text) !important; }
[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) p::before { color: var(--mint); }
[data-testid="stSidebar"] hr { border-color: var(--line); }

/* product card: brand → name → tags → label / value cells */
.gr-top { display: flex; align-items: center; gap: .55rem; flex-wrap: wrap; margin-bottom: .3rem; }
.gr-brandline { font-family: var(--mono); font-size: .7rem; letter-spacing: .16em; text-transform: uppercase; color: var(--mist-2); }
.gr-pill { font-family: var(--mono); font-size: .66rem; font-weight: 500; letter-spacing: .1em; color: var(--mint); border: 1px solid var(--mint-mid); padding: .06rem .42rem; }
.gr-src { font-family: var(--mono); font-size: .64rem; letter-spacing: .06em; color: var(--mist-2); border: 1px solid var(--line-hi); padding: .06rem .4rem; }
.gr-src::before { content: "[ "; } .gr-src::after { content: " ]"; }
.gr-pname { font-size: 1.12rem; font-weight: 600; color: var(--text); line-height: 1.35; margin: .15rem 0 .8rem; }
.gr-stats { display: flex; flex-wrap: wrap; align-items: stretch; gap: .45rem 0;
  background: rgba(214,226,222,.03); border: 1px solid rgba(214,226,222,.08); border-top: 1px solid var(--mint-lo);
  padding: .7rem .9rem .75rem; margin: .1rem 0 .35rem; }
.gr-stat { display: flex; flex-direction: column; gap: .2rem; padding: 0 .85rem 0 0; margin-right: .85rem; border-right: 1px solid rgba(214,226,222,.09); min-width: 0; }
.gr-stat:last-of-type { border-right: none; }
.gr-stat span { font-family: var(--mono); font-size: .6rem; letter-spacing: .12em; text-transform: uppercase; color: var(--mist-2); }
.gr-stat b { font-size: 1.02rem; font-weight: 500; color: var(--text); font-variant-numeric: tabular-nums; white-space: nowrap; }
.gr-stat b.money { color: var(--text); font-weight: 600; }
.gr-stat b.bad { color: var(--red); }
.gr-stat b.good { color: var(--good); }
.gr-stat b.mono { font-family: var(--mono); font-size: .84rem; font-weight: 400; color: var(--mist); padding-top: .14rem; }
.gr-stat b.none { color: rgba(154,168,163,.45); }
a.gr-keepa { align-self: center; margin-left: auto; font-family: var(--mono); font-size: .66rem; letter-spacing: .12em; text-transform: uppercase;
  border: 1px solid var(--mint-mid) !important; padding: .32rem .6rem; color: var(--mint) !important; text-decoration: none !important; }
a.gr-keepa:hover { background: var(--mint-lo); }
.gr-suplinks { font-size: .8rem; margin: .1rem 0 0; color: var(--mist-2); }
.gr-section { text-shadow: 0 1px 10px rgba(0,0,0,.8); margin: 2.2rem 0 1rem; padding-top: 1rem; border-top: 1px solid var(--line); color: var(--mist-2); font-size: .85rem; max-width: 72ch; }
.gr-section span { display: block; font-family: var(--display); font-size: 1.7rem; font-weight: 500; color: var(--text); margin-bottom: .3rem; }
.gr-mini { padding: .45rem .55rem .5rem; gap: .35rem 0; }
.gr-mini .gr-stat { padding-right: .5rem; margin-right: .5rem; }
.gr-mini .gr-stat b { font-size: .88rem; }
.gr-mini .gr-stat span { font-size: .54rem; letter-spacing: .1em; }
.gr-note { margin-top: .7rem; font-family: var(--mono); font-size: .78rem; color: var(--mint); }
.gr-note::before { content: "›  "; }
/* radios / tabs / expanders in mint */
[role="radiogroup"] input:checked + div, [data-baseweb="radio"] div[aria-checked="true"] { border-color: var(--mint) !important; }
[data-testid="stExpander"] details { border-radius: 0 !important; border-color: var(--line) !important; background: rgba(4,7,10,.4); }
/* st.info / success / warning: dark glass with a thin coloured edge instead of Streamlit blue */
[data-testid="stAlert"], [data-testid="stAlertContainer"] { background: rgba(5,9,10,.82) !important; backdrop-filter: blur(10px);
  border: 1px solid var(--line) !important; border-left: 2px solid var(--mint) !important; border-radius: 0 !important; color: var(--mist) !important; }
[data-testid="stAlert"] p, [data-testid="stAlertContainer"] p { color: var(--mist) !important; font-size: .9rem; }
@media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
</style>
"""
st.markdown(STYLE, unsafe_allow_html=True)

# «Chelsea» variant (Nastya 2026-11-30): black-box cinema — pure black canvas, koi as a full-bleed hero band at the top,
# no cards (hairline rows), pill controls, one warm bone-white accent. Default; ?theme=classic shows the previous look.
CHELSEA = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;700&display=swap');
:root{ --ink:#000; --text:#F4EFE9; --mist:#D9D4CE; --mist-2:#8E8A85; --mint:#F4EFE9; --mint-lo:rgba(244,239,233,.08);
  --mint-mid:rgba(244,239,233,.38); --line:rgba(244,239,233,.12); --line-hi:rgba(244,239,233,.24); --good:#9DBF95; --red:#E2877C;
  --sans:'Inter','Helvetica Neue',Helvetica,Arial,sans-serif; --mono:'Inter','Helvetica Neue',Arial,sans-serif; }
.stApp{ background: #000 !important; }
/* koi hero: softly blurred so the fish don't pull the eye; fades into black before the list */
.stApp::before{
  display:block; content:""; position:absolute; top:-12px; left:-12px; right:-12px; height: calc(62vh + 24px);
  background: url('app/static/koi.jpg') center top / cover no-repeat;
  filter: blur(5px) brightness(.9); z-index: 0; pointer-events: none;
  -webkit-mask-image: linear-gradient(180deg, #000 0%, #000 40%, transparent 100%);
          mask-image: linear-gradient(180deg, #000 0%, #000 40%, transparent 100%);
}
.stApp::after{
  content:""; position:absolute; top:0; left:0; right:0; height: 62vh; z-index: 0; pointer-events:none;
  background: linear-gradient(180deg, rgba(0,0,0,.15) 0%, rgba(0,0,0,.2) 30vh, rgba(0,0,0,.8) 50vh, #000 62vh);
}
.block-container{ padding-top: 30vh !important; max-width: 1240px; }
[data-testid="stSidebar"]{ background:#000 !important; backdrop-filter:none; border-right:1px solid var(--line); }

/* type: one sans family, tight leading; serif kept only for page titles */
.gr-kicker{ display:none; }
.gr-title{ font-size: 3.4rem; line-height: 1; margin-bottom: 1rem; text-shadow: 0 2px 30px rgba(0,0,0,.7); }
.gr-title .dot{ color: var(--text); }
.gr-sub{ border-left:none; padding-left:0; font-size:.9rem; line-height:1.43; color: var(--mist); max-width: 62ch; }
.gr-brandline,.gr-stat span,.gr-src,.gr-pill,.gr-note,.gr-date,[data-testid="stMetricLabel"] p,a.gr-keepa,
.stButton > button, .stButton > button p{ font-family: var(--sans) !important; letter-spacing: .02em !important; }

/* no cards: transparent rows separated by a hairline */
[data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"],
[data-testid="stLayoutWrapper"] > [data-testid="stVerticalBlock"]{
  background: transparent !important; backdrop-filter: none !important; box-shadow: none !important;
  border: none !important; border-bottom: 1px solid var(--line) !important; border-radius: 0 !important;
  padding: 1.25rem 0 1.35rem !important; margin-bottom: 0 !important;
}
[data-testid="stVerticalBlock"] > [data-testid="stVerticalBlockBorderWrapper"]:hover,
[data-testid="stLayoutWrapper"] > [data-testid="stVerticalBlock"]:hover{ border-bottom-color: var(--line-hi) !important; }
.gr-pname{ font-size: 1.35rem; font-weight: 500; line-height: 1.15; letter-spacing: -.01em; }
.gr-brandline{ text-transform: none; font-size: .78rem; color: var(--mist-2); }
.gr-stats{ background: none; border: none; padding: .3rem 0 0; }
.gr-stat{ border-right: none; margin-right: 1.6rem; padding-right: 0; }
.gr-stat span{ text-transform: none; font-size: .72rem; color: var(--mist-2); }
.gr-stat b{ font-size: 1.05rem; font-weight: 500; }
.gr-stat b.mono{ font-family: var(--sans); font-size: .95rem; color: var(--mist); }
.gr-note{ color: var(--mist-2); font-size: .8rem; }
.gr-section{ border-top: 1px solid var(--line); }

/* pills */
.gr-pill{ border-radius: 9999px; border: 1px solid var(--mint-mid); color: var(--text); padding: .05rem .55rem; font-size: .7rem; }
.gr-src{ border-radius: 9999px; border-color: var(--line-hi); padding: .05rem .6rem; font-size: .7rem; }
.gr-src::before, .gr-src::after{ content: none !important; }
a.gr-keepa{ border-radius: 9999px; text-transform: none; font-size: .75rem; padding: .3rem .8rem; border-color: var(--line-hi) !important; color: var(--text) !important; }
.stButton > button, [data-testid="stPopover"] button{ border-radius: 9999px !important; text-transform: none !important;
  font-weight: 700 !important; font-size: .8rem !important; background: transparent !important; border-color: var(--line-hi) !important; }
.stButton > button p{ font-size: .8rem !important; }
.stButton > button[kind="primary"], [data-testid="stBaseButton-primary"]{ background: var(--text) !important; color: #000 !important; border-color: var(--text) !important; }
.stButton > button[kind="primary"] p{ color:#000 !important; }
.stButton > button[kind="primary"]:hover{ background: #fff !important; color:#000 !important; }
[data-baseweb="select"] > div, [data-baseweb="input"], .stTextInput input{ border-radius: 9999px !important; background:#0A0A0A !important; }
[data-testid="stAlert"], [data-testid="stAlertContainer"]{ background: transparent !important; backdrop-filter:none; border:none !important;
  border-top: 1px solid var(--line) !important; border-bottom: 1px solid var(--line) !important; border-radius: 0 !important; }

/* sidebar: wordmark with a focal dot, sections as a credit list, the active one marked with the dot */
.gr-brand{ font-family: var(--sans); font-weight: 700; letter-spacing: -.01em; text-transform: none; font-size: 1.35rem; }
.gr-brand .mark{ font-size: 0; margin-right: .55rem; }
.gr-brand .mark::before{ content:""; display:inline-block; width:11px; height:11px; border-radius:50%; background: var(--text); vertical-align: .12em; }
.gr-date{ text-transform: none; letter-spacing: 0; font-size: .78rem; }
.gr-date b{ color: var(--text); }
[data-testid="stSidebar"] [role="radiogroup"] label{ border-left: none !important; background: none !important; box-shadow: none !important; padding: .35rem 0 .35rem 1.2rem; }
[data-testid="stSidebar"] [role="radiogroup"] label p{ font-size: 1.15rem !important; line-height: 1.15; color: var(--mist-2) !important; letter-spacing: -.01em; }
[data-testid="stSidebar"] [role="radiogroup"] label p::before{ content: none !important; }
[data-testid="stSidebar"] [role="radiogroup"] label{ position: relative; }
[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked)::before{ content:""; position:absolute; left:0; top:50%; width:8px; height:8px;
  margin-top:-4px; border-radius:50%; background: var(--text); }
[data-testid="stMetricValue"]{ font-family: var(--sans) !important; font-weight: 700; font-size: 2.6rem !important; letter-spacing: -.03em; }
</style>
"""
try:
    _theme = st.query_params.get("theme", "")
except Exception:
    _theme = ""
if _theme != "classic":            # Chelsea is the default since 2026-11-30; ?theme=classic = previous HUD look
    st.markdown(CHELSEA, unsafe_allow_html=True)


SOURCE_LABEL = {"Keepa: new ASIN": "Keepa · new ASIN", "Reopened": "Reopened", "Supplier: new releases": "Supplier · new",
                "Keepa: brand": "Keepa · brand watch", "Competitor: storefront": "Competitor storefront",
                "Brand announcement": "Brand launch", "Old GR table": "Old GR table", "Brand ungated": "Brand ungated"}


import html as _html
import re as _re


def _stat(label, value, cls=""):
    v = _html.escape(str(value)) if value not in (None, "") else "—"
    c = cls if value not in (None, "") else "none"
    return f'<div class="gr-stat"><span>{label}</span><b class="{c}">{v}</b></div>'


def parse_signal(sig):
    m = lambda rx: (_re.search(rx, sig or "") or [None, None])[1]
    return {"bsr": m(r"BSR ([\d ]+\d)"), "sold": m(r"~(\d+) sold/mo"), "offers": m(r"(\d+) offers?"),
            "drops": m(r"(\d+) rank drops/30d"),
            "bb": m(r"BB ([^\s·]+)")}


def inbox_card_html(r):
    mk = r["Signal market"]
    sig = parse_signal(r.get("Signal", ""))
    link = (f"https://keepa.com/#!product/{g.KEEPA_DOMAIN[mk]}-{r['ASIN']}" if mk in g.KEEPA_DOMAIN
            else f"https://www.amazon.{g.AMAZON_TLD.get(mk, 'com')}/dp/{r['ASIN']}")
    src = SOURCE_LABEL.get(r["Source"], r["Source"])
    note = f'<div class="gr-note">{_html.escape(r["Auto check"])}</div>' if r.get("Auto check") else ""
    if mk == "US" and r.get("EAN") in BLOCKED_US:
        note += f'<div class="gr-note">blocked on AMZ US: {_html.escape(BLOCKED_US[r["EAN"]])}</div>'
    return (f'<div class="gr-top"><span class="gr-brandline">{_html.escape(r.get("Brand", ""))}</span>'
            f'<span class="gr-pill">{_html.escape(mk)}</span><span class="gr-src">{_html.escape(src)}</span>'
            f'<a class="gr-keepa" href="{link}" target="_blank">{"Keepa" if mk in g.KEEPA_DOMAIN else "Amazon"} ↗</a></div>'
            f'<div class="gr-pname">{_html.escape(r["Product"])}</div>'
            f'<div class="gr-stats">{_stat("BSR", sig["bsr"])}{_stat("Offers", sig["offers"])}'
            f'{_stat("Buy Box", sig["bb"], "money")}{_stat("Rank drops 30d", sig["drops"])}'
            + (_stat("Sold / mo", sig["sold"]) if sig["sold"] else "")
            + f'{_stat("EAN", r.get("EAN"), "mono")}{_stat("ASIN", r.get("ASIN"), "mono")}</div>'
            + note)


def supplier_offers(r):
    """Source detail «Supplier · 89.00€ · url | Supplier 2 · …» → [{supplier, price, url}]."""
    out = []
    for part in (r.get("Source detail") or "").split(" | "):
        bits = [b.strip() for b in part.split(" · ")]
        if len(bits) >= 3:
            m = _re.search(r"(\d+(?:[.,]\d+)?)", bits[1])
            out.append({"supplier": bits[0], "price": float(m.group(1).replace(",", ".")) if m else None, "url": bits[2]})
    return out


def supplier_card_html(r):
    """Inbox card for a supplier novelty: ROI by market from the scout + supplier price, links to the supplier page."""
    roi = dict(_re.findall(r"ROI (US|CA|UK) (-?\d+%|n/a)", r.get("Signal", "")))
    blocked = (_re.search(r"brand not allowed: ([A-Z/]+)", r.get("Auto check", "")) or [None, ""])[1].split("/")
    stats = ""
    for mk in (("US", "CA", "UK") if r.get("ASIN") else ()):   # no listing → no Buy Box → no ROI
        v = roi.get(mk, "n/a")
        if mk in blocked:
            stats += _stat(f"ROI {mk}", "gated", "none")
        elif v == "n/a":
            stats += _stat(f"ROI {mk}", "")
        else:
            stats += _stat(f"ROI {mk}", v, "good" if int(v[:-1]) >= MIN_ROI[mk] else "bad")
    offers = supplier_offers(r)
    best = min((o for o in offers if o["price"]), key=lambda o: o["price"], default=None)
    stats += _stat("Site price", f"€{best['price']:.2f}" if best else "", "money")
    stats += _stat("EAN", r.get("EAN"), "mono") + (_stat("ASIN", r.get("ASIN"), "mono") if r.get("ASIN") else "")
    mk = r.get("Signal market") or "US"
    tld = g.AMAZON_TLD.get(mk, "com")
    qs = _html.escape(r.get("EAN") or f'{r.get("Brand", "")} {r.get("Product", "")}').replace(" ", "+")
    if r.get("ASIN") and mk in g.KEEPA_DOMAIN:     # ASIN is from the card's market (checked 2026-12-01)
        btn = f'<a class="gr-keepa" href="https://keepa.com/#!product/{g.KEEPA_DOMAIN[mk]}-{r["ASIN"]}" target="_blank">Keepa ↗</a>'
    elif r.get("ASIN"):                             # AU: ASIN came from US/UK/CA — search Amazon AU by EAN instead
        btn = f'<a class="gr-keepa" href="https://www.amazon.{tld}/s?k={qs}" target="_blank">Amazon {mk} ↗</a>'
    else:
        btn = f'<a class="gr-keepa" href="https://www.amazon.{tld}/s?k={qs}" target="_blank">Find on Amazon {mk} ↗</a>'
    seen = {}
    for o in sorted(offers, key=lambda o: o["price"] or 1e9):   # one link per supplier, its cheapest page
        seen.setdefault(o["supplier"], o)
    sup = " · ".join(f'<a href="{_html.escape(o["url"])}" target="_blank">{_html.escape(o["supplier"])} ↗</a>' for o in seen.values())
    pill = f'<span class="gr-pill">{_html.escape(r["Signal market"])}</span>' if r.get("Signal market") else ""
    notes = [x for x in (r.get("Auto check") or "").split("; ") if x]
    if not r.get("EAN"):
        notes.append("no EAN on the supplier page — Research needs an EAN; add it in the sheet or skip")
    return (f'<div class="gr-top"><span class="gr-brandline">{_html.escape(r.get("Brand", ""))}</span>{pill}'
            f'<span class="gr-src">Supplier · new</span>{btn}</div>'
            f'<div class="gr-pname">{_html.escape(r["Product"])}</div>'
            f'<div class="gr-stats">{stats}</div>'
            f'<div class="gr-suplinks">{sup}</div>'
            + "".join(f'<div class="gr-note">{_html.escape(n)}</div>' for n in notes))


def page_title(text, sub=""):
    names = [v[0] for v in PAGES.values()]
    num = f"{names.index(text) + 1:02d} / " if text in names else ""
    st.markdown(f'<div class="gr-kicker">[ {num}{text} ]</div><div class="gr-title">{text}<span class="dot">.</span></div>'
                + (f'<div class="gr-sub">{sub}</div>' if sub else ""), unsafe_allow_html=True)


def product_card(ean, decs, key_prefix):
    p = prod_by_ean.get(ean, {})
    brand = p.get("Brand", "")
    with st.container(border=True):
        src = p.get('First source', '—')
        st.markdown(f'<div class="gr-top"><span class="gr-brandline">{_html.escape(brand)}</span>'
                    f'<span class="gr-src">{_html.escape(SOURCE_LABEL.get(src, src))}</span></div>'
                    f'<div class="gr-pname">{_html.escape(p.get("Product", ean))}</div>'
                    f'<div class="gr-stats" style="margin-bottom:.4rem">{_stat("EAN", ean, "mono")}'
                    f'{_stat("Added", p.get("Added"))}</div>', unsafe_allow_html=True)
        left, right = st.columns([1.3, 4])
        with left:
            st.caption("SUPPLIERS")
            offs = offers_by_ean.get(ean, [])
            best = best_offer(ean)
            for o in offs:
                txt = f"{o['Supplier']} · €{o['Price, € excl VAT']}"
                if o["Can buy"] == "no":
                    st.markdown(f"~~{txt}~~")
                elif best and o["Supplier"] == best[1]:
                    st.markdown(f":orange[**{txt}**]")
                else:
                    st.markdown(txt)
            if not best:
                st.markdown(":red[—] no supplier we can buy from")
            with st.popover("➕ Supplier price"):
                sups = [s for s, a in allowed_sup.items() if a == "yes"]
                sup = st.selectbox("Supplier", sups, key=f"{key_prefix}_sup")
                pr = st.number_input("Price, € excl VAT", min_value=0.0, step=0.5, key=f"{key_prefix}_pr")
                if st.button("Save", key=f"{key_prefix}_save") and pr > 0:
                    add_offer(ean, sup, pr)
                    run_script("roi.py", "--ean", ean)
                    refresh()
        with right:
            cols = st.columns(len(decs))
            for c, d in zip(cols, decs):
                mk = d["Market"]
                icon, why, default_reason = suggest(ean, mk, d, brand)
                with c:
                    st.markdown(f"#### {mk} {icon}")
                    if d.get("ASIN"):
                        if mk in g.KEEPA_DOMAIN:
                            st.markdown(f"[Keepa ↗](https://keepa.com/#!product/{g.KEEPA_DOMAIN[mk]}-{d['ASIN']}) `{d['ASIN']}`")
                        else:
                            st.markdown(f"[Amazon AU ↗](https://www.amazon.com.au/dp/{d['ASIN']})"
                                        + ("" if "Apify AU" in (d.get("Keepa checked") or "") else "  \n:gray[Keepa does not cover AU]"))
                    if "AMAZON SELLS" in (d.get("Keepa checked") or ""):
                        st.markdown(":orange[—] Amazon sells this listing")
                    if d.get("Keepa checked") and "no listing" not in d["Keepa checked"]:
                        st.markdown('<div class="gr-stats gr-mini">'
                                    + _stat("BSR", f'{int(d["BSR"]):,}'.replace(",", " ") if str(d.get("BSR", "")).isdigit() else d.get("BSR"))
                                    + _stat("Offers", d.get("Offers")) + _stat("Buy Box", d.get("Buy Box"), "money")
                                    + _stat("Drops 30d", d.get("Rank drops 30d")) + "</div>", unsafe_allow_html=True)
                    if d.get("Max Buy Price"):
                        bo = best_offer(ean)
                        mbp = float(d["Max Buy Price"].lstrip("€")) if d["Max Buy Price"].startswith("€") else None
                        room = f"{'+' if mbp - bo[0] >= 0 else '−'}€{abs(mbp - bo[0]):.2f}" if (mbp is not None and bo) else ""
                        good = (d.get("ROI") and d.get("Min ROI")
                                and float(d["ROI"].rstrip("%")) >= float(d["Min ROI"].rstrip("%")))
                        st.markdown('<div class="gr-stats gr-mini">' + _stat("ROI", d.get("ROI"), "good" if good else "bad")
                                    + _stat("Min", d.get("Min ROI")) + _stat("Max buy", d.get("Max Buy Price"))
                                    + _stat("Room", room, "bad" if room.startswith("−") else "good") + "</div>",
                                    unsafe_allow_html=True)
                    if d.get("Decision"):
                        st.markdown(f'<div class="gr-top"><span class="gr-src">current: {_html.escape(d["Decision"])}'
                                    f' · {_html.escape(d.get("Reason", ""))}</span></div>', unsafe_allow_html=True)
                    st.caption(why)
                    if d.get("Comment"):
                        cm = d["Comment"]
                        for ru, en in SOURCE_LABEL.items():
                            cm = cm.replace(ru, en)
                        st.caption(cm[:160])
                    reason = st.selectbox("Reason", REASON_LIST, index=REASON_LIST.index(default_reason),
                                          key=f"{key_prefix}_{mk}_{d['_row']}_reason", label_visibility="collapsed")
                    val = st.radio("Decision", ["yes", "no", "recheck"], index=None, horizontal=True,
                                   key=f"{key_prefix}_{mk}_{d['_row']}_dec", label_visibility="collapsed")
                    if st.button("Save decision", key=f"{key_prefix}_{mk}_{d['_row']}_save", disabled=val is None,
                                 use_container_width=True):
                        r = reason if val != "yes" or reason.startswith("Approved") else "Approved"
                        decide(d, val, r)
                        refresh()


def by_ean(rows):
    out = {}
    for d in rows:
        out.setdefault(d["EAN"], []).append(d)
    for v in out.values():
        v.sort(key=lambda x: g.MARKETS.index(x["Market"]) if x["Market"] in g.MARKETS else 9)
    return out


groups, dgroups, lgroups = by_ean(pending), by_ean(due), by_ean(to_list)

# Listing Studio (Apps Script web app). ?gr=US:ean,ean|UK:ean → it loads exactly these products from GR Pipeline.
LS_URL = json.load(open(os.path.join(HERE, "config.json"))).get("listing_studio_url", "")


def ls_link(pairs):
    """pairs: [(market, ean)] → Listing Studio URL that opens with these products (only Taken rows are loaded)."""
    by = {}
    for mk, ean in pairs:
        if mk in ("US", "CA", "UK", "AU"):
            by.setdefault(mk, []).append(ean)
    spec = "|".join(f"{mk}:{','.join(v)}" for mk, v in by.items())
    return f"{LS_URL}?gr={spec}" if LS_URL and spec else LS_URL


def open_ls(pairs):
    """Embed Listing Studio on page 07 with these products."""
    st.session_state.ls_target = ls_link(pairs)
    st.session_state.page_next = "studio"     # the radio widget owns «page»; switch it before it is drawn
    st.rerun()
decided_today = sum(1 for d in shown if d.get("Decided") == g.today() and d.get("By") == g.USER)

# ───────────────────────── боковая панель: навигация ─────────────────────────
def search_box(key):
    return st.text_input("Search", key=f"q_{key}", placeholder="Search by EAN, ASIN, brand or product name",
                         label_visibility="collapsed").strip().lower()


def match_product(q, ean, extra=()):
    if not q:
        return True
    p = prod_by_ean.get(ean, {})
    hay = " ".join([ean, p.get("ASIN", ""), p.get("ASIN 2", ""), p.get("Brand", ""), p.get("Product", ""), *extra]).lower()
    return all(w in hay for w in q.split())


def match_group(q, ean, decs):
    return match_product(q, ean, [d.get("ASIN", "") for d in decs])


PAGES = {
    "inbox": ("Inbox", len(pending_inbox)),
    "pending": ("Pending decisions", len(groups)),
    "recheck": ("Due for recheck", len(dgroups)),
    "tolist": ("To list", len(lgroups)),
    "restock": ("Restock", sum(1 for d in restock if d.get("Listing status") == "In catalog")),
    "backlog": ("Approved backlog", len(backlog)),
    "search": ("Search", ""),
    "photos": ("Photos", sum(1 for r in load_photos() if r.get("Verdict") == "Fix")),
    **({"studio": ("Listing Studio", "")} if LS_URL else {}),
}
with st.sidebar:
    t = dt.date.today()
    st.markdown(f'<div class="gr-brand"><span class="mark">◎</span>GR pipeline</div>'
                f'<div class="gr-date">Local date <b>{t:%d.%m.%y}</b><br>{t:%A}</div>', unsafe_allow_html=True)
    if "page_next" in st.session_state:
        st.session_state.page = st.session_state.pop("page_next")
    page = st.radio("Section", list(PAGES), key="page", label_visibility="collapsed",
                    format_func=lambda k: f"{PAGES[k][0]}  ·  {PAGES[k][1]}" if PAGES[k][1] != "" else PAGES[k][0])
    st.divider()
    st.metric("Decided today", decided_today)
    if st.button("Refresh now", use_container_width=True):
        with st.spinner("Checking Keepa (listings from the last 30 days)…"):
            st.session_state.keepa_log = run_keepa(30)
        refresh()
    st.caption(f"Keepa last run: {keepa_last_run(data) or '—'}")
    st.markdown(f"[Open the Google Sheet ↗]({g.SHEET_URL})")
    if "keepa_log" in st.session_state:
        ok, log = st.session_state.keepa_log
        with st.expander("Keepa run log" + ("" if ok else " — ⚠️ error"), expanded=not ok):
            st.code(log or "(empty)")

# ───────────────────────── разделы ─────────────────────────
if page == "inbox":
    page_title("Inbox", "New signals from Keepa and suppliers. Research adds the product to the catalog "
                        "and creates decisions for US / CA / UK / AU.")
    if not pending_inbox:
        st.info("Inbox is clear.")
    q = search_box("inbox")
    hits = [r for r in pending_inbox if match_product(q, r["EAN"], [r.get("ASIN", ""), r.get("Brand", ""), r.get("Product", "")])]
    on_amz, off_amz = [r for r in hits if r.get("ASIN")], [r for r in hits if not r.get("ASIN")]
    for i, r in enumerate(on_amz + off_amz):
        if r is (off_amz[0] if off_amz else None):
            st.markdown(f'<div class="gr-section"><span>Not on Amazon yet · {len(off_amz)}</span>'
                        'Supplier novelties with no Amazon listing found. Candidates to create a listing for — '
                        'ROI is not known until there is a Buy Box.</div>', unsafe_allow_html=True)
        with st.container(border=True):
            c = st.columns([7.2, 1.35, 1], vertical_alignment="center")
            c[0].markdown(supplier_card_html(r) if r["Source"] == SUPPLIER_SOURCE else inbox_card_html(r), unsafe_allow_html=True)
            if c[1].button("Research", key=f"in_r_{r['_row']}", type="primary", use_container_width=True, disabled=not r.get("EAN")):
                triage(r, "research")
                with st.spinner("Pulling Keepa figures and ROI…"):
                    enrich_ean(r["EAN"])
                refresh()
            with c[2].popover("Skip", use_container_width=True):
                for why in SKIP_REASONS:
                    if st.button(why, key=f"in_s_{r['_row']}_{why}", use_container_width=True):
                        triage(r, "skip", why)
                        refresh()

elif page == "pending":
    page_title("Pending decisions", '<span class="dot-red">●</span> brand gated &nbsp; <span class="dot-peach">●</span> no listing or no supplier '
                                    '&nbsp; <span class="dot-mist">○</span> ready to decide. The reason is pre-filled from the hint; '
                                    'recheck brings the market back in 7 days.')
    if not groups:
        st.info("No pending decisions.")
    q = search_box("pending")
    for ean, decs in [(e, v) for e, v in groups.items() if match_group(q, e, v)]:
        product_card(ean, decs, f"p_{ean}")

elif page == "tolist":
    page_title("To list", "Approved markets that are not live yet. Take one, create the listing, mark it created — "
                          "it disappears by itself once the EAN is live in SellerSnap.")
    if not lgroups:
        st.info("Nothing to list — every approved market is live.")
    q = search_box("tolist")
    if LS_URL and lgroups:
        taken = [(d["Market"], d["EAN"]) for v in lgroups.values() for d in v if (d.get("Listing status") or "") == "Taken"]
        mks = [m for m in g.MARKETS if any(t[0] == m for t in taken)]
        if mks:
            st.markdown('<div class="gr-sub" style="margin:.4rem 0 .6rem">Create listings in Listing Studio — opens with the '
                        'products already filled in. Downloading the file marks them “Listing created” here.</div>',
                        unsafe_allow_html=True)
            bc = st.columns(len(mks) + 1)
            for col, m in zip(bc, mks):
                pairs = [t for t in taken if t[0] == m]
                if col.button(f"{m} · {len(pairs)}", key=f"ls_all_{m}", type="primary", use_container_width=True):
                    open_ls(pairs)
            bc[-1].link_button("New tab ↗", ls_link(taken), use_container_width=True)
    for ean, decs in [(e, v) for e, v in lgroups.items() if match_group(q, e, v)]:
        p = prod_by_ean.get(ean, {})
        with st.container(border=True):
            st.markdown(f'<div class="gr-top"><span class="gr-brandline">{_html.escape(p.get("Brand", ""))}</span></div>'
                        f'<div class="gr-pname">{_html.escape(p.get("Product", ean))}</div>'
                        f'<div class="gr-stats" style="margin-bottom:.5rem">{_stat("EAN", ean, "mono")}'
                        + (_stat("Best price", f"€{best_offer(ean)[0]:.2f} · {best_offer(ean)[1]}", "money") if best_offer(ean) else _stat("Best price", ""))
                        + "</div>", unsafe_allow_html=True)
            cols = st.columns(len(decs))
            for c, d in zip(cols, decs):
                mk, status = d["Market"], d.get("Listing status") or "Approved"
                with c:
                    st.markdown(f'<div class="gr-top"><span class="gr-pill">{mk}</span>'
                                f'<span class="gr-src">{_html.escape(status)}'
                                + (f' · {_html.escape(d.get("Listing status date", ""))}' if d.get("Listing status date") else "")
                                + '</span></div>', unsafe_allow_html=True)
                    if d.get("ASIN") and mk in g.KEEPA_DOMAIN:
                        st.markdown(f"[Keepa ↗](https://keepa.com/#!product/{g.KEEPA_DOMAIN[mk]}-{d['ASIN']}) `{d['ASIN']}`")
                    nxt = {"Approved": "Taken", "Taken": "Listing created"}.get(status)
                    if nxt and st.button(f"Mark {nxt.lower()}", key=f"ls_{d['_row']}", use_container_width=True,
                                         type="primary" if nxt == "Taken" else "secondary"):
                        set_listing_status(d, nxt)
                        refresh()
                    if status == "Taken" and LS_URL and mk in ("US", "CA", "UK", "AU"):
                        if st.button("Listing Studio →", key=f"ls_one_{d['_row']}", use_container_width=True):
                            open_ls([(mk, ean)])
                    if status == "Listing created":
                        st.caption("Waiting for SellerSnap to show it live.")

elif page == "restock":
    page_title("Restock", "Inactive / archived listings: our SKU exists in Seller Central, but with no stock for a long time it has "
                          "dropped out of SellerSnap, so the purchase plan never sees it. Buy = worth restocking now; Check first = "
                          "look at the listing. Ordered keeps it here until it is live in SellerSnap again.")
    def rs_review(d):
        notes = _re.findall(r"restock review: ([^\n]+)", d.get("Comment") or "")
        return notes[-1] if notes else ""
    f1, f2, f3, f4 = st.columns([1.1, 1.3, 1.2, 2.4])
    mk_f = f1.selectbox("Market", ["All"] + g.MARKETS, key="rs_mk")
    grp = f2.selectbox("Show", ["Buy", "Check first", "All"], key="rs_grp")
    show_ordered = f3.toggle("Show ordered", value=False, key="rs_ord")
    rows = [d for d in restock if (mk_f == "All" or d["Market"] == mk_f) and (show_ordered or d.get("Listing status") == "In catalog")
            and (grp == "All" or (grp == "Buy") == (not rs_review(d)))]
    q = search_box("restock")
    rows = [d for d in rows if match_product(q, d["EAN"], [d.get("ASIN", "")])]
    rows.sort(key=lambda d: (-(_num(d.get("Rank drops 30d")) or 0), _num(d.get("BSR")) or 1e9))
    import csv as _csv, io as _io
    buf = _io.StringIO(); w = _csv.writer(buf)
    w.writerow(["Market", "EAN", "ASIN", "SKU", "Brand", "Product", "Buy Box", "Rank drops 30d", "ROI", "Max Buy Price (EUR excl VAT)", "Best supplier", "Best price (EUR excl VAT)"])
    SKU_PREFIX = {"US": "BW1_", "CA": "A1CA", "UK": "A1UK", "AU": "A1AU"}
    for d in rows:
        p, bo = prod_by_ean.get(d["EAN"], {}), best_offer(d["EAN"])
        w.writerow([d["Market"], d["EAN"], d.get("ASIN", ""), SKU_PREFIX.get(d["Market"], "") + d["EAN"], p.get("Brand", ""), p.get("Product", ""),
                    d.get("Buy Box", ""), d.get("Rank drops 30d", ""), d.get("ROI", ""), d.get("Max Buy Price", ""),
                    bo[1] if bo else "", f"{bo[0]:.2f}" if bo else ""])
    f4.download_button(f"Download list for purchasing · {len(rows)}", buf.getvalue(), file_name=f"restock_{g.today()}.csv",
                       mime="text/csv", use_container_width=True)
    for d in rows:
        p, mk, ean = prod_by_ean.get(d["EAN"], {}), d["Market"], d["EAN"]
        bo = best_offer(ean)
        link = (f"https://keepa.com/#!product/{g.KEEPA_DOMAIN[mk]}-{d['ASIN']}" if d.get("ASIN") and mk in g.KEEPA_DOMAIN
                else (f"https://www.amazon.{g.AMAZON_TLD[mk]}/dp/{d['ASIN']}" if d.get("ASIN") else ""))
        roi, thr = _num(d.get("ROI")), _num(d.get("Min ROI"))
        with st.container(border=True):
            c = st.columns([7.2, 1.35, 1], vertical_alignment="center")
            c[0].markdown(
                f'<div class="gr-top"><span class="gr-brandline">{_html.escape(p.get("Brand", ""))}</span>'
                f'<span class="gr-pill">{mk}</span><span class="gr-src">{_html.escape(d.get("Listing status", ""))}</span>'
                + (f'<a class="gr-keepa" href="{link}" target="_blank">{"Keepa" if mk in g.KEEPA_DOMAIN else "Amazon"} ↗</a>' if link else "")
                + f'</div><div class="gr-pname">{_html.escape(p.get("Product", ean))}</div>'
                f'<div class="gr-stats">{_stat("BSR", d.get("BSR"))}{_stat("Buy Box", d.get("Buy Box"), "money")}'
                f'{_stat("Drops 30d", d.get("Rank drops 30d"))}'
                + _stat("ROI", d.get("ROI"), "good" if (roi is not None and thr is not None and roi >= thr) else "bad")
                + _stat("Max buy", d.get("Max Buy Price"))
                + _stat("Best supplier", f"€{bo[0]:.2f} · {bo[1]}" if bo else "", "money")
                + _stat("EAN", ean, "mono") + "</div>"
                + (f'<div class="gr-note">blocked on AMZ US: {_html.escape(BLOCKED_US[ean])} — don\'t buy for US</div>'
                   if mk == "US" and ean in BLOCKED_US else "")
                + (f'<div class="gr-note">check first: {_html.escape(rs_review(d))}</div>' if rs_review(d) else "")
                + ('<div class="gr-note">ROI at the 90-day average price — no Buy Box right now</div>' if "90-day" in (d.get("ROI calc") or "") else "")
                + ('<div class="gr-note">no other sellers on the listing — our stock would hold the Buy Box</div>'
                   if "no other sellers" in (d.get("Comment") or "") else ""),
                unsafe_allow_html=True)
            if d.get("Listing status") == "In catalog" and c[1].button("Ordered", key=f"rs_o_{d['_row']}", type="primary", use_container_width=True):
                set_listing_status(d, "Ordered")
                refresh()
            if c[2].button("Drop", key=f"rs_d_{d['_row']}", use_container_width=True):
                drop_backlog(d)
                refresh()

elif page == "backlog":
    page_title("Approved backlog", "Approved before the migration but not live in SellerSnap. Sorted by demand "
                                   "(rank drops in 30 days, then BSR). Take moves it to To list; Drop closes it with a reason.")
    f1, f2, f3 = st.columns([1.2, 1.7, 3])
    mk_f = f1.selectbox("Market", ["All"] + g.MARKETS, key="bl_mk")
    only_selling = f2.toggle("Only selling (drops ≥ 1)", value=False, key="bl_sell")
    only_roi = f2.toggle("Only ROI ≥ min", value=False, key="bl_roi")
    rows = [d for d in backlog if (mk_f == "All" or d["Market"] == mk_f)
            and (not only_selling or (_num(d.get("Rank drops 30d")) or 0) > 0)
            and (not only_roi or (_num(d.get("ROI")) is not None and _num(d.get("Min ROI")) is not None
                                  and _num(d["ROI"]) >= _num(d["Min ROI"])))]
    q = search_box("backlog")
    rows = [d for d in rows if match_product(q, d["EAN"], [d.get("ASIN", "")])]
    rows.sort(key=backlog_key)
    f3.markdown(f'<div class="gr-sub" style="margin:0">{len(rows)} of {len(backlog)} · hidden: {backlog_gated} with a brand '
                f'now gated in the matrix · AU prices via Apify (no rank drops; BSR instead)</div>',
                unsafe_allow_html=True)
    limit = st.session_state.get("bl_limit", 30)
    for d in rows[:limit]:
        p, mk, ean = prod_by_ean.get(d["EAN"], {}), d["Market"], d["EAN"]
        bo = best_offer(ean)
        link = (f"https://keepa.com/#!product/{g.KEEPA_DOMAIN[mk]}-{d['ASIN']}" if d.get("ASIN") and mk in g.KEEPA_DOMAIN
                else (f"https://www.amazon.{g.AMAZON_TLD[mk]}/dp/{d['ASIN']}" if d.get("ASIN") else ""))
        roi, thr = _num(d.get("ROI")), _num(d.get("Min ROI"))
        with st.container(border=True):
            c = st.columns([7.2, 1.35, 1], vertical_alignment="center")
            c[0].markdown(
                f'<div class="gr-top"><span class="gr-brandline">{_html.escape(p.get("Brand", ""))}</span>'
                f'<span class="gr-pill">{mk}</span>'
                + (f'<a class="gr-keepa" href="{link}" target="_blank">{"Keepa" if mk in g.KEEPA_DOMAIN else "Amazon"} ↗</a>' if link else "")
                + f'</div><div class="gr-pname">{_html.escape(p.get("Product", ean))}</div>'
                f'<div class="gr-stats">{_stat("BSR", d.get("BSR"))}{_stat("Offers", d.get("Offers"))}'
                f'{_stat("Buy Box", d.get("Buy Box"), "money")}{_stat("Drops 30d", d.get("Rank drops 30d"))}'
                + _stat("ROI", d.get("ROI"), "good" if (roi is not None and thr is not None and roi >= thr) else "bad")
                + _stat("Max buy", d.get("Max Buy Price"))
                + _stat("Best supplier", f"€{bo[0]:.2f} · {bo[1]}" if bo else "", "money")
                + "</div>"
                + ('<div class="gr-note">no listing on Amazon now</div>' if "no listing" in (d.get("Keepa checked") or "") else "")
                + ('<div class="gr-note">Amazon sells this listing</div>' if "AMAZON SELLS" in (d.get("Keepa checked") or "") else "")
                + "".join(f'<div class="gr-note">{_html.escape(m)}</div>'
                          for m in _re.findall(r"backlog triage — review: ([^\n]+)", d.get("Comment") or "")[-1:]),
                unsafe_allow_html=True)
            if c[1].button("Take", key=f"bl_t_{d['_row']}", type="primary", use_container_width=True):
                set_listing_status(d, "Taken")
                refresh()
            if c[2].button("Drop", key=f"bl_d_{d['_row']}", use_container_width=True):
                drop_backlog(d)
                refresh()
    if len(rows) > limit and st.button(f"Show 30 more ({len(rows) - limit} left)"):
        st.session_state.bl_limit = limit + 30
        st.rerun()

elif page == "studio":
    import streamlit.components.v1 as components
    target = st.session_state.get("ls_target") or LS_URL
    page_title("Listing Studio", "Amazon upload files from the To list queue. Open from To list to load specific products; "
                                 "downloading a file marks them “Listing created” in GR Pipeline.")
    st.link_button("Open in a new tab ↗", target)
    st.caption("If the frame below stays blank or asks to sign in, your browser is blocking Google sign-in inside "
               "another site — use “Open in a new tab”.")
    components.iframe(target, height=1400, scrolling=True)

elif page == "photos":
    rows_all = load_photos()
    checked = max((r.get("Checked", "") for r in rows_all), default="")
    page_title("Photos", f"Top 20 listings by profit (last 30 days, SellerSnap) per market, checked against our base set: "
                         f"box + bottle · bottle on its own · box from different angles. Fix = 1–2 photos or the bottle never "
                         f"on its own. Checked {checked or '—'}.")
    f1, f2, f3 = st.columns([1.2, 2.2, 2.6])
    mk_f = f1.selectbox("Market", ["All"] + g.MARKETS, key="ph_mk")
    vf = f2.multiselect("Verdict", ["Fix", "OK"], default=["Fix"], key="ph_v")
    only_up = f3.toggle("Only with upgraded photos in Drive", value=False, key="ph_up")
    rows = [r for r in rows_all if (mk_f == "All" or r["Market"] == mk_f) and r.get("Verdict") in vf
            and (not only_up or r.get("Upgraded photos"))]
    rows.sort(key=lambda r: ({"Fix": 0, "OK": 1}.get(r.get("Verdict"), 2), -(_num(r.get("Profit 30d")) or 0)))
    cnt = {v: sum(1 for r in rows_all if r.get("Verdict") == v and (mk_f == "All" or r["Market"] == mk_f)) for v in ("Fix", "OK")}
    st.markdown(f'<div class="gr-sub" style="margin:.2rem 0 .4rem">Fix {cnt["Fix"]} · OK {cnt["OK"]} — '
                'listings with “in Drive” already have Nastya\'s upgraded photos waiting in the Upgraded photos folder.</div>',
                unsafe_allow_html=True)
    for r in rows:
        mk, imgs = r["Market"], [i for i in (r.get("Images") or "").split(",") if i]
        thumbs = "".join(f'<img src="https://m.media-amazon.com/images/I/{_html.escape(i.replace(".jpg", "._SL120_.jpg"))}" '
                         f'style="height:72px;margin:0 6px 6px 0;background:#fff;border-radius:2px">' for i in imgs)
        link = f"https://www.amazon.{g.AMAZON_TLD.get(mk, 'com')}/dp/{r['ASIN']}"
        with st.container(border=True):
            st.markdown(
                f'<div class="gr-top"><span class="gr-brandline">{_html.escape(r.get("Brand", ""))}</span>'
                f'<span class="gr-pill">{mk} #{r.get("Rank")}</span><span class="gr-src">{_html.escape(r.get("Verdict", ""))}</span>'
                f'<a class="gr-keepa" href="{link}" target="_blank">Amazon ↗</a></div>'
                f'<div class="gr-pname">{_html.escape(r.get("Title", ""))}</div>'
                f'<div class="gr-stats">{_stat("Profit 30d", r.get("Profit 30d"), "money")}{_stat("Units", r.get("Units 30d"))}'
                f'{_stat("Photos", r.get("Photos"))}'
                + _stat("Bottle alone", r.get("Bottle alone"), "good" if r.get("Bottle alone") == "yes" else "bad")
                + _stat("Upgraded photos", r.get("Upgraded photos"), "good")
                + _stat("ASIN", r.get("ASIN"), "mono") + "</div>"
                + f'<div style="margin-top:.6rem">{thumbs}</div>'
                + (f'<div class="gr-note">{_html.escape(r["Note"])}</div>' if r.get("Note") else ""),
                unsafe_allow_html=True)

elif page == "search":
    page_title("Search", "Any product by EAN, ASIN, brand or name — whatever state its decisions are in.")
    q = search_box("global")
    if len(q) < 3:
        st.info("Type at least 3 characters.")
    else:
        all_by_ean = by_ean([d for d in shown if d["Market"] in g.MARKETS])
        hits = [e for e in set(list(all_by_ean) + list(prod_by_ean)) if match_group(q, e, all_by_ean.get(e, []))]
        st.caption(f"{len(hits)} found" + (" · showing the first 20" if len(hits) > 20 else ""))
        for ean in sorted(hits)[:20]:
            decs = all_by_ean.get(ean, [])
            if decs:
                product_card(ean, decs, f"s_{ean}")
            else:
                p = prod_by_ean.get(ean, {})
                with st.container(border=True):
                    st.markdown(f'<div class="gr-pname">{_html.escape(p.get("Product", ean))}</div>'
                                f'<div class="gr-sub">EAN {ean} · no market decisions yet</div>', unsafe_allow_html=True)

else:
    page_title("Due for recheck", "Decisions whose recheck date has come. Old rechecks from the migration arrive 30 a day.")
    if not dgroups:
        st.info("Nothing to recheck today.")
    q = search_box("recheck")
    dshow = [(e, v) for e, v in dgroups.items() if match_group(q, e, v)]
    for ean, decs in dshow[:40]:
        product_card(ean, decs, f"r_{ean}")
    if len(dshow) > 40:
        st.caption(f"…and {len(dshow) - 40} more. Showing the first 40.")
