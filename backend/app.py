import ast
import datetime
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import requests
from flask import Flask, jsonify, request

import toss_api

app = Flask(__name__)


# --- CORS: Android 앱(WebViewAssetLoader 출처)에서 직접 호출할 수 있게 허용 ---
@app.after_request
def _add_cors_headers(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Cache-Control"] = "no-store"
    return resp


DATA_DIR = os.environ.get("DATA_DIR", ".")
DB_PATH = os.path.join(DATA_DIR, "stock_tracker.db")

# --------------------------------------------------------------- 스캔 조건
# 종목 대상: 국내 중소형주 자동 스캔 (코스피·코스닥 보통주)
SCAN_MARKETS = ("KOSPI", "KOSDAQ")
SCAN_CAP_MIN = 1500        # 시가총액 하한 (억원)
SCAN_CAP_MAX = 20000       # 시가총액 상한 2조원 (억원)
SCAN_PRICE_MIN = 5000      # 현재가 하한 (원)
SCAN_PRICE_MAX = 100000    # 현재가 상한 (원)
SCAN_TOP_N = 12            # 거래대금 상위 선별 종목 수
SCAN_EXTRA = 6             # 상장 초기 등으로 지표 계산이 안 되는 종목 대체용 예비 후보
PAGE_SIZE = 100
PAGE_WAVE = 6
MAX_PAGES = 14
MIN_BARS = 21              # 20일선까지 계산 가능한 최소 일봉 수

# 네트워크 조회 실패 시 사용하는 안전 폴백 (조건에 맞는 실제 중소형주 12종목)
FALLBACK_STOCKS = [
    ("007810", "코리아써키트", "KOSPI"),
    ("006340", "대원전선", "KOSPI"),
    ("003160", "디아이", "KOSPI"),
    ("001820", "삼화콘덴서", "KOSPI"),
    ("336260", "두산퓨얼셀", "KOSPI"),
    ("356680", "엑스게이트", "KOSDAQ"),
    ("263860", "지니언스", "KOSDAQ"),
    ("456010", "아이씨티케이", "KOSDAQ"),
    ("054920", "한컴위드", "KOSDAQ"),
    ("115500", "케이씨에스", "KOSDAQ"),
    ("089970", "브이엠", "KOSDAQ"),
    ("092870", "엑시콘", "KOSDAQ"),
]

BASE_DEPOSIT = 300000
LOOKBACK_DAYS = 150

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

SIGNAL_TYPES = ["T1_반등", "T2_트렌드", "T3_신고가"]
SIGNAL_PRIORITY = ["T3_신고가", "T2_트렌드", "T1_반등"]
# 이전 버전이 저장한 T3_돌파 기록을 T3_신고가로 읽어 준다 (표시·집계 호환)
LEGACY_SIGNALS = {"T3_돌파": "T3_신고가"}
STATUSES = ["진행중", "익절", "손절", "보류"]
CASH_TIERS = [50000, 100000, 150000, 200000, 300000, 500000]
KST = datetime.timezone(datetime.timedelta(hours=9))


def now_kst():
    return datetime.datetime.now(KST)


# ---------------------------------------------------------------- db helpers
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS bars (
            code TEXT,
            date TEXT,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            volume REAL,
            PRIMARY KEY (code, date)
        );
        CREATE TABLE IF NOT EXISTS stocks (
            code TEXT PRIMARY KEY,
            name TEXT,
            date TEXT,
            close REAL,
            prev_close REAL,
            change_pct REAL,
            ma5 REAL,
            ma20 REAL,
            ma60 REAL,
            rsi REAL,
            high20 REAL,
            signals TEXT
        );
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT,
            name TEXT,
            signal TEXT,
            entry_price REAL,
            entry_date TEXT,
            qty INTEGER,
            status TEXT DEFAULT '진행중',
            memo TEXT DEFAULT '',
            exit_price REAL,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS watchlist (
            code TEXT PRIMARY KEY,
            name TEXT,
            market TEXT,
            market_cap REAL,
            trading_value REAL,
            close REAL,
            rank INTEGER,
            source TEXT,
            updated_at TEXT
        );
        """
    )
    conn.commit()


def meta_get(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(conn, key, value):
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
    conn.commit()


# ------------------------------------------------------------- watchlist db
def active_watchlist(conn):
    return [
        dict(r)
        for r in conn.execute("SELECT * FROM watchlist ORDER BY rank, code").fetchall()
    ]


def save_watchlist(conn, items):
    conn.execute("DELETE FROM watchlist")
    conn.executemany(
        "INSERT OR REPLACE INTO watchlist"
        "(code,name,market,market_cap,trading_value,close,rank,source,updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        [
            (
                it["code"],
                it["name"],
                it.get("market"),
                it.get("market_cap"),
                it.get("trading_value"),
                it.get("close"),
                i + 1,
                it.get("source") or "스캔",
                it.get("updated_at") or now_kst().strftime("%Y-%m-%dT%H:%M:%S%z"),
            )
            for i, it in enumerate(items)
        ],
    )
    conn.commit()


def watchlist_name(conn, code):
    row = conn.execute("SELECT name FROM watchlist WHERE code=?", (code,)).fetchone()
    if row:
        return row["name"]
    row = conn.execute(
        "SELECT name FROM trades WHERE code=? ORDER BY id DESC LIMIT 1", (code,)
    ).fetchone()
    if row:
        return row["name"]
    return code


def held_positions(conn):
    """가상추적 중인 보유 종목 (진행중·보류) — 스캔 조건과 무관하게 계속 추적"""
    rows = conn.execute(
        "SELECT DISTINCT code, name FROM trades WHERE status IN ('진행중', '보류')"
    ).fetchall()
    return [(r["code"], r["name"]) for r in rows]


# ------------------------------------------------------------ indicator math
def rsi14(closes):
    """RSI(14) — 와일더 평활 (첨부 기준안과 동일)"""
    if len(closes) < 16:
        return None
    gains = losses = 0.0
    for i in range(1, 15):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    avg_gain, avg_loss = gains / 14, losses / 14
    for i in range(15, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * 13 + max(d, 0)) / 14
        avg_loss = (avg_loss * 13 + max(-d, 0)) / 14
    if avg_loss == 0:
        return 100.0
    return round(100 - 100 / (1 + avg_gain / avg_loss), 1)


def series(bars):
    return (
        [b["close"] for b in bars],
        [b["high"] for b in bars],
        [b["low"] for b in bars],
        [b["volume"] for b in bars],
        [b["date"] for b in bars],
    )


def ind_at(closes, highs, lows, vols, dates, i):
    """i번째 봉까지의 지표 (그 봉까지의 값만 사용)"""
    if i < 20:
        return None
    c = closes[i]
    prev = closes[i - 1]
    ma5 = sum(closes[i - 4 : i + 1]) / 5
    ma20 = sum(closes[i - 19 : i + 1]) / 20
    high20 = max(closes[i - 20 : i])  # 직전 20거래일 최고 종가
    ind = {
        "date": dates[i],
        "close": c,
        "prev_close": prev,
        "change_pct": (c - prev) / prev * 100 if prev else 0.0,
        "ma5": ma5,
        "ma20": ma20,
        "ma60": sum(closes[i - 59 : i + 1]) / 60 if i >= 59 else None,
        "prev_ma5": sum(closes[i - 5 : i]) / 5,
        "prev_ma20": sum(closes[i - 20 : i]) / 20,
        "high20": high20,
        "low10": min(lows[i - 9 : i + 1]),
        "rsi14": rsi14(closes[: i + 1]),
        "volume": vols[i],
        "avg20_volume": sum(vols[i - 20 : i]) / 20,
    }
    ind["change_pct"] = round(ind["change_pct"], 2)
    ind["signals"] = evaluate_signals(ind)
    return ind


def evaluate_signals(ind):
    """신호 판정 (첨부 기준안)"""
    found = []
    close = ind["close"]
    # T1 반등: 전일 종가가 전일 5일선 이하 -> 당일 5일선 상향, 10일 최저가 +3% 이상, RSI 30 이상
    if (
        ind["prev_close"] <= ind["prev_ma5"]
        and close > ind["ma5"]
        and close >= ind["low10"] * 1.03
        and (ind["rsi14"] or 0) >= 30
    ):
        found.append("T1_반등")
    # T2 트렌드: 전일 종가가 전일 20일선 이하 -> 당일 20일선 상향 + 거래량 20일 평균 1.2배
    if (
        ind["prev_close"] <= ind["prev_ma20"]
        and close > ind["ma20"]
        and ind["volume"] >= ind["avg20_volume"] * 1.2
    ):
        found.append("T2_트렌드")
    # T3 신고가: 60일선 계산 가능 + 직전 20일 최고 종가 돌파 + 5/20/60일선 정배열
    if (
        ind["ma60"] is not None
        and close > ind["high20"]
        and ind["ma5"] > ind["ma20"] > ind["ma60"]
    ):
        found.append("T3_신고가")
    return found


def verdict_text(close, ma5, ma20, high20, signals):
    """5일선 위/아래 · 20일선 위/아래 · 20일 최고 종가 돌파/미달 → 신호"""
    if close is None:
        return "시세 없음"

    def side(ma, label):
        if ma is None:
            return label + " —"
        return label + (" 위" if close > ma else " 아래")

    parts = [side(ma5, "5일선"), side(ma20, "20일선")]
    if high20 is None:
        parts.append("20일 최고 종가 —")
    else:
        parts.append("20일 최고 종가 " + ("돌파" if close > high20 else "미달"))
    return " · ".join(parts) + " → " + (", ".join(signals) if signals else "신호 없음")


def normalize_signal(sig):
    return LEGACY_SIGNALS.get(sig, sig)


def normalize_signals(signals):
    out = []
    for s in signals or []:
        n = normalize_signal(s)
        if n and n not in out:
            out.append(n)
    ordered = [s for s in SIGNAL_PRIORITY if s in out]
    return ordered + [s for s in out if s not in SIGNAL_PRIORITY]


def snapshot(bars):
    """bars: list of dicts date/open/high/low/close/volume -> 지표 dict"""
    if len(bars) < MIN_BARS:
        return None
    closes, highs, lows, vols, dates = series(bars)
    return ind_at(closes, highs, lows, vols, dates, len(bars) - 1)


# ------------------------------------------------------------------- fetching
def _naver_url(code):
    end = datetime.date.today()
    start = end - datetime.timedelta(days=LOOKBACK_DAYS)
    return (
        "https://api.finance.naver.com/siseJson.naver?symbol=%s&requestType=1"
        "&startTime=%s&endTime=%s&timeframe=day"
        % (code, start.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
    )


def fetch_bars(code, timeout=7.5):
    resp = requests.get(_naver_url(code), headers={"User-Agent": UA}, timeout=timeout)
    resp.raise_for_status()
    rows = ast.literal_eval(resp.text.strip())
    out = []
    for row in rows[1:]:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        date = str(row[0]).strip()
        if len(date) == 8:
            date = "%s-%s-%s" % (date[:4], date[4:6], date[6:])
        try:
            out.append(
                {
                    "date": date,
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4]),
                    "volume": float(row[5]) if len(row) > 5 else 0.0,
                }
            )
        except (TypeError, ValueError):
            continue
    out.sort(key=lambda b: b["date"])
    return out


def fetch_many(codes, timeout=6.0):
    """여러 종목 일봉 병렬 조회. {code: bars} (실패·데이터 없음은 빠짐)"""
    result = {}

    def work(code):
        try:
            bars = fetch_bars(code, timeout=timeout)
            if len(bars) >= MIN_BARS:
                return code, bars
        except Exception:
            return code, None
        return code, None

    codes = [c for c in codes if c]
    if not codes:
        return result
    with ThreadPoolExecutor(max_workers=min(12, max(1, len(codes)))) as pool:
        for code, bars in pool.map(work, codes):
            if bars:
                result[code] = bars
    return result


def save_bars(conn, code, bars):
    conn.executemany(
        "INSERT INTO bars(code,date,open,high,low,close,volume) VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(code,date) DO UPDATE SET open=excluded.open, high=excluded.high, "
        "low=excluded.low, close=excluded.close, volume=excluded.volume",
        [
            (code, b["date"], b["open"], b["high"], b["low"], b["close"], b["volume"])
            for b in bars
        ],
    )


def save_snapshot(conn, code, name, snap):
    conn.execute(
        "INSERT INTO stocks(code,name,date,close,prev_close,change_pct,ma5,ma20,ma60,"
        "rsi,high20,signals) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(code) DO UPDATE SET name=excluded.name, date=excluded.date, "
        "close=excluded.close, prev_close=excluded.prev_close, "
        "change_pct=excluded.change_pct, ma5=excluded.ma5, ma20=excluded.ma20, "
        "ma60=excluded.ma60, rsi=excluded.rsi, high20=excluded.high20, "
        "signals=excluded.signals",
        (
            code,
            name,
            snap["date"],
            snap["close"],
            snap["prev_close"],
            snap["change_pct"],
            snap["ma5"],
            snap["ma20"],
            snap["ma60"],
            snap["rsi14"],
            snap["high20"],
            json.dumps(snap["signals"], ensure_ascii=False),
        ),
    )


# ---------------------------------------------------------------- 중소형주 스캔
def _money(value):
    """'11,090,391' 같은 문자열을 숫자로"""
    if value is None:
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _market_page(market, page, timeout=6.0):
    url = (
        "https://m.stock.naver.com/api/stocks/marketValue/%s?page=%d&pageSize=%d"
        % (market, page, PAGE_SIZE)
    )
    resp = requests.get(url, headers={"User-Agent": UA}, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    return data.get("stocks") or []


def _fetch_pages(tasks, timeout):
    """{(market, page): rows} — 실패한 페이지는 None"""
    out = {}

    def work(task):
        market, page = task
        try:
            return market, page, _market_page(market, page, timeout=timeout)
        except Exception:
            return market, page, None

    with ThreadPoolExecutor(max_workers=max(1, min(16, len(tasks)))) as pool:
        for market, page, rows in pool.map(work, tasks):
            out[(market, page)] = rows
    return out


def _scan_market(market, timeout=6.0):
    """시가총액 내림차순 목록을 조건 하한(1,500억) 아래로 내려갈 때까지 페이지 수집"""
    rows = []
    start = 1
    while start <= MAX_PAGES:
        pages = list(range(start, min(start + PAGE_WAVE, MAX_PAGES + 1)))
        fetched = _fetch_pages([(market, p) for p in pages], timeout)
        reached_bottom = False
        for p in pages:
            page_rows = fetched.get((market, p))
            if page_rows is None:  # 조회 실패 페이지는 건너뛴다
                continue
            if not page_rows:
                reached_bottom = True
                continue
            rows.extend(page_rows)
            last_cap = _money(page_rows[-1].get("marketValue"))
            if last_cap is None or last_cap < SCAN_CAP_MIN:
                reached_bottom = True
        if reached_bottom:
            break
        if all(fetched.get((market, p)) is None for p in pages):
            break  # 이 구간이 전부 실패하면 더 진행하지 않는다
        start = pages[-1] + 1
    return rows


def _candidate(market, row):
    """스캔 조건(시총·현재가·보통주)을 통과하면 후보 dict"""
    if str(row.get("stockEndType") or "").lower() != "stock":
        return None  # ETF·ETN 제외
    code = str(row.get("itemCode") or "").strip()
    name = str(row.get("stockName") or "").strip()
    if not code or not name:
        return None
    if not code.endswith("0"):
        return None  # 우선주(끝자리 5·7·9) 제외
    if "스팩" in name or "기업인수목적" in name:
        return None  # 스팩(기업인수목적회사) 제외
    cap = _money(row.get("marketValue"))          # 억원
    price = _money(row.get("closePrice"))         # 원
    trading = _money(row.get("accumulatedTradingValue"))  # 백만원
    if cap is None or price is None:
        return None
    if not (SCAN_CAP_MIN <= cap <= SCAN_CAP_MAX):
        return None
    if not (SCAN_PRICE_MIN <= price <= SCAN_PRICE_MAX):
        return None
    return {
        "code": code,
        "name": name,
        "market": market,
        "market_cap": cap,
        "trading_value": round((trading or 0) / 100.0, 1),  # 억원
        "close": price,
        "source": "스캔",
    }


def scan_candidates(timeout=6.0):
    """코스피·코스닥 중소형주 후보를 거래대금 내림차순으로"""
    market_rows = {}
    with ThreadPoolExecutor(max_workers=len(SCAN_MARKETS)) as pool:
        futures = {m: pool.submit(_scan_market, m, timeout) for m in SCAN_MARKETS}
        for market, fut in futures.items():
            try:
                market_rows[market] = fut.result()
            except Exception:
                market_rows[market] = []

    seen = set()
    candidates = []
    for market, rows in market_rows.items():
        for row in rows:
            cand = _candidate(market, row)
            if not cand or cand["code"] in seen:
                continue
            seen.add(cand["code"])
            candidates.append(cand)
    candidates.sort(key=lambda c: (-(c["trading_value"] or 0), c["code"]))
    return candidates


def fallback_watchlist():
    return [
        {
            "code": code,
            "name": name,
            "market": market,
            "market_cap": None,
            "trading_value": None,
            "source": "폴백",
        }
        for code, name, market in FALLBACK_STOCKS
    ]


def refresh_watchlist(conn, timeout=6.0):
    """중소형주 스캔 → 상위 12종목(+보유 종목) 확정 → 일봉·지표 저장"""
    started = now_kst()
    info = {
        "ok": False,
        "at": started.strftime("%Y-%m-%dT%H:%M:%S"),
        "candidates": 0,
        "picked": [],
        "kept": [],
        "dropped": [],
        "note": "",
    }
    held = held_positions(conn)
    held_codes = {c for c, _ in held}

    try:
        candidates = scan_candidates(timeout=timeout)
    except Exception:
        candidates = []

    info["candidates"] = len(candidates)

    if not candidates:
        # 조회 실패 → 기존 목록 유지, 없으면 폴백 12종목
        current = active_watchlist(conn)
        if not current:
            current = fallback_watchlist()
        have = {w["code"] for w in current}
        for code, name in held:
            if code in have:
                continue
            row = conn.execute("SELECT close FROM stocks WHERE code=?", (code,)).fetchone()
            current.append(
                {
                    "code": code,
                    "name": name,
                    "market": None,
                    "market_cap": None,
                    "trading_value": None,
                    "close": row["close"] if row else None,
                    "source": "보유",
                }
            )
        save_watchlist(conn, current)
        info["note"] = "네이버 금융 스캔 실패 — 기존 목록 유지"
        info["picked"] = [w["name"] for w in current]
        _store_bars(conn, [w["code"] for w in current])
        info.update(refresh_toss_quotes(conn))
        meta_set(conn, "scan", json.dumps(info, ensure_ascii=False))
        return info

    probe = candidates[: SCAN_TOP_N + SCAN_EXTRA]
    name_of = {c["code"]: c["name"] for c in probe}
    name_of.update({code: name for code, name in held})
    fetch_codes = list(name_of.keys())
    bars_map = fetch_many(fetch_codes, timeout=timeout)
    for code, bars in bars_map.items():
        save_bars(conn, code, bars)
        snap = snapshot(bars)
        if snap:
            save_snapshot(conn, code, name_of.get(code, code), snap)
    conn.commit()

    picked = []
    dropped = []
    for cand in probe:
        if len(picked) >= SCAN_TOP_N:
            break
        if cand["code"] in bars_map:
            if cand["code"] in held_codes:
                cand = dict(cand, source="보유")
            picked.append(cand)
        else:
            dropped.append(cand["name"])  # 일봉 부족(신규 상장 등) → 예비 후보로 대체

    # 보유 종목은 조건과 무관하게 추적 대상에 포함
    kept = []
    for code, name in held:
        if any(p["code"] == code for p in picked):
            continue
        row = conn.execute("SELECT * FROM stocks WHERE code=?", (code,)).fetchone()
        kept.append(
            {
                "code": code,
                "name": name,
                "market": None,
                "market_cap": None,
                "trading_value": None,
                "close": row["close"] if row else None,
                "source": "보유",
            }
        )

    save_watchlist(conn, picked + kept)
    info["ok"] = True
    info["picked"] = [p["name"] for p in picked]
    info["kept"] = [
        n for c, n in held if any(w["code"] == c for w in picked + kept)
    ]
    info["dropped"] = dropped
    info["scanned_at"] = now_kst().strftime("%Y-%m-%dT%H:%M:%S")
    info.update(refresh_toss_quotes(conn))
    meta_set(conn, "scan", json.dumps(info, ensure_ascii=False))
    return info


# ------------------------------------------------------------- 토스증권 시세
def _set_quote_status(conn, source, error=""):
    meta_set(conn, "quote_source", source)
    meta_set(conn, "toss_error", error or "")
    meta_set(conn, "quote_checked_at", now_kst().strftime("%Y-%m-%dT%H:%M:%S"))


def toss_quote_status(conn):
    """헬스체크·로드 응답에 넣는 시세 소스 상태."""
    configured = toss_api.is_configured()
    source = meta_get(conn, "quote_source")
    if source not in ("toss", "naver"):
        source = "toss" if configured else "naver"
    return {
        "quote_source": source,
        "toss_configured": configured,
        "toss_error": meta_get(conn, "toss_error") or None,
    }


def refresh_toss_quotes(conn, timeout=6.0):
    """토스증권 Open API 로 추적 종목 현재가를 받아 meta 에 저장한다.

    - 키 미설정 → quote_source "naver" (네이버 금융 값 그대로 사용)
    - 조회 성공 → quote_source "toss", 종목별 현재가·시각 저장(지표는 네이버 일봉 기준 유지)
    - 조회 실패 → quote_source "naver" + toss_error 에 해결 방법 메시지(네이버 값으로 폴백)
    """
    configured = toss_api.is_configured()
    result = {
        "quote_source": "naver",
        "toss_configured": configured,
        "toss_error": None,
        "toss_updated": 0,
    }
    if not configured:
        meta_set(conn, "toss_quotes", "{}")
        _set_quote_status(conn, "naver", "")
        return result

    codes = []
    for w in active_watchlist(conn):
        if w["code"] and w["code"] not in codes:
            codes.append(w["code"])
    for code, _ in held_positions(conn):
        if code and code not in codes:
            codes.append(code)
    if not codes:
        result["toss_error"] = "토스증권 API 로 조회할 종목이 없습니다."
        meta_set(conn, "toss_quotes", "{}")
        _set_quote_status(conn, "naver", result["toss_error"])
        return result

    try:
        quotes = toss_api.get_prices(codes, timeout=timeout)
    except Exception as e:
        result["toss_error"] = str(e) or "토스증권 API 시세 조회에 실패했습니다."
        meta_set(conn, "toss_quotes", "{}")
        _set_quote_status(conn, "naver", result["toss_error"])
        return result

    picked = {}
    for code in codes:
        q = (quotes or {}).get(code.upper()) or (quotes or {}).get(code)
        if q and q.get("price"):
            picked[code] = q
    if not picked:
        result["toss_error"] = (
            "토스증권 API 응답에서 시세를 찾지 못했습니다. 종목 코드·응답 형식을 확인해 주세요."
        )
        meta_set(conn, "toss_quotes", "{}")
        _set_quote_status(conn, "naver", result["toss_error"])
        return result

    meta_set(conn, "toss_quotes", json.dumps(picked, ensure_ascii=False))
    result["quote_source"] = "toss"
    result["toss_updated"] = len(picked)
    if len(picked) < len(codes):
        missing = [c for c in codes if c not in picked]
        result["toss_error"] = "일부 종목은 토스 시세가 없어 네이버 값을 유지했습니다: " + ", ".join(missing)
    _set_quote_status(conn, "toss", result["toss_error"] or "")
    return result


def stored_toss_quotes(conn):
    """마지막 토스 조회가 성공했을 때 저장해 둔 종목별 현재가."""
    if meta_get(conn, "quote_source") != "toss":
        return {}
    try:
        data = json.loads(meta_get(conn, "toss_quotes") or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _quote_date(timestamp):
    """토스 timestamp(ISO8601)에서 KST 날짜(YYYY-MM-DD) 추출."""
    if not timestamp:
        return None
    s = str(timestamp).strip()
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(KST)
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return s[:10] if len(s) >= 10 else None


def apply_toss_overlay(snap, quote):
    """종목 스냅샷에 토스 현재가를 덮어쓴다(close·change_pct·date 만).

    이동평균·RSI·신호 같은 지표는 네이버 일봉으로 계산한 값을 그대로 둔다.
    """
    price = quote.get("price")
    if not price or price <= 0:
        return snap
    qdate = _quote_date(quote.get("timestamp"))
    old_date = snap.get("date")
    old_close = snap.get("close")
    if qdate and old_date and qdate != old_date:
        prev = old_close          # 토스 시세가 네이버 일봉보다 최신 날짜 → 전일 종가는 네이버 최신 종가
    elif snap.get("prev_close") is not None:
        prev = snap.get("prev_close")
    else:
        prev = old_close
    snap["close"] = price
    if qdate:
        snap["date"] = qdate
    if prev:
        snap["change_pct"] = round((price - prev) / prev * 100, 2)
    return snap


def _store_bars(conn, codes):
    bars_map = fetch_many(codes)
    for code, bars in bars_map.items():
        save_bars(conn, code, bars)
        snap = snapshot(bars)
        if snap:
            save_snapshot(conn, code, watchlist_name(conn, code), snap)
    conn.commit()


# --------------------------------------------------------------- initialization
def seed_new_trades(conn):
    """최근 20거래일 신호를 가상추적 초기 데이터로 1회 시드"""
    latest_dates = [
        r["date"] for r in conn.execute("SELECT date FROM stocks WHERE date IS NOT NULL")
    ]
    if not latest_dates:
        return 0
    end_date = max(latest_dates)
    created = 0
    for w in active_watchlist(conn):
        code, name = w["code"], w["name"]
        rows = conn.execute(
            "SELECT date, high, low, close, volume FROM bars WHERE code=? ORDER BY date",
            (code,),
        ).fetchall()
        if len(rows) < 25:
            continue
        bars = [dict(r) for r in rows]
        closes, highs, lows, vols, dates = series(bars)
        start_i = max(20, len(closes) - 20)
        prev_ind = ind_at(closes, highs, lows, vols, dates, start_i - 1)
        prev_sigs = set(prev_ind["signals"]) if prev_ind else set()
        for i in range(start_i, len(closes)):
            ind = ind_at(closes, highs, lows, vols, dates, i)
            sigs = ind["signals"] if ind else []
            fresh = [s for s in SIGNAL_PRIORITY if s in sigs and s not in prev_sigs]
            prev_sigs = set(sigs)
            if not fresh:
                continue
            sig = fresh[0]
            entry = closes[i]
            qty = max(1, int(BASE_DEPOSIT // entry))
            conn.execute(
                "INSERT INTO trades(code,name,signal,entry_price,entry_date,qty,status,"
                "memo,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    code,
                    name,
                    sig,
                    entry,
                    dates[i],
                    qty,
                    "진행중",
                    "최근 1개월 신호 자동 시드",
                    end_date,
                ),
            )
            created += 1
    conn.commit()
    return created


def ensure_ready(conn):
    """종목 목록이 없으면 스캔, 최초 실행이면 일봉·시드·예수금 준비"""
    if not active_watchlist(conn):
        refresh_watchlist(conn)
    if meta_get(conn, "seeded") == "1":
        return False

    watch = active_watchlist(conn)
    have = set(r["code"] for r in conn.execute("SELECT DISTINCT code FROM bars"))
    need = [w["code"] for w in watch if w["code"] not in have]
    if need:
        _store_bars(conn, need)
    have_after = set(r["code"] for r in conn.execute("SELECT DISTINCT code FROM bars"))
    if watch and all(w["code"] in have_after for w in watch):
        seed_new_trades(conn)
        meta_set(conn, "seeded", "1")
        if meta_get(conn, "deposit") is None:
            meta_set(conn, "deposit", BASE_DEPOSIT)
        return True
    return False


# --------------------------------------------------------------- computation
def mean(values):
    vals = [v for v in values if v is not None]
    return (sum(vals) / len(vals)) if vals else None


def trade_metrics(conn, t):
    rows = conn.execute(
        "SELECT date, close FROM bars WHERE code=? AND date>=? ORDER BY date",
        (t["code"], t["entry_date"]),
    ).fetchall()
    all_rows = conn.execute(
        "SELECT close FROM bars WHERE code=? ORDER BY date", (t["code"],)
    ).fetchall()
    entry = t["entry_price"]
    current = all_rows[-1]["close"] if all_rows else None
    t1 = None
    peak = trough = None
    if entry:
        if rows:
            current = rows[-1]["close"]
            closes = [r["close"] for r in rows]
            if len(closes) > 1:
                t1 = (closes[1] - entry) / entry * 100
            peak = (max(closes) - entry) / entry * 100
            trough = (min(closes) - entry) / entry * 100
        elif current is not None:
            peak = trough = (current - entry) / entry * 100
    current_return = (current - entry) / entry * 100 if current and entry else None
    status = t["status"] or "진행중"
    exit_price = t["exit_price"]
    if status in ("익절", "손절") and exit_price:
        result_return = (exit_price - entry) / entry * 100 if entry else None
    else:
        result_return = current_return
    cost = (entry or 0) * (t["qty"] or 0)
    pnl = cost * (result_return or 0) / 100 if cost else 0.0
    return {
        "id": t["id"],
        "code": t["code"],
        "name": t["name"],
        "signal": normalize_signal(t["signal"]),
        "signal_raw": t["signal"],
        "entry_price": entry,
        "entry_date": t["entry_date"],
        "qty": t["qty"],
        "status": status,
        "memo": t["memo"] or "",
        "exit_price": exit_price,
        "current_price": current,
        "current_return": current_return,
        "t1_return": t1,
        "peak_return": peak,
        "trough_return": trough,
        "result_return": result_return,
        "cost": cost,
        "pnl": pnl,
    }


def type_stats(trades, sig):
    rows = [t for t in trades if t["signal"] == sig]
    won = [t for t in rows if t["status"] == "익절"]
    lost = [t for t in rows if t["status"] == "손절"]
    decided = len(won) + len(lost)
    rets = [t["result_return"] for t in rows if t["result_return"] is not None]
    t1s = [t["t1_return"] for t in rows if t["t1_return"] is not None]
    return {
        "signal": sig,
        "n": len(rows),
        "ongoing": len([t for t in rows if t["status"] == "진행중"]),
        "hold": len([t for t in rows if t["status"] == "보류"]),
        "won": len(won),
        "lost": len(lost),
        "decided": decided,
        "win_rate": (len(won) / decided * 100) if decided else None,
        "avg_return": mean(rets),
        "avg_t1_return": mean(t1s),
        "best_return": max(rets) if rets else None,
        "worst_return": min(rets) if rets else None,
    }


def trade_brief(t):
    if not t:
        return None
    return {
        "id": t["id"],
        "code": t["code"],
        "name": t["name"],
        "signal": t["signal"],
        "entry_date": t["entry_date"],
        "entry_price": t["entry_price"],
        "current_price": t["current_price"],
        "result_return": t["result_return"],
        "t1_return": t["t1_return"],
        "peak_return": t["peak_return"],
        "status": t["status"],
        "qty": t["qty"],
    }


def build_cash_steps(stocks, deposit):
    """예수금 구간별 매수 가능 종목 수 (현재 시세 기준 동적 계산)"""
    priced = sorted(
        [(s["close"], s["code"], s["name"]) for s in stocks if s.get("close")],
        key=lambda x: (x[0], x[1]),
    )
    tiers = sorted(set(CASH_TIERS + ([int(deposit)] if deposit else [])))
    steps = []
    prev = 0
    for cash in tiers:
        names = [p[2] for p in priced if p[0] <= cash]
        is_deposit = bool(deposit) and cash == int(deposit)
        if len(names) == prev and not is_deposit:
            continue
        added = names[prev:]
        steps.append(
            {
                "cash": cash,
                "stocks": len(names),
                "added": added,
                "names": (("+ " + " · ".join(added)) if (added and steps) else " · ".join(added)),
                "is_deposit": is_deposit,
            }
        )
        prev = len(names)
    return steps


def build_payload(conn):
    watch = active_watchlist(conn)
    toss_quotes = stored_toss_quotes(conn)
    stocks = []
    for w in watch:
        code, name = w["code"], w["name"]
        bars = [
            dict(r)
            for r in conn.execute(
                "SELECT date,open,high,low,close,volume FROM bars WHERE code=? ORDER BY date",
                (code,),
            )
        ]
        snap = snapshot(bars)
        if snap is None:
            row = conn.execute("SELECT * FROM stocks WHERE code=?", (code,)).fetchone()
            if not row:
                continue
            signals = normalize_signals(json.loads(row["signals"] or "[]"))
            snap = {
                "date": row["date"],
                "close": row["close"],
                "prev_close": row["prev_close"],
                "change_pct": row["change_pct"],
                "ma5": row["ma5"],
                "ma20": row["ma20"],
                "ma60": row["ma60"],
                "prev_ma5": None,
                "prev_ma20": None,
                "high20": row["high20"],
                "low10": None,
                "rsi14": row["rsi"],
                "volume": None,
                "avg20_volume": None,
                "signals": signals,
            }
        snap = dict(snap)
        snap["code"] = code
        snap["name"] = name
        snap["market"] = w.get("market")
        snap["market_cap"] = w.get("market_cap")
        snap["trading_value"] = w.get("trading_value")
        snap["rank"] = w.get("rank")
        snap["source"] = w.get("source")
        quote = toss_quotes.get(code)
        if quote:
            apply_toss_overlay(snap, quote)
            snap["quote_source"] = "toss"
        else:
            snap["quote_source"] = "naver"
        snap["rsi"] = snap.get("rsi14")
        snap["high20"] = snap.get("high20")
        snap["signal"] = ", ".join(snap["signals"]) if snap["signals"] else "없음"
        snap["why"] = verdict_text(
            snap["close"], snap["ma5"], snap["ma20"], snap["high20"], snap["signals"]
        )
        stocks.append(snap)

    trades = [
        trade_metrics(conn, dict(row))
        for row in conn.execute("SELECT * FROM trades ORDER BY entry_date DESC, id DESC")
    ]
    deposit = float(meta_get(conn, "deposit", BASE_DEPOSIT) or BASE_DEPOSIT)

    ongoing = [t for t in trades if t["status"] in ("진행중", "보류")]
    cost = sum(t["cost"] for t in ongoing)
    value = sum((t["current_price"] or t["entry_price"]) * t["qty"] for t in ongoing)
    pnl = value - cost
    won = [t for t in trades if t["status"] == "익절"]
    lost = [t for t in trades if t["status"] == "손절"]
    hold = [t for t in trades if t["status"] == "보류"]
    running = [t for t in trades if t["status"] == "진행중"]
    closed = len(won) + len(lost)
    returns = [t["result_return"] for t in trades if t["result_return"] is not None]
    t1s = [t["t1_return"] for t in trades if t["t1_return"] is not None]
    dates = [s["date"] for s in stocks if s["date"]]
    scored = [t for t in trades if t["result_return"] is not None]
    best = max(scored, key=lambda t: t["result_return"]) if scored else None
    worst = min(scored, key=lambda t: t["result_return"]) if scored else None

    try:
        scan_info = json.loads(meta_get(conn, "scan") or "{}")
    except ValueError:
        scan_info = {}

    quote_status = toss_quote_status(conn)

    return {
        "deposit": deposit,
        "data_date": max(dates) if dates else None,
        "seeded": meta_get(conn, "seeded") == "1",
        "quote_source": quote_status["quote_source"],
        "toss_configured": quote_status["toss_configured"],
        "toss_error": quote_status["toss_error"],
        "scan": {
            "conditions": {
                "market_cap_min": SCAN_CAP_MIN,
                "market_cap_max": SCAN_CAP_MAX,
                "price_min": SCAN_PRICE_MIN,
                "price_max": SCAN_PRICE_MAX,
                "top_n": SCAN_TOP_N,
                "markets": list(SCAN_MARKETS),
            },
            "at": scan_info.get("at"),
            "ok": scan_info.get("ok"),
            "candidates": scan_info.get("candidates"),
            "kept": scan_info.get("kept") or [],
            "dropped": scan_info.get("dropped") or [],
            "note": scan_info.get("note") or "",
        },
        "account": {
            "deposit": deposit,
            "cost": cost,
            "value": value,
            "pnl": pnl,
            "pnl_rate": (pnl / cost * 100) if cost else 0.0,
            "cash_left": deposit - cost,
            "ongoing_count": len(running),
            "hold_count": len(hold),
        },
        "stats": {
            "total": len(trades),
            "ongoing": len(running),
            "won": len(won),
            "lost": len(lost),
            "hold": len(hold),
            "closed": closed,
            "win_rate": (len(won) / closed * 100) if closed else None,
            "avg_return": mean(returns),
            "avg_t1_return": mean(t1s),
            "total_pnl": sum(t["pnl"] for t in trades),
        },
        "types": [type_stats(trades, sig) for sig in SIGNAL_TYPES],
        "best": trade_brief(best),
        "worst": trade_brief(worst),
        "cash_steps": build_cash_steps(stocks, deposit),
        "stocks": stocks,
        "trades": trades,
    }


# --------------------------------------------------------------------- routes
@app.get("/api/load")
def api_load():
    conn = get_db()
    init_db(conn)
    try:
        ensure_ready(conn)
        return jsonify(build_payload(conn))
    finally:
        conn.close()


@app.post("/api/refresh-quotes")
def api_refresh():
    conn = get_db()
    init_db(conn)
    try:
        info = refresh_watchlist(conn)
        payload = build_payload(conn)
        failed = []
        for w in active_watchlist(conn):
            row = conn.execute(
                "SELECT date FROM stocks WHERE code=?", (w["code"],)
            ).fetchone()
            if not row or not row["date"]:
                failed.append(w["name"])
        payload["refresh"] = {
            "updated": len([s for s in payload["stocks"] if s.get("date")]),
            "failed": failed,
            "scan_ok": info.get("ok"),
            "scanned_at": info.get("scanned_at") or info.get("at"),
            "candidates": info.get("candidates"),
            "kept": info.get("kept") or [],
            "dropped": info.get("dropped") or [],
            "note": info.get("note") or "",
            "quote_source": payload.get("quote_source"),
            "toss_configured": payload.get("toss_configured"),
            "toss_error": payload.get("toss_error"),
            "toss_updated": info.get("toss_updated") or 0,
        }
        return jsonify(payload)
    finally:
        conn.close()


@app.post("/api/paper-trade")
def api_paper_trade():
    body = request.get_json(silent=True) or {}
    conn = get_db()
    init_db(conn)
    try:
        if body.get("id") is not None:
            tid = int(body["id"])
            row = conn.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone()
            if not row:
                return jsonify(ok=False, error="기록을 찾을 수 없습니다."), 404
            status = body.get("status", row["status"])
            if status not in STATUSES:
                return jsonify(ok=False, error="잘못된 상태입니다."), 400
            memo = body.get("memo", row["memo"] or "")
            exit_price = row["exit_price"]
            if status in ("익절", "손절") and row["exit_price"] is None:
                snap = conn.execute(
                    "SELECT close FROM stocks WHERE code=?", (row["code"],)
                ).fetchone()
                exit_price = body.get("exit_price") or (snap["close"] if snap else None)
            if status in ("진행중", "보류"):
                exit_price = None
            conn.execute(
                "UPDATE trades SET status=?, memo=?, exit_price=? WHERE id=?",
                (status, memo, exit_price, tid),
            )
            conn.commit()
            updated = trade_metrics(
                conn, dict(conn.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone())
            )
            return jsonify(ok=True, trade=updated)

        code = str(body.get("code", "")).strip()
        known = conn.execute("SELECT name FROM watchlist WHERE code=?", (code,)).fetchone()
        if not known:
            known = conn.execute(
                "SELECT name FROM trades WHERE code=? ORDER BY id DESC LIMIT 1", (code,)
            ).fetchone()
        if not known:
            return jsonify(ok=False, error="스캔 목록에 없는 코드입니다."), 400
        name = known["name"]
        snap = conn.execute("SELECT * FROM stocks WHERE code=?", (code,)).fetchone()
        entry_price = body.get("entry_price")
        if entry_price in (None, ""):
            entry_price = snap["close"] if snap else None
        try:
            entry_price = float(entry_price)
        except (TypeError, ValueError):
            return jsonify(ok=False, error="진입가를 확인하세요."), 400
        if entry_price <= 0:
            return jsonify(ok=False, error="진입가는 0보다 커야 합니다."), 400
        signal = normalize_signal(body.get("signal") or "직접입력")
        entry_date = body.get("entry_date") or (
            snap["date"] if snap else datetime.date.today().isoformat()
        )
        memo = body.get("memo") or ""
        qty = body.get("qty")
        if qty in (None, "", 0):
            deposit = float(meta_get(conn, "deposit", BASE_DEPOSIT) or BASE_DEPOSIT)
            qty = max(1, int(deposit // entry_price))
        try:
            qty = max(1, int(qty))
        except (TypeError, ValueError):
            qty = 1
        cur = conn.execute(
            "INSERT INTO trades(code,name,signal,entry_price,entry_date,qty,status,memo,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (
                code,
                name,
                signal,
                entry_price,
                str(entry_date),
                qty,
                "진행중",
                memo,
                datetime.date.today().isoformat(),
            ),
        )
        conn.commit()
        new_id = cur.lastrowid
        trade = trade_metrics(
            conn, dict(conn.execute("SELECT * FROM trades WHERE id=?", (new_id,)).fetchone())
        )
        return jsonify(ok=True, trade=trade)
    finally:
        conn.close()


@app.delete("/api/paper-trade/<int:tid>")
def api_delete_trade(tid):
    conn = get_db()
    init_db(conn)
    try:
        row = conn.execute("SELECT id FROM trades WHERE id=?", (tid,)).fetchone()
        if not row:
            return jsonify(ok=False, error="기록을 찾을 수 없습니다."), 404
        conn.execute("DELETE FROM trades WHERE id=?", (tid,))
        conn.commit()
        return jsonify(ok=True, deleted=tid)
    finally:
        conn.close()


@app.post("/api/settings")
def api_settings():
    body = request.get_json(silent=True) or {}
    try:
        deposit = float(body.get("deposit"))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="예수금 금액을 확인하세요."), 400
    if deposit < 0:
        return jsonify(ok=False, error="예수금은 0원 이상이어야 합니다."), 400
    conn = get_db()
    init_db(conn)
    try:
        meta_set(conn, "deposit", int(deposit) if deposit == int(deposit) else deposit)
        return jsonify(ok=True, deposit=deposit)
    finally:
        conn.close()


@app.get("/api/health")
def api_health():
    conn = get_db()
    init_db(conn)
    try:
        status = toss_quote_status(conn)
    finally:
        conn.close()
    return jsonify(
        ok=True,
        quote_source=status["quote_source"],
        toss_configured=status["toss_configured"],
        toss_error=status["toss_error"],
    )


@app.get("/api/ip")
def api_ip():
    """서버의 공인 IP 확인용(토스증권 WTS 허용 IP 등록에 사용)."""
    ip = toss_api.get_outbound_ip()
    if not ip:
        return jsonify(
            ok=False,
            error="공인 IP를 확인하지 못했습니다. 서버에서 `curl https://ifconfig.me` 로 확인해 주세요.",
        ), 502
    return jsonify(
        ok=True,
        ip=ip,
        note="이 IP를 토스증권 PC WTS > Open API 설정의 허용 IP에 등록하세요.",
    )


if __name__ == "__main__":
    app.run(
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "5000")),
        debug=False,
    )
