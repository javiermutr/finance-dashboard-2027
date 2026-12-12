"""
Finance Dashboard Generator
Reads Notion Finance Tracker and generates an HTML dashboard.
Runs several times a day via GitHub Actions.
"""
 
import os
import json
import requests
from datetime import date, datetime
from typing import Optional
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
 
# ── Load .env if running locally ──────────────────────────────────────────────
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # dotenv not installed — rely on real env vars (GitHub Actions)
 
# ── Config ────────────────────────────────────────────────────────────────────
NOTION_TOKEN      = os.environ["NOTION_TOKEN"]
# Finance Tracker 2027 (database IDs, not data source IDs)
BUDGETS_DB        = "c31f97c2-93ca-83c3-9df3-01f6175acff1"
ACCOUNTS_DB       = "387f97c2-93ca-82a4-bdcb-81c1792ecc4f"
TRANSACTIONS_DB   = "bb1f97c2-93ca-8346-9b7c-013d499aa7d9"
MONTHS_DB         = "433f97c2-93ca-81e1-bee7-c93dddf43d8a"
CATEGORIES_DB     = "918f97c2-93ca-82b2-9c98-818b22411f53"
HEADERS         = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": "2022-06-28",
    "Content-Type": "application/json",
}
 
# Shared session with connection pooling. Re-using TCP/TLS connections instead
# of opening a new one per request is a meaningful speedup on its own, and is
# required for the thread pool below to actually run requests concurrently
# without each thread fighting over a single default-sized connection pool.
MAX_WORKERS = 12
_session = requests.Session()
_session.headers.update(HEADERS)
_adapter = requests.adapters.HTTPAdapter(pool_connections=MAX_WORKERS, pool_maxsize=MAX_WORKERS)
_session.mount("https://", _adapter)
 
# FX rates cache: fetched once per run from exchangerate-api (free tier)
_fx_cache: dict[str, float] = {}
 
# Account currency cache: account_page_id -> currency code (e.g. "EUR", "USD", "COP")
_account_currency_cache: dict[str, str] = {}
 
def get_account_currency(account_id: str) -> str:
    """Reads and caches the Currency select field from an Account page."""
    if account_id in _account_currency_cache:
        return _account_currency_cache[account_id]
    try:
        props = get_page_props(account_id)
        currency = get_select(props, "Currency") or "EUR"
    except Exception as e:
        print(f"  ⚠ Could not read currency for account {account_id}: {e}")
        currency = "EUR"
    _account_currency_cache[account_id] = currency
    return currency
 
MONTH_NAMES = {
    1:"January",2:"February",3:"March",4:"April",5:"May",6:"June",
    7:"July",8:"August",9:"September",10:"October",11:"November",12:"December"
}
MONTH_ABBR = {
    1:"Jan",2:"Feb",3:"Mar",4:"Apr",5:"May",6:"Jun",
    7:"Jul",8:"Aug",9:"Sep",10:"Oct",11:"Nov",12:"Dec"
}
_ABBR_TO_NUM: dict[str, int] = {v.lower(): k for k, v in MONTH_ABBR.items()}
 
# ── Connection check ──────────────────────────────────────────────────────────
def check_notion_connection() -> bool:
    """
    Verifies the Notion connection before running the full script.
    Prints a clear diagnosis if anything is wrong and exits early.
    Returns True if everything is OK.
    """
    print("🔌 Checking Notion connection...")
 
    # 1. Token present?
    token = os.environ.get("NOTION_TOKEN", "")
    if not token:
        print("   ❌ NOTION_TOKEN is missing.")
        print("      → Make sure your .env file exists and contains NOTION_TOKEN=secret_...")
        return False
    if not token.startswith("secret_") and not token.startswith("ntn_"):
        print(f"   ⚠️  NOTION_TOKEN looks wrong (starts with '{token[:8]}...')")
        print("      → Token should start with 'secret_' or 'ntn_'")
        print("      → Get yours at: https://www.notion.so/my-integrations")
        return False
 
    # 2. Internet connectivity?
    try:
        requests.get("https://www.notion.com", timeout=5)
    except requests.exceptions.ConnectionError:
        print("   ❌ No internet connection.")
        print("      → Check your network and try again.")
        return False
    except requests.exceptions.Timeout:
        print("   ⚠️  Notion.com is slow to respond — continuing anyway.")
 
    # 3. Token valid? (call /users/me)
    try:
        r = requests.get(
            "https://api.notion.com/v1/users/me",
            headers=HEADERS,
            timeout=10
        )
        if r.status_code == 200:
            user = r.json()
            name = user.get("name") or user.get("bot", {}).get("owner", {}).get("user", {}).get("name", "unknown")
            print(f"   ✅ Connected as: {name}")
        elif r.status_code == 401:
            print("   ❌ Token is invalid or revoked (401 Unauthorized).")
            print("      → Go to https://www.notion.so/my-integrations")
            print("      → Check that the integration exists and copy the token again.")
            return False
        elif r.status_code == 403:
            print("   ❌ Token has no permissions (403 Forbidden).")
            print("      → Open your Finance Tracker in Notion")
            print("      → Click '...' → Connections → Add your integration")
            return False
        else:
            print(f"   ❌ Unexpected response from Notion API: {r.status_code}")
            print(f"      → {r.text[:200]}")
            return False
    except requests.exceptions.Timeout:
        print("   ❌ Notion API timed out.")
        print("      → Notion may be down. Check https://status.notion.com")
        return False
    except requests.exceptions.RequestException as e:
        print(f"   ❌ Request failed: {e}")
        return False
 
    # 4. Budgets DB accessible?
    try:
        r = requests.get(
            f"https://api.notion.com/v1/databases/{BUDGETS_DB}",
            headers=HEADERS,
            timeout=10
        )
        if r.status_code == 200:
            db_title = r.json().get("title", [{}])[0].get("plain_text", "Budgets DB")
            print(f"   ✅ Budgets database accessible: '{db_title}'")
        elif r.status_code == 404:
            print("   ❌ Budgets database not found (404).")
            print(f"      → DB ID in script: {BUDGETS_DB}")
            print("      → Make sure the integration has access to this database.")
            return False
        elif r.status_code == 403:
            print("   ❌ No access to Budgets database (403).")
            print("      → Open the Budgets page in Notion → '...' → Connections → Add integration.")
            return False
        else:
            print(f"   ⚠️  Unexpected status for Budgets DB: {r.status_code}")
    except requests.exceptions.RequestException as e:
        print(f"   ❌ Could not reach Budgets DB: {e}")
        return False
 
    print("   ✅ All checks passed — ready to generate dashboard.\n")
    return True
 
 
# ── Notion helpers ─────────────────────────────────────────────────────────────
import time
 
def _request_with_retry(method: str, url: str, **kwargs) -> requests.Response:
    """
    Wraps a session request with retry-on-429 handling. Notion's API rate
    limit is roughly 3 requests/second average; running MAX_WORKERS requests
    concurrently can occasionally trip it. Honor the Retry-After header if
    present, otherwise back off with a short fixed delay, up to 5 attempts.
    """
    for attempt in range(5):
        r = _session.request(method, url, **kwargs)
        if r.status_code != 429:
            return r
        wait = float(r.headers.get("Retry-After", 1.0))
        print(f"    ⏳ Rate limited (429) — waiting {wait:.1f}s before retry {attempt + 1}/5...")
        time.sleep(wait)
    return r  # give up after 5 attempts, let raise_for_status() report it
 
def notion_get(path: str) -> dict:
    r = _request_with_retry("GET", f"https://api.notion.com/v1/{path}")
    r.raise_for_status()
    return r.json()
 
def notion_post(path: str, body: dict) -> dict:
    r = _request_with_retry("POST", f"https://api.notion.com/v1/{path}", json=body)
    r.raise_for_status()
    return r.json()
 
def get_page(page_id: str) -> dict:
    return notion_get(f"pages/{page_id.replace('-','')}")
 
_page_cache: dict[str, dict] = {}
 
def get_page_props(page_id: str) -> dict:
    """Cached page property lookup — avoids refetching the same page twice
    in a single run (e.g. an account looked up both for currency and balance)."""
    if page_id not in _page_cache:
        _page_cache[page_id] = get_page(page_id)["properties"]
    return _page_cache[page_id]
 
def get_num(props: dict, key: str) -> float:
    """Reads a number, a numeric formula, or a numeric rollup."""
    v = get_num_or_none(props, key)
    return v if v is not None else 0.0

def get_num_or_none(props: dict, key: str) -> Optional[float]:
    v = props.get(key, {})
    t = v.get("type")
    if t == "number":
        return v.get("number")
    if t == "formula":
        f = v.get("formula") or {}
        return f.get("number") if f.get("type") == "number" else None
    if t == "rollup":
        r = v.get("rollup") or {}
        return r.get("number") if r.get("type") == "number" else None
    return None

def get_rollup_select(props: dict, key: str) -> str:
    """First select name from a rollup (e.g. Transactions.Currency from Account)."""
    v = props.get(key, {})
    if v.get("type") != "rollup":
        return ""
    for item in (v.get("rollup") or {}).get("array", []) or []:
        if item.get("type") == "select" and item.get("select"):
            return item["select"].get("name", "")
    return ""
 
def get_relations(props: dict, key: str) -> list[str]:
    v = props.get(key, {})
    if v.get("type") == "relation":
        return [r["id"] for r in v.get("relation", [])]
    return []
 
def get_title(props: dict) -> str:
    for v in props.values():
        if v.get("type") == "title":
            parts = v.get("title", [])
            return "".join(p.get("plain_text","") for p in parts)
    return ""
 
def get_select(props: dict, key: str) -> str:
    v = props.get(key, {})
    if v.get("type") == "select" and v.get("select"):
        return v["select"].get("name","")
    return ""
 

def get_date(props: dict, key: str = "Date") -> str:
    v = props.get(key, {})
    if v.get("type") == "date" and v.get("date"):
        return (v["date"].get("start") or "")[:10]
    return ""

def query_all(db_id: str, body: Optional[dict] = None) -> list[dict]:
    """Every page of a database query (follows pagination)."""
    body = dict(body or {})
    body["page_size"] = 100
    out: list[dict] = []
    while True:
        data = notion_post(f"databases/{db_id}/query", body)
        out.extend(data.get("results", []))
        if not data.get("has_more"):
            return out
        body["start_cursor"] = data.get("next_cursor")

# ── Settings you may want to tweak ────────────────────────────────────────────
#
# Liquid net worth = what can be withdrawn or spent soon, minus short-term debt.
# Total net worth  = liquid + locked assets (flat deposit, crowdlending, government
#                    pensions) - long-term debt.
#
# The split is decided by account Type, with per-account overrides by name.
# ASSUMPTION (to confirm with Javier): see PR description.
# Everything else (Bank, Cash, Savings, Investment, Credit Card) counts as liquid.
TOTAL_ONLY_TYPES = {"Deposit Flat", "Loan", "Government Pension", "Gov Pension", "Pension"}
ACCOUNT_OVERRIDES = {
    # name: "liquid" | "total"
    "Klarna Card": "liquid",     # short-term pay-later debt -> counts against liquid
    "a2censo": "total",          # crowdlending, money locked until loans repay
    "Colfuturo": "total",        # long-term student loan
}
GOV_PENSION_TYPES = {"Government Pension", "Gov Pension", "Pension"}

SAVINGS_RATE_TARGET = 30  # %

def liquidity_of(acc: dict) -> str:
    if acc["name"] in ACCOUNT_OVERRIDES:
        return ACCOUNT_OVERRIDES[acc["name"]]
    if acc["type"] in TOTAL_ONLY_TYPES:
        return "total"
    return "liquid"

# ── FX (today's rates, only for converting account balances) ──────────────────
def fetch_fx_today(currencies: set[str], txs: list[dict]) -> tuple[dict[str, float], str]:
    """Returns ({currency: units per 1 EUR}, source). Transactions already carry
    their own EUR Amount, so this is only used for balances held in USD/COP/..."""
    need = {c for c in currencies if c and c != "EUR"}
    rates: dict[str, float] = {"EUR": 1.0}
    if not need:
        return rates, "n/a"
    urls = [
        "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/eur.json",
        "https://latest.currency-api.pages.dev/v1/currencies/eur.json",
    ]
    for url in urls:
        try:
            r = requests.get(url, timeout=10)
            r.raise_for_status()
            data = r.json()
            eur = data.get("eur", {})
            for c in need:
                if eur.get(c.lower()):
                    rates[c] = float(eur[c.lower()])
            if all(c in rates for c in need):
                return rates, f"currency-api {data.get('date', '')}".strip()
        except Exception as e:
            print(f"  ⚠ FX source failed ({url}): {e}")
    # Fallback: latest FX Rate Javier entered on a transaction in that currency
    for t in sorted(txs, key=lambda t: t["date"]):
        if t["currency"] in need and t["fx"]:
            rates.setdefault(t["currency"], t["fx"])
    missing = need - set(rates)
    if missing:
        print(f"  ⚠ No FX rate for {missing}: those balances are left out of net worth")
    return rates, "latest FX Rate in Transactions"

# ── Readers ───────────────────────────────────────────────────────────────────
IN_TYPES  = {"Income", "Transfer In", "Profits"}
OUT_TYPES = {"Expense", "Transfer Out", "Invest", "Savings"}
SAVED_TYPES = ("Savings", "Invest")  # money set aside; the matching Transfer In is not income

def read_accounts() -> dict[str, dict]:
    out = {}
    for p in query_all(ACCOUNTS_DB):
        props = p["properties"]
        out[p["id"]] = {
            "id": p["id"],
            "name": get_title(props),
            "type": get_select(props, "Type"),
            "currency": get_select(props, "Currency") or "EUR",
            "status": get_select(props, "Status") or "Active",
            "initial": get_num(props, "Initial Balance"),
        }
    return out

def read_transactions(accounts: dict[str, dict]) -> list[dict]:
    out = []
    for p in query_all(TRANSACTIONS_DB, {"sorts": [{"property": "Date", "direction": "ascending"}]}):
        props = p["properties"]
        acc_ids = get_relations(props, "Account")
        bud_ids = get_relations(props, "Budget")
        acc = accounts.get(acc_ids[0]) if acc_ids else None
        currency = get_rollup_select(props, "Currency") or (acc["currency"] if acc else "EUR")
        local = get_num(props, "Local Amount")
        fx = get_num_or_none(props, "FX Rate")
        eur = get_num_or_none(props, "EUR Amount")
        if eur is None:
            eur = local if (currency == "EUR" or not fx) else local / fx
        ttype = get_select(props, "Type")
        acc_in = get_num_or_none(props, "Account In")
        acc_out = get_num_or_none(props, "Account Out")
        if acc_in is None and acc_out is None:
            acc_in = local if ttype in IN_TYPES else 0.0
            acc_out = local if ttype in OUT_TYPES else 0.0
        out.append({
            "id": p["id"], "name": get_title(props), "date": get_date(props),
            "type": ttype, "account": acc_ids[0] if acc_ids else None,
            "budget": bud_ids[0] if bud_ids else None, "currency": currency,
            "local": local, "fx": fx, "eur": eur,
            "acc_in": acc_in or 0.0, "acc_out": acc_out or 0.0,
        })
    return out

def read_categories() -> dict[str, dict]:
    out = {}
    try:
        for p in query_all(CATEGORIES_DB):
            props = p["properties"]
            out[p["id"]] = {"name": get_title(props), "type": get_select(props, "Type")}
    except Exception as e:
        print(f"  ⚠ Could not read Categories (is the integration connected?): {e}")
    return out

def read_budgets(categories: dict[str, dict]) -> list[dict]:
    out = []
    for p in query_all(BUDGETS_DB):
        props = p["properties"]
        month = get_select(props, "Month")
        year = get_num_or_none(props, "Year")
        if not month or not year:
            continue
        cat_ids = get_relations(props, "Category")
        cat = categories.get(cat_ids[0], {}) if cat_ids else {}
        out.append({
            "id": p["id"], "name": get_title(props), "limit": get_num(props, "Limit"),
            "month": month, "year": int(year),
            "category": cat.get("name", ""), "category_type": cat.get("type", ""),
            "period": (get_relations(props, "Period") or [None])[0],
        })
    return out

def read_months() -> dict[str, dict]:
    out = {}
    try:
        for p in query_all(MONTHS_DB):
            props = p["properties"]
            name = get_title(props).strip()
            row = {
                "expected": get_num_or_none(props, "Expected Income"),
                "allocated": get_num_or_none(props, "Allocated"),
                "unassigned": get_num_or_none(props, "Unassigned"),
            }
            out[name.lower()] = row
            out[p["id"]] = row
    except Exception as e:
        print(f"  ⚠ Could not read Months (is the integration connected?): {e}")
    return out

# ── Calculations ──────────────────────────────────────────────────────────────
import calendar

def clean_name(name: str) -> str:
    """'Groceries - Dec 2026' -> 'Groceries'"""
    low = name.lower()
    for a in MONTH_ABBR.values():
        sep = f" - {a.lower()}"
        if sep in low:
            return name[:low.index(sep)].strip()
    return name.strip()

def is_savings_budget(b: dict, linked: list[dict]) -> bool:
    if any(t["type"] in SAVED_TYPES for t in linked):
        return True
    text = f"{b['name']} {b['category']}".lower()
    return "saving" in text or "invest" in text

def balances_at(accounts: dict, txs: list[dict], end_date: Optional[str]) -> dict[str, float]:
    bal = {aid: a["initial"] for aid, a in accounts.items()}
    for t in txs:
        if end_date and t["date"] and t["date"] > end_date:
            continue
        if t["account"] in bal:
            bal[t["account"]] += t["acc_in"] - t["acc_out"]
    return bal

def net_worth(accounts: dict, bal: dict, fx: dict) -> dict:
    liquid = total = 0.0
    gov = 0.0
    for aid, a in accounts.items():
        rate = fx.get(a["currency"])
        if not rate:
            continue
        eur = bal.get(aid, 0.0) / rate
        total += eur
        if a["type"] in GOV_PENSION_TYPES:
            gov += eur
        if liquidity_of(a) == "liquid":
            liquid += eur
    return {"liquid": round(liquid, 2), "total": round(total, 2), "gov_pension": round(gov, 2)}

def month_summary(abbr: str, year: int, txs: list[dict], budgets: list[dict],
                  months_plan: dict, accounts: dict, fx: dict) -> dict:
    mnum = _ABBR_TO_NUM[abbr.lower()]
    start = f"{year}-{mnum:02d}-01"
    end = f"{year}-{mnum:02d}-{calendar.monthrange(year, mnum)[1]:02d}"
    mtx = [t for t in txs if start <= t["date"] <= end]

    def tot(types):
        return round(sum(t["eur"] for t in mtx if t["type"] in types), 2)

    income = tot({"Income"})
    expenses = tot({"Expense"})
    invest = tot({"Invest"})
    profits = tot({"Profits"})
    savings = round(invest + tot({"Savings"}), 2)

    mb = [b for b in budgets if b["month"].lower() == abbr.lower() and b["year"] == year]
    by_budget: dict[str, list[dict]] = {}
    for t in mtx:
        if t["budget"]:
            by_budget.setdefault(t["budget"], []).append(t)

    def row(name, limit, linked, kind):
        counted = [t for t in linked if t["type"] in (("Expense",) if kind == "expense" else SAVED_TYPES)]
        return {
            "cat": name, "l": round(limit, 2), "s": round(sum(t["eur"] for t in counted), 2),
            "tx": sorted([{"n": t["name"], "a": round(t["eur"], 2), "d": t["date"]} for t in counted],
                         key=lambda x: x["d"], reverse=True),
        }

    exp_rows, sav_rows = [], []
    for b in mb:
        if b["category_type"] == "Income":
            continue
        linked = by_budget.get(b["id"], [])
        name = clean_name(b["name"])
        if is_savings_budget(b, linked):
            sav_rows.append(row(name, b["limit"], linked, "savings"))
        else:
            exp_rows.append(row(name, b["limit"], linked, "expense"))

    known = {b["id"] for b in mb}
    unbudgeted = [t for t in mtx if t["type"] == "Expense" and (not t["budget"] or t["budget"] not in known)]
    if unbudgeted:
        exp_rows.append(row("Unbudgeted", 0, unbudgeted, "expense"))

    # Month row: the one the month's budgets link to (Period), else by title
    period_ids = [b["period"] for b in mb if b.get("period")]
    plan = next((months_plan[i] for i in period_ids if i in months_plan), None) \
        or months_plan.get(f"{abbr} {year}".lower(), {})
    allocated = plan.get("allocated")
    if allocated is None:
        allocated = round(sum(b["limit"] for b in mb if b["category_type"] != "Income"), 2)
    expected = plan.get("expected")
    unassigned = plan.get("unassigned")
    if unassigned is None and expected is not None:
        unassigned = round(expected - allocated, 2)

    nw = net_worth(accounts, balances_at(accounts, txs, end), fx)
    return {
        "label": MONTH_NAMES[mnum], "abbr": abbr, "year": year,
        "income": income, "expenses": expenses, "savings": savings, "profits": profits,
        "margin": round(income - expenses, 2),
        "savings_rate": round(savings / income * 100, 1) if income > 0 else None,
        "expected_income": expected, "allocated": allocated, "unassigned": unassigned,
        "budget_expenses": round(sum(r["l"] for r in exp_rows), 2),
        "budget_savings": round(sum(r["l"] for r in sav_rows), 2),
        "liquid_nw": nw["liquid"], "total_nw": nw["total"],
        "budgets": exp_rows, "savings_goals": sav_rows,
        "tx_count": len(mtx),
    }

def discover_periods(budgets: list[dict], txs: list[dict], months_plan: dict) -> list[tuple[str, int]]:
    periods = {(b["month"], b["year"]) for b in budgets}
    for t in txs:
        if len(t["date"]) >= 7:
            y, m = int(t["date"][:4]), int(t["date"][5:7])
            periods.add((MONTH_ABBR[m], y))
    for key in months_plan:
        parts = key.split()[-2:]
        if len(parts) == 2 and parts[0] in _ABBR_TO_NUM and parts[1].isdigit():
            periods.add((MONTH_ABBR[_ABBR_TO_NUM[parts[0]]], int(parts[1])))
    return sorted(periods, key=lambda p: (p[1], _ABBR_TO_NUM[p[0].lower()]))

def accounts_snapshot(accounts: dict, bal: dict, fx: dict) -> list[dict]:
    rows = []
    for aid, a in accounts.items():
        b = round(bal.get(aid, 0.0), 2)
        if a["status"] == "Closed" and abs(b) < 0.005:
            continue
        rate = fx.get(a["currency"])
        rows.append({
            "n": a["name"], "t": a["type"] or "Other", "c": a["currency"], "b": b,
            "e": round(b / rate, 2) if rate else None, "q": liquidity_of(a),
        })
    rows.sort(key=lambda r: (r["t"], -(r["e"] or 0)))
    return rows

# ── HTML ──────────────────────────────────────────────────────────────────────
def generate_html(payload: dict) -> str:
    data = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return HTML_TEMPLATE.replace("__DATA__", data)

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Finance Dashboard</title>
<meta name="claude:search" content="A dark personal finance dashboard with liquid and total net worth, monthly income, expenses and savings rate, budget progress bars, savings goals, the monthly zero-based plan, and balances by account and currency.">
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.js"></script>
<style>
*{box-sizing:border-box;margin:0;padding:0;min-width:0}
:root{--bg:#0D1B2A;--card:#0f1e2d;--card2:#142030;--line:#1e2e3e;--ink:#E8EDF2;--mute:#8899AA;
--green:#1D9E75;--red:#D85A30;--amber:#BA7517;--violet:#534AB7;--blue:#3B82C4}
body{font-family:-apple-system,BlinkMacSystemFont,'Inter','Segoe UI',sans-serif;background:var(--bg);color:var(--ink);padding:clamp(12px,2vw,28px);overflow-x:clip}
.dash{width:100%}
.top{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;margin-bottom:16px}
.top h1{font-size:20px;font-weight:650}
.badge{font-size:11px;background:#1a3d2e;color:var(--green);padding:2px 8px;border-radius:20px;font-weight:700;margin-left:8px;vertical-align:middle}
.upd{font-size:11px;color:var(--mute);margin-left:6px}
.nav{display:flex;align-items:center;gap:8px}
.nav button{background:#1a2a3a;border:1px solid #2a3a4a;border-radius:8px;width:44px;height:36px;cursor:pointer;color:var(--ink);font-size:16px}
.nav button:disabled{opacity:.35;cursor:not-allowed}
.nav button:focus-visible{outline:2px solid var(--violet)}
#mLabel{font-size:15px;font-weight:650;min-width:96px;text-align:center}
.alert{display:none;background:#1a0a0a;border:1px solid var(--red);border-radius:10px;padding:10px 14px;margin-bottom:12px;font-size:13px;color:var(--red)}
.alert.on{display:block}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,160px),1fr));gap:12px;margin-bottom:16px}
.kpi{background:var(--card2);border-radius:12px;padding:16px;border-left:3px solid var(--line)}
.kpi .l{font-size:12px;color:var(--mute);margin-bottom:6px}
.kpi .v{font-size:clamp(22px,2.2vw,30px);font-weight:700;font-variant-numeric:tabular-nums}
.kpi .s{font-size:12px;color:var(--mute);margin-top:4px}
.up{color:var(--green)}.down{color:var(--red)}.warn{color:var(--amber)}
.grid{display:grid;gap:12px;margin-bottom:12px}
.g2{grid-template-columns:repeat(auto-fit,minmax(min(100%,520px),1fr))}
.g3{grid-template-columns:repeat(auto-fit,minmax(min(100%,360px),1fr))}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.card h2{font-size:13px;font-weight:650;color:var(--mute);margin-bottom:12px}
.chart{position:relative;height:240px}
.legend{display:flex;flex-wrap:wrap;gap:14px;margin-bottom:8px;font-size:12px;color:var(--mute)}
.dot{width:10px;height:10px;border-radius:2px;display:inline-block;margin-right:5px;vertical-align:-1px}
.row{padding:8px;margin:0 -8px 4px;border-radius:8px;cursor:pointer}
.row:hover,.row:focus-visible{background:var(--card2);outline:none}
.rh{display:flex;justify-content:space-between;gap:8px;font-size:13px;margin-bottom:5px}
.rh b{font-weight:650}
.track{height:7px;background:var(--card2);border-radius:4px;overflow:hidden}
.fill{height:100%;border-radius:4px}
.sub{font-size:12px;color:var(--mute);margin-top:4px}
.bhead{display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap;margin-bottom:6px}
.bhead h2{margin:0}#budSum{font-size:12px;color:var(--mute)}
.bgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,250px),1fr));column-gap:20px}
.bgrid .row{margin:0;padding:7px 8px}
.bgrid .rh{font-size:12.5px;margin-bottom:4px}.bgrid .sub{font-size:11.5px;margin-top:3px}
.bgrid .rh b{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sec{font-size:12px;font-weight:650;margin:12px 0 6px;color:var(--mute)}
.empty{font-size:13px;color:var(--mute);padding:20px 0;text-align:center;font-style:italic}
.plan{display:grid;gap:10px}
.pl{display:grid;grid-template-columns:150px 1fr 90px;gap:10px;align-items:center;font-size:13px}
.pl span:last-child{text-align:right;font-variant-numeric:tabular-nums}
table{width:100%;border-collapse:collapse;font-size:13px}
th{color:var(--mute);font-weight:600;text-align:left;padding:6px 4px;border-bottom:1px solid var(--line)}
td{padding:6px 4px;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}
td.n,th.n{text-align:right}
tr.grp td{color:var(--mute);font-weight:650;padding-top:12px}
.tag{font-size:11px;padding:1px 7px;border-radius:20px}
.tag.liquid{background:#0f2a1e;color:var(--green)}.tag.total{background:#1a1830;color:#8B83FF}
.scroll{overflow-x:auto}
.ov{display:none;position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:9;align-items:flex-start;justify-content:center;padding:8vh 16px;overflow-y:auto}
.ov.open{display:flex}
.panel{background:var(--card);border:1px solid #2a3a4a;border-radius:14px;padding:20px;width:100%;max-width:520px}
.ph{display:flex;justify-content:space-between;align-items:center;margin-bottom:4px}
.ph button{background:#1a2a3a;border:0;color:var(--mute);width:36px;height:36px;border-radius:8px;cursor:pointer}
.tx{display:flex;justify-content:space-between;gap:12px;padding:9px 0;border-bottom:1px solid var(--line);font-size:13px}
.tx span:first-child{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.note{font-size:12px;color:var(--mute);margin-top:10px}
@media(max-width:600px){.pl{grid-template-columns:110px 1fr 80px}}
</style>
</head>
<body>
<div class="dash">
  <div class="top">
    <h1>Finance Dashboard<span class="badge">● NOTION LIVE</span><span class="upd" id="upd"></span></h1>
    <div class="nav">
      <button id="prev" aria-label="Previous month">‹</button>
      <span id="mLabel"></span>
      <button id="next" aria-label="Next month">›</button>
    </div>
  </div>
  <div class="alert" id="alert"></div>

  <div class="kpis" id="kpis"></div>

  <div class="grid g2">
    <div class="card"><h2>Net worth at month end</h2>
      <div class="legend"><span><i class="dot" style="background:#1D9E75"></i>Liquid</span><span><i class="dot" style="background:#8B83FF"></i>Total</span></div>
      <div class="chart"><canvas id="nwChart"></canvas></div></div>
    <div class="card"><h2>Monthly cash flow</h2>
      <div class="legend"><span><i class="dot" style="background:#1D9E75"></i>Income</span><span><i class="dot" style="background:#D85A30"></i>Expenses</span><span><i class="dot" style="background:#BA7517"></i>Saved</span></div>
      <div class="chart"><canvas id="cfChart"></canvas></div></div>
  </div>

  <div class="card" style="margin-bottom:12px">
    <div class="bhead"><h2 id="budTitle">Budgets</h2><span id="budSum"></span></div>
    <div class="bgrid" id="budgets"></div>
  </div>

  <div class="grid g3">
    <div class="card"><h2>Savings goals</h2><div id="goals"></div></div>
    <div class="card"><h2>Monthly plan (zero-based)</h2><div id="plan"></div></div>
    <div class="card"><h2>Spending by category</h2><div class="chart" style="height:220px"><canvas id="donut"></canvas></div>
      <h2 style="margin-top:18px">Where your money is (by currency)</h2><div id="fx"></div></div>
  </div>
</div>

<div class="ov" id="ov"><div class="panel" role="dialog" aria-modal="true">
  <div class="ph"><b id="mT"></b><button id="mX" aria-label="Close">✕</button></div>
  <div class="sub" id="mS"></div><div id="mL" style="margin-top:10px"></div>
</div></div>

<script>
{
const D = __DATA__;
const M = D.months;
let idx = M.length - 1;
const COLORS = ['#E91E63','#D85A30','#FF9800','#534AB7','#BA7517','#1D9E75','#0F6E56','#993C1D','#3C3489','#854F0B','#2196F3','#9C27B0','#607D8B','#795548','#009688'];
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const eur = (n, d=0) => n == null ? '—' : (n < 0 ? '−' : '') + '€' + Math.abs(n).toLocaleString('de-DE', {minimumFractionDigits:d, maximumFractionDigits:d});
const pct = n => n == null ? '—' : Math.round(n) + '%';
const col = r => r > 1.001 ? 'var(--red)' : r >= .8 ? 'var(--amber)' : 'var(--green)';
const $ = id => document.getElementById(id);
$('upd').textContent = 'updated ' + D.generated;

function delta(cur, prev, lowerBetter) {
  if (prev == null || cur == null) return '';
  const d = cur - prev; if (Math.abs(d) < .5) return '<span>→ same as last month</span>';
  const good = lowerBetter ? d < 0 : d > 0;
  return `<span class="${good ? 'up' : 'down'}">${d > 0 ? '▲' : '▼'} ${eur(Math.abs(d))} vs last month</span>`;
}

function kpis(m, p) {
  const t = D.target, sr = m.savings_rate;
  const srCls = sr == null ? '' : sr >= t ? 'up' : sr >= t * 2/3 ? 'warn' : 'down';
  const incSub = m.expected_income != null ? `${pct(m.income / m.expected_income * 100)} of expected ${eur(m.expected_income)}` : 'no expected income set';
  const una = m.unassigned;
  const cards = [
    ['Liquid net worth', eur(m.liquid_nw), delta(m.liquid_nw, p && p.liquid_nw), '#1D9E75'],
    ['Total net worth', eur(m.total_nw), D.gov_pension_note, '#8B83FF'],
    ['Income', eur(m.income), incSub, '#1D9E75'],
    ['Expenses', eur(m.expenses), (m.income > 0 ? pct(m.expenses / m.income * 100) + ' of income · ' : '') + delta(m.expenses, p && p.expenses, true), '#D85A30'],
    ['Saved', eur(m.savings), `<span class="${srCls}">savings rate ${pct(sr)}</span> · target ${t}%`, '#BA7517'],
    ['Unassigned', eur(una), una == null ? 'set Expected Income in Months' : Math.abs(una) < 1 ? '<span class="up">every euro has a job</span>' : una > 0 ? '<span class="warn">still to assign</span>' : '<span class="down">over-allocated</span>', '#534AB7'],
  ];
  $('kpis').innerHTML = cards.map(c => `<div class="kpi" style="border-left-color:${c[3]}"><div class="l">${c[0]}</div><div class="v">${c[1]}</div><div class="s">${c[2]}</div></div>`).join('');
}

function bars(list, el, kind) {
  if (!list.length) { el.innerHTML = `<div class="empty">No ${kind === 'goal' ? 'savings goals' : 'budgets'} this month.</div>`; return; }
  const sorted = [...list].sort((a, b) => (b.l ? b.s / b.l : 9) - (a.l ? a.s / a.l : 9));
  el.innerHTML = sorted.map((b, i) => {
    const r = b.l > 0 ? b.s / b.l : (b.s > 0 ? 1 : 0);
    const c = kind === 'goal' ? (r >= 1 ? 'var(--green)' : 'var(--amber)') : col(r);
    const left = b.l - b.s;
    const sub = !b.l ? `${eur(b.s, 2)} with no budget` :
      kind === 'goal' ? (left > 0 ? `${eur(left, 2)} to go` : 'goal reached') :
      (left >= 0 ? `${eur(left, 2)} left` : `<span class="down">${eur(-left, 2)} over</span>`);
    return `<div class="row" tabindex="0" data-k="${kind}" data-i="${list.indexOf(b)}">
      <div class="rh"><b>${esc(b.cat)}</b><span>${eur(b.s, 2)} / ${eur(b.l)}</span></div>
      <div class="track"><div class="fill" style="width:${Math.min(r * 100, 100)}%;background:${c}"></div></div>
      <div class="sub">${sub}</div></div>`;
  }).join('');
}

function plan(m) {
  const exp = m.expected_income, rows = [
    ['Expected income', exp, '#1D9E75'], ['Actual income', m.income, '#3B82C4'],
    ['Budgeted spending', m.budget_expenses, '#D85A30'], ['Actual spending', m.expenses, '#D85A30'],
    ['Savings goals', m.budget_savings, '#BA7517'], ['Actually saved', m.savings, '#BA7517'],
  ];
  const mx = Math.max(1, ...rows.map(r => r[1] || 0));
  $('plan').innerHTML = '<div class="plan">' + rows.map(r => `<div class="pl"><span>${r[0]}</span>
    <div class="track"><div class="fill" style="width:${(r[1] || 0) / mx * 100}%;background:${r[2]}"></div></div><span>${eur(r[1])}</span></div>`).join('') +
    `</div><div class="note">Allocated ${eur(m.allocated)} of ${eur(exp)} expected · unassigned ${eur(m.unassigned)}</div>`;
}

function accounts() {
  const A = D.accounts;
  const by = {}; for (const a of A) if (a.e != null && a.e > 0) by[a.c] = (by[a.c] || 0) + a.e;
  const tot = Object.values(by).reduce((s, v) => s + v, 0);
  const list = Object.entries(by).sort((a, b) => b[1] - a[1]);
  $('fx').innerHTML = list.length ? list.map(([c, v], i) => `<div class="pl"><span>${esc(c)}</span><div class="track"><div class="fill" style="width:${v / tot * 100}%;background:${COLORS[(i + 5) % COLORS.length]}"></div></div><span>${pct(v / tot * 100)}</span></div>`).join('') + '<div class="note">Share of positive balances, in EUR. ' + esc(D.fx_note) + '</div>' : '<div class="empty">No positive balances yet.</div>';
}

let donut;
function render() {
  const m = M[idx], p = idx > 0 ? M[idx - 1] : null;
  $('mLabel').textContent = `${m.abbr} ${m.year}`;
  $('prev').disabled = idx === 0; $('next').disabled = idx === M.length - 1;
  $('budTitle').textContent = `Budgets — ${m.abbr} ${m.year}`;
  const bl = m.budgets.filter(b => b.l > 0), nOver = bl.filter(b => b.s > b.l * 1.001).length;
  const left = bl.reduce((s, b) => s + b.l, 0) - bl.reduce((s, b) => s + b.s, 0);
  $('budSum').innerHTML = `${m.budgets.length} budgets · ${nOver ? `<span class="down">${nOver} over</span>` : 'none over'} · ${eur(left)} ${left >= 0 ? 'left in total' : 'over in total'}`;
  kpis(m, p); bars(m.budgets, $('budgets'), 'bud'); bars(m.savings_goals, $('goals'), 'goal'); plan(m);
  const over = m.budgets.filter(b => b.l > 0 && b.s > b.l);
  $('alert').classList.toggle('on', over.length > 0);
  $('alert').textContent = over.length ? `${over.length} budget${over.length > 1 ? 's' : ''} over limit: ${over.map(b => b.cat).join(', ')}` : '';
  const sp = m.budgets.filter(b => b.s > 0).sort((a, b) => b.s - a.s);
  donut.data.labels = sp.map(b => b.cat); donut.data.datasets[0].data = sp.map(b => b.s); donut.update();
}

function openTx(kind, i) {
  const m = M[idx], b = (kind === 'goal' ? m.savings_goals : m.budgets)[i]; if (!b) return;
  $('mT').textContent = b.cat;
  $('mS').textContent = `${m.abbr} ${m.year} · ${eur(b.s, 2)} in ${b.tx.length} transaction${b.tx.length === 1 ? '' : 's'}`;
  $('mL').innerHTML = b.tx.length ? b.tx.map(t => `<div class="tx"><span>${esc(t.n)}</span><span>${esc(t.d.slice(8, 10) + '/' + t.d.slice(5, 7))}</span><b>${eur(t.a, 2)}</b></div>`).join('') : '<div class="empty">No transactions yet.</div>';
  $('ov').classList.add('open');
}
const closeTx = () => $('ov').classList.remove('open');
document.addEventListener('click', e => { const r = e.target.closest('.row'); if (r) openTx(r.dataset.k, +r.dataset.i); if (e.target.id === 'ov') closeTx(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeTx(); const r = e.target.closest && e.target.closest('.row'); if (r && e.key === 'Enter') openTx(r.dataset.k, +r.dataset.i); });
$('mX').addEventListener('click', closeTx);
$('prev').addEventListener('click', () => { if (idx > 0) { idx--; render(); } });
$('next').addEventListener('click', () => { if (idx < M.length - 1) { idx++; render(); } });

const W = M.slice(-12), labels = W.map(m => `${m.abbr} ${m.year}`);
if (window.Chart) {
  Chart.defaults.color = '#8899AA'; Chart.defaults.font.family = '-apple-system,BlinkMacSystemFont,Inter,sans-serif';
  const grid = {color: 'rgba(255,255,255,0.05)'}, money = {callback: v => eur(v)};
  new Chart($('nwChart'), {type: 'line', data: {labels, datasets: [
    {label: 'Liquid', data: W.map(m => m.liquid_nw), borderColor: '#1D9E75', backgroundColor: 'rgba(29,158,117,.12)', fill: true, tension: .3, pointRadius: 4},
    {label: 'Total', data: W.map(m => m.total_nw), borderColor: '#8B83FF', tension: .3, pointRadius: 4}]},
    options: {responsive: true, maintainAspectRatio: false, plugins: {legend: {display: false}, tooltip: {callbacks: {label: c => ' ' + c.dataset.label + ': ' + eur(c.parsed.y)}}}, scales: {x: {grid: {display: false}}, y: {grid, ticks: money}}}});
  new Chart($('cfChart'), {type: 'bar', data: {labels, datasets: [
    {label: 'Income', data: W.map(m => m.income), backgroundColor: 'rgba(29,158,117,.85)', borderRadius: 4},
    {label: 'Expenses', data: W.map(m => m.expenses), backgroundColor: 'rgba(216,90,48,.85)', borderRadius: 4},
    {label: 'Saved', data: W.map(m => m.savings), backgroundColor: 'rgba(186,117,23,.85)', borderRadius: 4}]},
    options: {responsive: true, maintainAspectRatio: false, plugins: {legend: {display: false}, tooltip: {mode: 'index', callbacks: {label: c => ' ' + c.dataset.label + ': ' + eur(c.parsed.y)}}}, scales: {x: {grid: {display: false}}, y: {grid, ticks: money}}}});
  donut = new Chart($('donut'), {type: 'doughnut', data: {labels: [], datasets: [{data: [], backgroundColor: COLORS, borderWidth: 2, borderColor: '#0f1e2d'}]},
    options: {responsive: true, maintainAspectRatio: false, cutout: '60%', plugins: {legend: {position: 'right', labels: {boxWidth: 10}}, tooltip: {callbacks: {label: c => ' ' + c.label + ': ' + eur(c.parsed, 2)}}}}});
} else {
  donut = {data: {labels: [], datasets: [{}]}, update() {}};
}
accounts();
render();
}
</script>
</body>
</html>
"""

# ── Main ──────────────────────────────────────────────────────────────────────
OUTPUT_DIR = Path("output")

def main():
    print("\n🔄 Finance Dashboard Generator (Finance Tracker 2027)\n")
    if not check_notion_connection():
        print("\n💥 Aborting — fix the connection issue above and try again.")
        raise SystemExit(1)

    print("📥 Reading Notion...")
    accounts = read_accounts()
    txs = read_transactions(accounts)
    categories = read_categories()
    budgets = read_budgets(categories)
    months_plan = read_months()
    print(f"   {len(accounts)} accounts, {len(txs)} transactions, {len(budgets)} budgets, "
          f"{len(categories)} categories, {len({id(v) for v in months_plan.values()})} month plans")

    fx, fx_source = fetch_fx_today({a["currency"] for a in accounts.values()}, txs)
    print(f"💱 FX (units per EUR, {fx_source}): {fx}")

    periods = discover_periods(budgets, txs, months_plan)
    if not periods:
        print("   ❌ No data found at all. Nothing to generate.")
        raise SystemExit(1)

    months = []
    for abbr, year in periods:
        m = month_summary(abbr, year, txs, budgets, months_plan, accounts, fx)
        print(f"   {abbr} {year}: income €{m['income']:,.2f} · expenses €{m['expenses']:,.2f} · "
              f"saved €{m['savings']:,.2f} · liquid NW €{m['liquid_nw']:,.2f} · total NW €{m['total_nw']:,.2f}")
        months.append(m)

    bal_now = balances_at(accounts, txs, None)
    nw_now = net_worth(accounts, bal_now, fx)
    has_gov = any(a["type"] in GOV_PENSION_TYPES for a in accounts.values())
    gov_note = (f"includes government pensions {'€{:,.0f}'.format(nw_now['gov_pension']).replace(',', '.')}"
                if has_gov else "government pensions not in Notion yet")

    try:
        import zoneinfo
        now_str = datetime.now(tz=zoneinfo.ZoneInfo("Europe/Berlin")).strftime("%d %b %Y %H:%M")
    except Exception:
        now_str = datetime.utcnow().strftime("%d %b %Y %H:%M UTC")

    rates_txt = ", ".join(f"1 EUR = {v:,.2f} {k}" for k, v in sorted(fx.items()) if k != "EUR")
    payload = {
        "generated": now_str,
        "target": SAVINGS_RATE_TARGET,
        "months": months,
        "accounts": accounts_snapshot(accounts, bal_now, fx),
        "gov_pension_note": gov_note,
        "fx_note": f"Net worth = Initial Balance + Account In − Account Out per account, converted at today's rates ({rates_txt or 'EUR only'}; {fx_source}).",
    }

    OUTPUT_DIR.mkdir(exist_ok=True)
    out = OUTPUT_DIR / "dashboard.html"
    out.write_text(generate_html(payload), encoding="utf-8")
    print(f"\n✅ Saved {out}  ·  liquid NW €{nw_now['liquid']:,.2f}  ·  total NW €{nw_now['total']:,.2f}")

if __name__ == "__main__":
    main()
