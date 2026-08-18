#!/usr/bin/env python3
import os
import re
import ssl
import json
import time
import hashlib
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import certifi
import requests


# ============================================================
# US EARNINGS BOT v4.0
# Finnhub + SEC EDGAR + MEXC Futures + Telegram
# Timezone: Dubai
#
# This version intentionally uses NO python-dotenv dependency.
# It loads .env itself, so "ModuleNotFoundError: dotenv" is gone.
# ============================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")


# ============================================================
# .ENV LOADER
# ============================================================

def load_env_file(path):
    if not os.path.exists(path):
        return

    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()

                if not line or line.startswith("#"):
                    continue

                if line.startswith("export "):
                    line = line[7:].strip()

                if "=" not in line:
                    continue

                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip()

                if not key:
                    continue

                if (
                    len(value) >= 2
                    and value[0] == value[-1]
                    and value[0] in ("'", '"')
                ):
                    value = value[1:-1]

                os.environ[key] = value

    except OSError as e:
        print(f".env load error: {e}")


load_env_file(ENV_FILE)


# ============================================================
# CONFIG
# ============================================================

FINNHUB_API_KEY = os.getenv("FINNHUB_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
SEC_EMAIL = os.getenv("SEC_EMAIL", "").strip()

TIMEZONE = "Asia/Dubai"
CHECK_INTERVAL = 60
T_MINUS_MINUTES = 15

REACTION_TIMES = [2, 5, 15, 30]

STATE_FILE = os.path.join(BASE_DIR, "earnings_state_v4.json")

EARNINGS_DAYS_FORWARD = 7
SEC_LOOKBACK_HOURS = 48

SEC_FORMS = {"8-K", "10-Q", "10-K", "6-K"}
EARNINGS_8K_ITEMS = {"2.02", "8.01"}

MEXC_ONLY = True

MEXC_CONTRACT_URL = "https://api.mexc.com/api/v1/contract/detail"
FINNHUB_EARNINGS_URL = "https://finnhub.io/api/v1/calendar/earnings"
FINNHUB_QUOTE_URL = "https://finnhub.io/api/v1/quote"

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"


# ============================================================
# TIMEZONE
# ============================================================

try:
    DUBAI_TZ = ZoneInfo(TIMEZONE)
except Exception:
    DUBAI_TZ = timezone(timedelta(hours=4))


# ============================================================
# SSL / HTTP
# ============================================================

SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 EarningsBot/4.0",
    "Accept": "application/json",
})


# ============================================================
# HELPERS
# ============================================================

def now_utc():
    return datetime.now(timezone.utc)


def now_dubai():
    return datetime.now(DUBAI_TZ)


def fmt_dt(dt):
    if not dt:
        return "N/A"

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    return dt.astimezone(DUBAI_TZ).strftime("%Y-%m-%d %H:%M:%S")


def fmt_time(dt):
    if not dt:
        return "N/A"

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    return dt.astimezone(DUBAI_TZ).strftime("%H:%M:%S")


def safe_float(value):
    try:
        if value is None or value == "":
            return None
        return float(value)
    except Exception:
        return None


def pct_change(old, new):
    if old is None or new is None or old == 0:
        return None
    return ((new - old) / old) * 100.0


def format_pct(value):
    if value is None:
        return "N/A"
    return f"{value:+.2f}%"


def format_number(value, decimals=2):
    if value is None:
        return "N/A"
    try:
        return f"{value:,.{decimals}f}"
    except Exception:
        return str(value)


def normalize_ticker(ticker):
    if not ticker:
        return ""
    return str(ticker).upper().strip().replace(".", "-")


# ============================================================
# STATE
# ============================================================

def empty_state():
    return {
        "t_minus_sent": {},
        "released": {},
        "reactions": {},
    }


def load_state():
    if not os.path.exists(STATE_FILE):
        return empty_state()

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        if not isinstance(data, dict):
            return empty_state()

        data.setdefault("t_minus_sent", {})
        data.setdefault("released", {})
        data.setdefault("reactions", {})
        return data

    except Exception as e:
        print(f"State load error: {e}")
        return empty_state()


def save_state(state):
    tmp = STATE_FILE + ".tmp"

    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)

        os.replace(tmp, STATE_FILE)

    except Exception as e:
        print(f"State save error: {e}")


STATE = load_state()


# ============================================================
# TELEGRAM
# ============================================================

def telegram_send(text):
    if not TELEGRAM_BOT_TOKEN:
        print("Telegram token not configured.")
        return False

    if not TELEGRAM_CHAT_ID:
        print("Telegram chat ID not configured.")
        return False

    url = (
        "https://api.telegram.org/bot"
        f"{TELEGRAM_BOT_TOKEN}/sendMessage"
    )

    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "disable_web_page_preview": True,
    }

    try:
        response = requests.post(url, json=payload, timeout=15)

        if response.status_code != 200:
            print(
                "Telegram error:",
                response.status_code,
                response.text[:500],
            )
            return False

        return True

    except Exception as e:
        print(f"Telegram exception: {e}")
        return False


# ============================================================
# FINNHUB
# ============================================================

def finnhub_request(endpoint, params=None):
    if not FINNHUB_API_KEY:
        raise RuntimeError("FINNHUB_API_KEY is not configured.")

    params = dict(params or {})
    params["token"] = FINNHUB_API_KEY

    response = session.get(endpoint, params=params, timeout=20)
    response.raise_for_status()
    return response.json()


def load_earnings():
    today = now_dubai().date()
    end_date = today + timedelta(days=EARNINGS_DAYS_FORWARD)

    data = finnhub_request(
        FINNHUB_EARNINGS_URL,
        {"from": str(today), "to": str(end_date)},
    )

    earnings = data.get("earningsCalendar", [])
    print(f"Finnhub earnings: {len(earnings)}")
    return earnings


def get_finnhub_quote(ticker):
    try:
        data = finnhub_request(
            FINNHUB_QUOTE_URL,
            {"symbol": ticker},
        )
        return safe_float(data.get("c"))
    except Exception as e:
        print(f"Quote error {ticker}: {e}")
        return None


# ============================================================
# MEXC FUTURES
# ============================================================

def load_mexc_contracts():
    print("Loading MEXC Futures contracts...")

    try:
        response = session.get(MEXC_CONTRACT_URL, timeout=30)
        response.raise_for_status()

        data = response.json()
        contracts = data.get("data", [])

        print(f"MEXC Futures contracts: {len(contracts)}")
        return contracts

    except Exception as e:
        print(f"MEXC error: {e}")
        return []


def extract_mexc_base_symbol(symbol):
    if not symbol:
        return ""

    symbol = str(symbol).upper()

    for suffix in ("_USDT", "_USDC"):
        if symbol.endswith(suffix):
            return symbol[:-len(suffix)]

    return symbol


def build_mexc_stock_map(contracts):
    result = {}

    for contract in contracts:
        symbol = (
            contract.get("symbol")
            or contract.get("contract")
            or ""
        ).upper()

        if not symbol:
            continue

        base = extract_mexc_base_symbol(symbol)

        if base.endswith("STOCK"):
            ticker = base[:-5]
            if ticker:
                result[ticker] = symbol

        elif re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", base):
            result.setdefault(base, symbol)

    return result


def find_mexc_contract(ticker, mexc_map):
    return mexc_map.get(normalize_ticker(ticker))


# ============================================================
# SEC EDGAR
# ============================================================

def sec_headers():
    # SEC requires a descriptive User-Agent with contact info.
    # If SEC_EMAIL is missing, SEC requests may be rejected.
    email = SEC_EMAIL or "your-email@example.com"

    return {
        "User-Agent": f"US-Earnings-Bot/4.0 {email}",
        "Accept-Encoding": "gzip, deflate",
        "Accept": "application/json",
    }


def sec_get_json(url):
    response = requests.get(
        url,
        headers=sec_headers(),
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def load_sec_tickers():
    print("Loading SEC ticker database...")

    try:
        data = sec_get_json(SEC_TICKERS_URL)
        result = {}

        for item in data.values():
            ticker = normalize_ticker(item.get("ticker"))
            cik = item.get("cik_str")
            title = item.get("title", "")

            if ticker and cik:
                result[ticker] = {
                    "cik": str(cik).zfill(10),
                    "name": title,
                }

        print(f"SEC ticker database: {len(result)} companies")
        return result

    except Exception as e:
        print(f"SEC ticker error: {e}")
        return {}


def get_sec_submissions(cik):
    cik = str(cik).zfill(10)

    # IMPORTANT:
    # data.sec.gov expects exactly:
    # /submissions/CIK##########.json
    url = SEC_SUBMISSIONS_URL.format(cik=cik)

    try:
        return sec_get_json(url)

    except requests.HTTPError as e:
        status = getattr(e.response, "status_code", None)
        print(f"SEC submissions error {cik}: HTTP {status}")
        return None

    except Exception as e:
        print(f"SEC submissions error {cik}: {e}")
        return None


def sec_recent_filings(cik, ticker=None):
    data = get_sec_submissions(cik)

    if not data:
        return []

    recent = data.get("filings", {}).get("recent", {})

    forms = recent.get("form", [])
    accession_numbers = recent.get("accessionNumber", [])
    filing_dates = recent.get("filingDate", [])
    report_dates = recent.get("reportDate", [])
    acceptance_times = recent.get("acceptanceDateTime", [])
    primary_documents = recent.get("primaryDocument", [])
    items = recent.get("items", [])

    result = []

    for i, form in enumerate(forms):
        if form not in SEC_FORMS:
            continue

        result.append({
            "form": form,
            "accession": (
                accession_numbers[i]
                if i < len(accession_numbers)
                else None
            ),
            "filing_date": (
                filing_dates[i]
                if i < len(filing_dates)
                else None
            ),
            "report_date": (
                report_dates[i]
                if i < len(report_dates)
                else None
            ),
            "acceptance": (
                acceptance_times[i]
                if i < len(acceptance_times)
                else None
            ),
            "primary_document": (
                primary_documents[i]
                if i < len(primary_documents)
                else None
            ),
            "items": (
                items[i]
                if i < len(items)
                else ""
            ),
            "ticker": ticker,
            "cik": str(cik).zfill(10),
        })

    return result


def filing_is_earnings_related(filing):
    form = filing.get("form")

    if form in {"10-Q", "10-K", "6-K"}:
        return True

    if form == "8-K":
        items = str(filing.get("items", ""))
        return any(item in items for item in EARNINGS_8K_ITEMS)

    return False


def parse_sec_acceptance(value):
    if not value:
        return None

    try:
        return datetime.strptime(
            value,
            "%Y%m%d%H%M%S",
        ).replace(tzinfo=timezone.utc)
    except Exception:
        return None


def get_sec_earnings_filings(ticker, cik):
    filings = sec_recent_filings(cik, ticker)

    cutoff = now_utc() - timedelta(hours=SEC_LOOKBACK_HOURS)
    result = []

    for filing in filings:
        if not filing_is_earnings_related(filing):
            continue

        dt = parse_sec_acceptance(filing.get("acceptance"))

        if dt and dt < cutoff:
            continue

        result.append(filing)

    result.sort(
        key=lambda x: x.get("acceptance") or "",
        reverse=True,
    )

    return result


def sec_filing_url(filing):
    cik = str(filing.get("cik", "")).lstrip("0")
    accession = str(filing.get("accession", "")).replace("-", "")
    document = filing.get("primary_document")

    if not cik or not accession:
        return None

    base = (
        "https://www.sec.gov/Archives/edgar/data/"
        f"{cik}/{accession}/"
    )

    return base + document if document else base


def filing_key(ticker, filing):
    raw = "|".join([
        str(ticker),
        str(filing.get("form")),
        str(filing.get("accession")),
        str(filing.get("acceptance")),
    ])

    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ============================================================
# EARNINGS PARSING
# ============================================================

def parse_earnings_event(event):
    ticker = normalize_ticker(
        event.get("symbol") or event.get("ticker")
    )

    if not ticker:
        return None

    date_str = event.get("date")
    hour = event.get("hour")

    if not date_str:
        return None

    report_dt = None

    try:
        day = datetime.strptime(date_str, "%Y-%m-%d").date()

        if str(hour).upper() in {
            "BMO",
            "BEFORE MARKET OPEN",
            "PREMARKET",
        }:
            report_dt = datetime(
                day.year,
                day.month,
                day.day,
                16,
                30,
                tzinfo=DUBAI_TZ,
            )

        elif str(hour).upper() in {
            "AMC",
            "AFTER MARKET CLOSE",
            "AFTER HOURS",
        }:
            report_dt = datetime(
                day.year,
                day.month,
                day.day,
                23,
                0,
                tzinfo=DUBAI_TZ,
            )

    except Exception:
        pass

    return {
        "ticker": ticker,
        "date": date_str,
        "hour": hour,
        "estimate_eps": safe_float(event.get("epsEstimate")),
        "estimate_revenue": safe_float(event.get("revenueEstimate")),
        "actual_eps": safe_float(event.get("epsActual")),
        "actual_revenue": safe_float(event.get("revenueActual")),
        "report_dt": report_dt,
        "raw": event,
    }


# ============================================================
# T-15
# ============================================================

def send_t_minus_alert(event, mexc_symbol):
    ticker = event["ticker"]

    key = f"{ticker}|{event.get('date')}|T15"

    if STATE["t_minus_sent"].get(key):
        return

    report_dt = event.get("report_dt")

    text = (
        "🔔 T−15 MIN — US EARNINGS\n\n"
        f"📌 {ticker}\n\n"
        f"⏰ Отчёт: {fmt_time(report_dt)} Dubai\n\n"
        f"📊 EPS forecast: {format_number(event.get('estimate_eps'))}\n"
        f"💰 Revenue forecast: "
        f"{format_number(event.get('estimate_revenue'))}\n\n"
        f"🟢 MEXC Futures: {mexc_symbol}\n\n"
        "⚠️ Отчёт ожидается примерно через 15 минут."
    )

    if telegram_send(text):
        STATE["t_minus_sent"][key] = True
        save_state(STATE)
        print(f"T-15 SENT: {ticker}")


# ============================================================
# SEC RELEASE
# ============================================================

def detect_sec_release(event, sec_info):
    ticker = event["ticker"]
    cik_data = sec_info.get(ticker)

    if not cik_data:
        return None

    filings = get_sec_earnings_filings(
        ticker,
        cik_data["cik"],
    )

    return filings[0] if filings else None


def send_report_released(event, filing, mexc_symbol):
    ticker = event["ticker"]
    key = filing_key(ticker, filing)

    if STATE["released"].get(key):
        return False

    sec_dt = parse_sec_acceptance(filing.get("acceptance"))

    actual_eps = event.get("actual_eps")
    estimate_eps = event.get("estimate_eps")
    actual_revenue = event.get("actual_revenue")
    estimate_revenue = event.get("estimate_revenue")

    eps_surprise = (
        actual_eps - estimate_eps
        if actual_eps is not None and estimate_eps is not None
        else None
    )

    revenue_surprise = (
        actual_revenue - estimate_revenue
        if actual_revenue is not None and estimate_revenue is not None
        else None
    )

    text = (
        "🚨 REPORT RELEASED\n\n"
        f"📌 {ticker}\n\n"
        f"🕐 SEC timestamp: {fmt_dt(sec_dt)} Dubai\n\n"
        f"📄 SEC form: {filing.get('form', 'N/A')}\n\n"
        "📊 EPS\n"
        f"Forecast: {format_number(estimate_eps)}\n"
        f"Actual:   {format_number(actual_eps)}\n"
        f"Surprise: {format_number(eps_surprise)}\n\n"
        "💰 Revenue\n"
        f"Forecast: {format_number(estimate_revenue)}\n"
        f"Actual:   {format_number(actual_revenue)}\n"
        f"Surprise: {format_number(revenue_surprise)}\n\n"
        f"🟢 MEXC Futures: {mexc_symbol}"
    )

    url = sec_filing_url(filing)
    if url:
        text += f"\n\nSEC filing:\n{url}"

    if telegram_send(text):
        STATE["released"][key] = True
        save_state(STATE)
        print(f"REPORT RELEASED: {ticker}")
        return True

    return False


# ============================================================
# PRICE REACTION
# ============================================================

def reaction_state_key(ticker, filing):
    return f"{ticker}|{filing.get('accession')}"


def record_initial_price(ticker, filing):
    key = reaction_state_key(ticker, filing)
    reactions = STATE["reactions"]

    if key in reactions:
        return reactions[key].get("initial_price")

    price = get_finnhub_quote(ticker)

    reactions[key] = {
        "ticker": ticker,
        "accession": filing.get("accession"),
        "released_at": filing.get("acceptance"),
        "initial_price": price,
        "created": now_utc().isoformat(),
        "checks": {},
    }

    save_state(STATE)
    return price


def update_reaction(ticker, filing, minutes):
    key = reaction_state_key(ticker, filing)
    data = STATE["reactions"].get(key)

    if not data:
        return False

    initial_price = data.get("initial_price")
    if initial_price is None:
        return False

    current_price = get_finnhub_quote(ticker)
    if current_price is None:
        return False

    change = pct_change(initial_price, current_price)

    data["checks"][str(minutes)] = {
        "price": current_price,
        "change": change,
        "timestamp": now_utc().isoformat(),
    }

    save_state(STATE)

    print(
        f"REACTION {ticker} +{minutes}m: "
        f"{format_pct(change)}"
    )

    return True


def send_reaction_summary(ticker, filing):
    key = reaction_state_key(ticker, filing)
    data = STATE["reactions"].get(key)

    if not data:
        return

    lines = [
        "📈 PRICE REACTION",
        "",
        f"📌 {ticker}",
        "",
        f"Initial: {format_number(data.get('initial_price'), 4)}",
    ]

    checks = data.get("checks", {})

    for minutes in REACTION_TIMES:
        item = checks.get(str(minutes))
        if not item:
            continue

        lines.append(
            f"+{minutes} min: "
            f"{format_number(item.get('price'), 4)} "
            f"({format_pct(item.get('change'))})"
        )

    if len(lines) > 5:
        telegram_send("\n".join(lines))


# ============================================================
# MAIN CHECK
# ============================================================

def check_earnings(sec_info, mexc_map):
    print(f"\n[{fmt_dt(now_utc())}] Checking...")

    try:
        raw_events = load_earnings()
    except Exception as e:
        print(f"Finnhub earnings error: {e}")
        return

    for raw_event in raw_events:
        event = parse_earnings_event(raw_event)

        if not event:
            continue

        ticker = event["ticker"]

        mexc_symbol = find_mexc_contract(ticker, mexc_map)

        if MEXC_ONLY and not mexc_symbol:
            continue

        # ---------------- T-15 ----------------

        report_dt = event.get("report_dt")

        if report_dt:
            diff = (report_dt - now_dubai()).total_seconds()

            if 0 <= diff <= T_MINUS_MINUTES * 60:
                send_t_minus_alert(event, mexc_symbol)

        # ---------------- SEC ----------------

        filing = detect_sec_release(event, sec_info)

        if not filing:
            continue

        # ---------------- RELEASE ----------------

        new_release = send_report_released(
            event,
            filing,
            mexc_symbol,
        )

        # ---------------- INITIAL PRICE ----------------

        record_initial_price(ticker, filing)

        acceptance = filing.get("acceptance")
        release_dt = parse_sec_acceptance(acceptance)

        if not release_dt:
            continue

        elapsed = (now_utc() - release_dt).total_seconds()

        # If the bot started after the exact target window,
        # don't try to fabricate a historical quote.
        for minutes in REACTION_TIMES:
            target = minutes * 60

            if target <= elapsed <= target + 90:
                reaction_key = reaction_state_key(ticker, filing)
                checks = STATE["reactions"].get(
                    reaction_key,
                    {},
                ).get("checks", {})

                if str(minutes) not in checks:
                    if update_reaction(ticker, filing, minutes):
                        send_reaction_summary(ticker, filing)


# ============================================================
# CONFIG TEST
# ============================================================

def validate_config():
    missing = []

    if not FINNHUB_API_KEY:
        missing.append("FINNHUB_API_KEY")

    if not TELEGRAM_BOT_TOKEN:
        missing.append("TELEGRAM_BOT_TOKEN")

    if not TELEGRAM_CHAT_ID:
        missing.append("TELEGRAM_CHAT_ID")

    if not SEC_EMAIL:
        print(
            "WARNING: SEC_EMAIL not configured. "
            "Set it to your real email for SEC User-Agent."
        )

    if missing:
        print("Missing configuration:")
        for item in missing:
            print(f"  - {item}")

        print("\nSet variables in .env first.")
        return False

    return True


def print_config_status():
    print("Configuration:")
    print(f"  FINNHUB_API_KEY: {'OK' if FINNHUB_API_KEY else 'MISSING'}")
    print(
        f"  TELEGRAM_BOT_TOKEN: "
        f"{'OK' if TELEGRAM_BOT_TOKEN else 'MISSING'}"
    )
    print(
        f"  TELEGRAM_CHAT_ID: "
        f"{'OK' if TELEGRAM_CHAT_ID else 'MISSING'}"
    )
    print(f"  SEC_EMAIL: {'OK' if SEC_EMAIL else 'MISSING'}")


# ============================================================
# STARTUP
# ============================================================

def print_banner():
    print()
    print("=" * 50)
    print("       US EARNINGS BOT v4.0")
    print("       Finnhub + SEC + MEXC Futures")
    print("       Timezone: Dubai")
    print("=" * 50)
    print()


def main():
    print_banner()

    print_config_status()

    if not validate_config():
        return

    print(f"\nBot started: {fmt_dt(now_utc())}")

    mexc_contracts = load_mexc_contracts()
    mexc_map = build_mexc_stock_map(mexc_contracts)

    print(f"MEXC stock-style mappings: {len(mexc_map)}")

    sec_info = load_sec_tickers()

    telegram_send(
        "🟢 US Earnings Bot v4.0 started\n\n"
        "Finnhub + SEC EDGAR + MEXC Futures\n"
        "Timezone: Dubai"
    )

    while True:
        try:
            check_earnings(sec_info, mexc_map)

        except KeyboardInterrupt:
            print("\nBot stopped.")
            break

        except Exception as e:
            print(f"MAIN LOOP ERROR: {repr(e)}")

        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
