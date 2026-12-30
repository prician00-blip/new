"""토스증권 Open API 시세 조회 클라이언트 (독립 모듈).

공식 문서: https://developers.tossinvest.com/docs
- Base URL: https://openapi.tossinvest.com  (환경변수 TOSS_BASE_URL 로 변경 가능)
- 인증: OAuth 2.0 Client Credentials
    POST /oauth2/token
    Content-Type: application/x-www-form-urlencoded
    grant_type=client_credentials&client_id=...&client_secret=...
    -> {"access_token": "...", "token_type": "Bearer", "expires_in": 86400}
- 현재가 조회 (시세는 토큰만 필요, X-Tossinvest-Account 헤더 없음)
    GET /api/v1/prices?symbols=005930,000660   (콤마 구분, 최대 200종목, 초당 10회 제한)
    -> {"result": [{"symbol": "005930", "timestamp": "2026-03-25T09:30:00.123+09:00",
                    "lastPrice": "72000", "currency": "KRW"}]}
- 캔들 차트: GET /api/v1/candles (필요할 때 확장)

주의
- client_id / client_secret 은 환경변수에서만 읽는다. 코드·저장소에 하드코딩하지 않는다.
- 토스증권은 WTS > Open API 설정에 등록한 허용 IP 에서만 호출을 받는다. 서버의 고정
  공인 IP 가 등록되지 않았으면 403 이 돌아오며, 이 모듈은 그 경우 해결 방법을 담은
  한국어 메시지를 TossAPIError 로 올려 보낸다.
- 응답 JSON 구조는 공개 문서 기준으로 파싱하되, 명세가 바뀌었을 수 있으므로
  (result/data 배열, lastPrice/price, symbol/code 등) 방어적으로 읽는다.
"""
import os
import threading
import time

import requests

DEFAULT_BASE_URL = "https://openapi.tossinvest.com"
MAX_SYMBOLS_PER_REQUEST = 200
TOKEN_EXPIRY_MARGIN = 60   # 만료 60초 전에 미리 재발급
DEFAULT_TIMEOUT = 6.0
BATCH_INTERVAL = 0.15      # /api/v1/prices 초당 10회 제한 → 배치 사이 최소 간격(초)
IP_LOOKUP_URL = "https://ifconfig.me/ip"

# 메모리 토큰 캐시 (프로세스 전역, 스레드 안전)
_token = None
_token_expires_at = 0.0    # time.monotonic() 기준 만료 시각
_token_lock = threading.Lock()


class TossAPIError(Exception):
    """토스증권 API 오류. 메시지는 사용자에게 그대로 보여 줄 수 있는 한국어."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _env(name):
    return (os.environ.get(name) or "").strip()


def base_url():
    return (_env("TOSS_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")


def is_configured():
    """TOSS_CLIENT_ID 와 TOSS_CLIENT_SECRET 이 모두 있으면 True."""
    return bool(_env("TOSS_CLIENT_ID") and _env("TOSS_CLIENT_SECRET"))


def reset_cache():
    """테스트용: 메모리 토큰 캐시 초기화."""
    global _token, _token_expires_at
    with _token_lock:
        _token = None
        _token_expires_at = 0.0


def _status_message(status, snippet="", during="시세 조회"):
    snippet = (snippet or "").strip().replace("\n", " ")[:200]
    if status == 401:
        return (
            "토스증권 API 인증에 실패했습니다(401). "
            "TOSS_CLIENT_ID · TOSS_CLIENT_SECRET 값이 올바른지, 발급한 키가 아직 유효한지 확인해 주세요."
        )
    if status == 403:
        return (
            "토스증권 API 접근이 거부되었습니다(403). "
            "토스증권 PC WTS > Open API 설정에서 이 서버의 고정 공인 IP 를 허용 IP 로 등록했는지 확인해 주세요. "
            "(서버 공인 IP 는 백엔드의 GET /api/ip 또는 서버에서 `curl https://ifconfig.me` 로 확인)"
        )
    if status == 429:
        return "토스증권 API 호출 한도를 초과했습니다(429). 잠시 후 다시 시도해 주세요."
    extra = (" — " + snippet) if snippet else ""
    return "토스증권 API %s 실패(%s)%s" % (during, status, extra)


def _response_snippet(resp):
    try:
        return resp.text or ""
    except Exception:
        return ""


def _parse_json(resp):
    try:
        return resp.json()
    except Exception:
        return None


def get_access_token(force=False, timeout=DEFAULT_TIMEOUT):
    """OAuth2 Client Credentials 토큰 발급. 만료 60초 전까지 메모리 캐시 재사용."""
    global _token, _token_expires_at
    with _token_lock:
        now = time.monotonic()
        if not force and _token and now < _token_expires_at:
            return _token

        client_id = _env("TOSS_CLIENT_ID")
        client_secret = _env("TOSS_CLIENT_SECRET")
        if not client_id or not client_secret:
            raise TossAPIError(
                "토스증권 API 키가 설정되지 않았습니다. TOSS_CLIENT_ID · TOSS_CLIENT_SECRET 환경변수를 설정해 주세요."
            )

        url = base_url() + "/oauth2/token"
        # 반드시 application/x-www-form-urlencoded (JSON 아님)
        try:
            resp = requests.post(
                url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=timeout,
            )
        except requests.RequestException as e:
            raise TossAPIError("토스증권 API 에 연결하지 못했습니다: %s" % e)

        if resp.status_code != 200:
            raise TossAPIError(
                _status_message(resp.status_code, _response_snippet(resp), "토큰 발급"),
                status=resp.status_code,
            )

        payload = _parse_json(resp)
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not token:
            raise TossAPIError("토스증권 토큰 응답에 access_token 이 없습니다. 응답 형식을 확인해 주세요.")

        try:
            expires_in = int(payload.get("expires_in") or 86400)
        except (TypeError, ValueError):
            expires_in = 86400
        # 만료 60초 전에 미리 재발급 (expires_in 이 아주 짧아도 최소 30초는 캐시)
        ttl = max(30, expires_in - TOKEN_EXPIRY_MARGIN)

        _token = token
        _token_expires_at = time.monotonic() + ttl
        return _token


def _extract_items(payload):
    """응답에서 종목 배열 추출: list, {"result": [...]}, {"data": [...]}, 중첩 형태 모두 허용."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for container in (payload, payload.get("data") if isinstance(payload.get("data"), dict) else None):
            if not isinstance(container, dict):
                continue
            for key in ("result", "data", "prices", "items", "stocks"):
                value = container.get(key)
                if isinstance(value, list):
                    return value
    return []


def _to_float(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _parse_item(item):
    """항목 하나에서 symbol/가격/시각/통화 추출. 필수 값이 없으면 None."""
    if not isinstance(item, dict):
        return None
    symbol = None
    for key in ("symbol", "code", "ticker", "symbolCode"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            symbol = value.strip()
            break
    price = None
    for key in ("lastPrice", "price", "close", "currentPrice", "last_price", "tradePrice"):
        if key in item:
            price = _to_float(item.get(key))
            if price is not None:
                break
    if not symbol or price is None or price <= 0:
        return None
    timestamp = None
    for key in ("timestamp", "time", "date", "lastTradeTime", "tradeTime"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            timestamp = value.strip()
            break
    currency = item.get("currency")
    return {
        "symbol": symbol,
        "price": price,
        "currency": currency if isinstance(currency, str) else None,
        "timestamp": timestamp,
    }


def _request_prices(symbols, token, timeout):
    url = base_url() + "/api/v1/prices"
    resp = requests.get(
        url,
        params={"symbols": ",".join(symbols)},
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
        timeout=timeout,
    )
    return resp


def get_prices(symbols, timeout=DEFAULT_TIMEOUT):
    """여러 종목 현재가 조회 → {SYMBOL(대문자): {"symbol","price","currency","timestamp"}}.

    - 200종목 단위로 자동 배치 (초당 10회 제한을 넘지 않도록 배치 사이 간격)
    - 401 이면 토큰을 강제 재발급해 1회 재시도
    - 403(허용 IP 미등록)·429(호출 한도) 등은 해결 방법을 담은 TossAPIError 로 올림
    """
    wanted = []
    seen = set()
    for s in symbols or []:
        if s is None:
            continue
        code = str(s).strip()
        if not code:
            continue
        key = code.upper()
        if key in seen:
            continue
        seen.add(key)
        wanted.append(code)
    if not wanted:
        return {}

    if not is_configured():
        raise TossAPIError(
            "토스증권 API 키가 설정되지 않았습니다. TOSS_CLIENT_ID · TOSS_CLIENT_SECRET 환경변수를 설정해 주세요."
        )

    batches = [
        wanted[i:i + MAX_SYMBOLS_PER_REQUEST]
        for i in range(0, len(wanted), MAX_SYMBOLS_PER_REQUEST)
    ]
    token = get_access_token(timeout=timeout)
    out = {}
    refreshed = False

    for idx, batch in enumerate(batches):
        if idx > 0:
            time.sleep(BATCH_INTERVAL)
        try:
            resp = _request_prices(batch, token, timeout)
        except requests.RequestException as e:
            raise TossAPIError("토스증권 API 시세 조회에 연결하지 못했습니다: %s" % e)

        if resp.status_code == 401 and not refreshed:
            # 토큰이 만료·무효화(다른 곳에서 재발급 등)된 경우 한 번만 새 토큰으로 재시도
            refreshed = True
            token = get_access_token(force=True, timeout=timeout)
            try:
                resp = _request_prices(batch, token, timeout)
            except requests.RequestException as e:
                raise TossAPIError("토스증권 API 시세 조회에 연결하지 못했습니다: %s" % e)

        if resp.status_code != 200:
            raise TossAPIError(
                _status_message(resp.status_code, _response_snippet(resp), "시세 조회"),
                status=resp.status_code,
            )

        items = _extract_items(_parse_json(resp))
        for item in items:
            parsed = _parse_item(item)
            if not parsed:
                continue
            out[parsed["symbol"].upper()] = parsed
    return out


def get_outbound_ip(timeout=3.0):
    """서버의 공인 IP 조회(디버그용 /api/ip 에서만 호출). 실패하면 None."""
    try:
        resp = requests.get(IP_LOOKUP_URL, timeout=timeout, headers={"User-Agent": "curl/8.0"})
        text = (resp.text or "").strip()
        if resp.status_code == 200 and text and len(text) <= 64 and " " not in text:
            return text
    except Exception:
        pass
    return None
