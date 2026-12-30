#!/usr/bin/env python3
"""토스증권 Open API 연동(backend/toss_api.py + backend/app.py) 테스트.

모든 HTTP 호출은 mock — 네트워크를 쓰지 않습니다.
Run: python3 -m unittest tests/test_toss_backend.py -v
"""
import datetime
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import toss_api  # noqa: E402
import app as backend  # noqa: E402


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else (
            "{}" if payload is None else str(payload)
        )

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def token_env(**overrides):
    env = {
        "TOSS_CLIENT_ID": "test-client-id",
        "TOSS_CLIENT_SECRET": "test-client-secret",
    }
    env.update(overrides)
    return env


class TossApiTests(unittest.TestCase):
    def setUp(self):
        self._saved_env = {
            k: os.environ.get(k) for k in ("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET", "TOSS_BASE_URL")
        }
        for k in ("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET", "TOSS_BASE_URL"):
            os.environ.pop(k, None)
        toss_api.reset_cache()

    def tearDown(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        toss_api.reset_cache()

    # ------------------------------------------------------------ config
    def test_is_configured_requires_both_keys(self):
        self.assertFalse(toss_api.is_configured())
        os.environ["TOSS_CLIENT_ID"] = "id"
        self.assertFalse(toss_api.is_configured())
        os.environ["TOSS_CLIENT_SECRET"] = "secret"
        self.assertTrue(toss_api.is_configured())
        os.environ.pop("TOSS_CLIENT_ID")
        self.assertFalse(toss_api.is_configured())

    def test_base_url_env_override(self):
        self.assertEqual(toss_api.base_url(), "https://openapi.tossinvest.com")
        os.environ["TOSS_BASE_URL"] = "https://example.test/"
        self.assertEqual(toss_api.base_url(), "https://example.test")

    # ------------------------------------------------------------ token
    def test_token_form_urlencoded_and_cached(self):
        os.environ.update(token_env())
        resp = FakeResponse(200, {"access_token": "tok-1", "token_type": "Bearer", "expires_in": 86400})
        with mock.patch.object(toss_api.requests, "post", return_value=resp) as post:
            self.assertEqual(toss_api.get_access_token(), "tok-1")
            self.assertEqual(toss_api.get_access_token(), "tok-1")
            self.assertEqual(post.call_count, 1)
            args, kwargs = post.call_args
            self.assertTrue(args[0].endswith("/oauth2/token"), args[0])
            # form-urlencoded (data=), NOT json=
            self.assertNotIn("json", kwargs)
            self.assertEqual(kwargs["data"]["grant_type"], "client_credentials")
            self.assertEqual(kwargs["data"]["client_id"], "test-client-id")
            self.assertEqual(kwargs["data"]["client_secret"], "test-client-secret")
            self.assertIn("application/x-www-form-urlencoded", kwargs["headers"]["Content-Type"])

    def test_token_cache_refreshes_near_expiry(self):
        os.environ.update(token_env())
        responses = [
            FakeResponse(200, {"access_token": "tok-a", "expires_in": 86400}),
            FakeResponse(200, {"access_token": "tok-b", "expires_in": 86400}),
        ]
        with mock.patch.object(toss_api.requests, "post", side_effect=responses) as post:
            self.assertEqual(toss_api.get_access_token(), "tok-a")
            self.assertGreater(toss_api._token_expires_at, time.monotonic() + 80000)
            # 만료 60초 전 시점을 흉내
            toss_api._token_expires_at = time.monotonic() - 1
            self.assertEqual(toss_api.get_access_token(), "tok-b")
            self.assertEqual(post.call_count, 2)

    def test_token_cache_expiry_margin_for_short_ttl(self):
        os.environ.update(token_env())
        resp = FakeResponse(200, {"access_token": "tok-short", "expires_in": 50})
        with mock.patch.object(toss_api.requests, "post", return_value=resp):
            toss_api.get_access_token()
            # expires_in 50초 - 여유 60초 → 최소 30초 캐시 보장
            self.assertGreater(toss_api._token_expires_at, time.monotonic() + 25)

    def test_token_403_message_mentions_ip(self):
        os.environ.update(token_env())
        resp = FakeResponse(403, {"error": "forbidden"}, text="forbidden")
        with mock.patch.object(toss_api.requests, "post", return_value=resp):
            with self.assertRaises(toss_api.TossAPIError) as ctx:
                toss_api.get_access_token()
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("403", str(ctx.exception))
        self.assertIn("허용 IP", str(ctx.exception))
        self.assertIn("공인 IP", str(ctx.exception))

    # ------------------------------------------------------------ prices
    def _patched_token(self):
        return mock.patch.object(toss_api, "get_access_token", return_value="tok")

    def test_prices_parses_result_shape(self):
        os.environ.update(token_env())
        payload = {
            "result": [
                {
                    "symbol": "005930",
                    "timestamp": "2026-03-25T09:30:00.123+09:00",
                    "lastPrice": "72,000",
                    "currency": "KRW",
                },
                {"symbol": "000660", "timestamp": "2026-03-25T09:30:00+09:00", "lastPrice": 180000, "currency": "KRW"},
            ]
        }
        resp = FakeResponse(200, payload)
        with self._patched_token(), mock.patch.object(toss_api.requests, "get", return_value=resp) as get:
            quotes = toss_api.get_prices(["005930", "000660"])
            self.assertEqual(set(quotes.keys()), {"005930", "000660"})
            self.assertEqual(quotes["005930"]["price"], 72000.0)
            self.assertEqual(quotes["005930"]["currency"], "KRW")
            self.assertEqual(quotes["005930"]["timestamp"], "2026-03-25T09:30:00.123+09:00")
            self.assertEqual(quotes["000660"]["price"], 180000.0)
            args, kwargs = get.call_args
            self.assertTrue(args[0].endswith("/api/v1/prices"))
            self.assertEqual(kwargs["params"], {"symbols": "005930,000660"})
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer tok")
            self.assertNotIn("X-Tossinvest-Account", kwargs["headers"])

    def test_prices_parses_data_shape_and_bare_list(self):
        os.environ.update(token_env())
        with self._patched_token():
            with mock.patch.object(
                toss_api.requests,
                "get",
                return_value=FakeResponse(200, {"data": [{"code": "000660", "price": "12345"}]}),
            ):
                q = toss_api.get_prices(["000660"])
            self.assertEqual(q["000660"]["price"], 12345.0)
            self.assertIsNone(q["000660"]["timestamp"])

            with mock.patch.object(
                toss_api.requests,
                "get",
                return_value=FakeResponse(200, [{"symbol": "005930", "close": 70000}]),
            ):
                q2 = toss_api.get_prices(["005930"])
            self.assertEqual(q2["005930"]["price"], 70000.0)

    def test_prices_skips_invalid_items_and_dedupes(self):
        os.environ.update(token_env())
        payload = {"result": [{"symbol": "005930", "lastPrice": "0"}, {"symbol": "", "lastPrice": "1"}, "junk"]}
        with self._patched_token(), mock.patch.object(
            toss_api.requests, "get", return_value=FakeResponse(200, payload)
        ) as get:
            quotes = toss_api.get_prices(["005930", "005930", " "])
            self.assertEqual(quotes, {})
            self.assertEqual(get.call_args.kwargs["params"]["symbols"], "005930")

    def test_prices_empty_symbols_no_http(self):
        os.environ.update(token_env())
        with mock.patch.object(toss_api.requests, "get") as get:
            self.assertEqual(toss_api.get_prices([]), {})
            self.assertEqual(toss_api.get_prices(None), {})
            get.assert_not_called()

    def test_prices_batches_of_200(self):
        os.environ.update(token_env())
        symbols = ["%06d" % i for i in range(450)]
        resp = FakeResponse(200, {"result": []})
        with self._patched_token(), mock.patch.object(
            toss_api.time, "sleep"
        ) as sleep, mock.patch.object(toss_api.requests, "get", return_value=resp) as get:
            toss_api.get_prices(symbols)
            self.assertEqual(get.call_count, 3)
            sizes = [len(c.kwargs["params"]["symbols"].split(",")) for c in get.call_args_list]
            self.assertEqual(sizes, [200, 200, 50])
            self.assertEqual(sleep.call_count, 2)  # 배치 사이 초당 한도 간격

    def test_prices_403_message_mentions_allowed_ip(self):
        os.environ.update(token_env())
        resp = FakeResponse(403, {"message": "ip not allowed"}, text="ip not allowed")
        with self._patched_token(), mock.patch.object(toss_api.requests, "get", return_value=resp) as get:
            with self.assertRaises(toss_api.TossAPIError) as ctx:
                toss_api.get_prices(["005930"])
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("허용 IP", str(ctx.exception))
        self.assertIn("/api/ip", str(ctx.exception))
        self.assertEqual(get.call_count, 1)

    def test_prices_429_message(self):
        os.environ.update(token_env())
        resp = FakeResponse(429, {"message": "too many requests"}, text="too many")
        with self._patched_token(), mock.patch.object(toss_api.requests, "get", return_value=resp):
            with self.assertRaises(toss_api.TossAPIError) as ctx:
                toss_api.get_prices(["005930"])
        self.assertEqual(ctx.exception.status, 429)
        self.assertIn("호출 한도", str(ctx.exception))

    def test_prices_401_refreshes_token_once_and_retries(self):
        os.environ.update(token_env())
        token_responses = [
            FakeResponse(200, {"access_token": "old-token", "expires_in": 86400}),
            FakeResponse(200, {"access_token": "new-token", "expires_in": 86400}),
        ]
        price_responses = [
            FakeResponse(401, {"message": "expired"}, text="expired"),
            FakeResponse(200, {"result": [{"symbol": "005930", "lastPrice": "71000"}]}),
        ]
        with mock.patch.object(toss_api.requests, "post", side_effect=token_responses) as post, \
                mock.patch.object(toss_api.requests, "get", side_effect=price_responses) as get:
            quotes = toss_api.get_prices(["005930"])
        self.assertEqual(post.call_count, 2)  # 최초 발급 + 401 후 강제 재발급
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[1].kwargs["headers"]["Authorization"], "Bearer new-token")
        self.assertEqual(quotes["005930"]["price"], 71000.0)

    def test_prices_401_twice_raises(self):
        os.environ.update(token_env())
        token_resp = FakeResponse(200, {"access_token": "tok", "expires_in": 86400})
        price_resp = FakeResponse(401, {"message": "unauthorized"}, text="unauthorized")
        with mock.patch.object(toss_api.requests, "post", return_value=token_resp), \
                mock.patch.object(toss_api.requests, "get", return_value=price_resp):
            with self.assertRaises(toss_api.TossAPIError) as ctx:
                toss_api.get_prices(["005930"])
        self.assertEqual(ctx.exception.status, 401)
        self.assertIn("인증", str(ctx.exception))

    def test_outbound_ip_helper(self):
        with mock.patch.object(toss_api.requests, "get", return_value=FakeResponse(200, text="203.0.113.7\n")):
            self.assertEqual(toss_api.get_outbound_ip(), "203.0.113.7")
        with mock.patch.object(toss_api.requests, "get", side_effect=Exception("offline")):
            self.assertIsNone(toss_api.get_outbound_ip())


def make_bars(code, base=10000.0, n=70, last_date="2026-12-29", step=100.0):
    end = datetime.date.fromisoformat(last_date)
    bars = []
    for i in range(n):
        d = end - datetime.timedelta(days=(n - 1 - i))
        close = base + i * step
        bars.append(
            {
                "date": d.isoformat(),
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "volume": 100000 + i,
            }
        )
    return bars


class BackendAppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="toss-backend-test-")
        self._old_db = backend.DB_PATH
        backend.DB_PATH = os.path.join(self.tmp, "stock_tracker.db")
        self._saved_env = {
            k: os.environ.get(k) for k in ("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET", "TOSS_BASE_URL")
        }
        for k in ("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET", "TOSS_BASE_URL"):
            os.environ.pop(k, None)
        toss_api.reset_cache()
        backend.app.config["TESTING"] = True
        self.client = backend.app.test_client()
        self._seed_db()

    def tearDown(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        toss_api.reset_cache()
        backend.DB_PATH = self._old_db
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed_db(self):
        conn = backend.get_db()
        backend.init_db(conn)
        items = []
        for code, name in (("005930", "삼성전자"), ("000660", "SK하이닉스")):
            bars = make_bars(code)
            backend.save_bars(conn, code, bars)
            snap = backend.snapshot(bars)
            backend.save_snapshot(conn, code, name, snap)
            items.append(
                {
                    "code": code,
                    "name": name,
                    "market": "KOSPI",
                    "market_cap": 5000,
                    "trading_value": 100.0,
                    "close": bars[-1]["close"],
                    "source": "스캔",
                }
            )
        backend.save_watchlist(conn, items)
        backend.meta_set(conn, "seeded", "1")
        backend.meta_set(conn, "deposit", 300000)
        conn.commit()
        conn.close()

    def _stock(self, payload, code):
        for s in payload["stocks"]:
            if s["code"] == code:
                return s
        raise AssertionError("stock %s not found" % code)

    # ------------------------------------------------------------ health / load
    def test_health_without_toss(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        j = r.get_json()
        self.assertTrue(j["ok"])
        self.assertFalse(j["toss_configured"])
        self.assertEqual(j["quote_source"], "naver")
        self.assertIsNone(j["toss_error"])
        self.assertEqual(r.headers["Access-Control-Allow-Origin"], "*")

    def test_health_with_toss_configured(self):
        os.environ.update(token_env())
        j = self.client.get("/api/health").get_json()
        self.assertTrue(j["toss_configured"])
        self.assertEqual(j["quote_source"], "toss")

    def test_load_without_toss(self):
        j = self.client.get("/api/load").get_json()
        self.assertEqual(j["quote_source"], "naver")
        self.assertFalse(j["toss_configured"])
        stock = self._stock(j, "005930")
        self.assertEqual(stock["close"], 16900.0)  # 네이버 일봉 마지막 종가
        self.assertEqual(stock["date"], "2026-12-29")
        self.assertEqual(stock["quote_source"], "naver")

    # ------------------------------------------------------------ refresh: no toss
    def test_refresh_without_toss_uses_naver(self):
        with mock.patch.object(backend, "scan_candidates", return_value=[]), \
                mock.patch.object(backend, "fetch_many", return_value={}), \
                mock.patch.object(toss_api, "get_prices") as get_prices:
            j = self.client.post("/api/refresh-quotes", json={}).get_json()
        get_prices.assert_not_called()
        self.assertEqual(j["quote_source"], "naver")
        self.assertFalse(j["toss_configured"])
        self.assertEqual(j["refresh"]["quote_source"], "naver")
        self.assertFalse(j["refresh"]["toss_configured"])
        self.assertEqual(j["refresh"]["toss_updated"], 0)
        self.assertIsNone(j["refresh"]["toss_error"])

    # ------------------------------------------------------------ refresh: toss ok
    def test_refresh_with_toss_overlays_price_and_persists(self):
        os.environ.update(token_env())
        quotes = {
            "005930": {
                "symbol": "005930",
                "price": 17500.0,
                "currency": "KRW",
                "timestamp": "2026-12-30T09:30:00.123+09:00",
            },
            "000660": {
                "symbol": "000660",
                "price": 17600.0,
                "currency": "KRW",
                "timestamp": "2026-12-30T09:30:00.123+09:00",
            },
        }
        with mock.patch.object(backend, "scan_candidates", return_value=[]), \
                mock.patch.object(backend, "fetch_many", return_value={}), \
                mock.patch.object(toss_api, "get_prices", return_value=quotes) as get_prices:
            j = self.client.post("/api/refresh-quotes", json={}).get_json()

        codes_arg = get_prices.call_args.args[0]
        self.assertEqual(codes_arg, ["005930", "000660"])
        self.assertEqual(j["quote_source"], "toss")
        self.assertTrue(j["toss_configured"])
        self.assertIsNone(j["toss_error"])
        self.assertEqual(j["refresh"]["quote_source"], "toss")
        self.assertEqual(j["refresh"]["toss_updated"], 2)

        s = self._stock(j, "005930")
        # close·change_pct·date 만 토스 값으로 덮어쓴다 (전일 종가=네이버 최신 종가 16900)
        self.assertEqual(s["close"], 17500.0)
        self.assertEqual(s["date"], "2026-12-30")
        self.assertEqual(s["change_pct"], round((17500.0 - 16900.0) / 16900.0 * 100, 2))
        # 지표는 네이버 일봉 계산값 유지
        naver_load = self.client.get("/api/load").get_json()
        self.assertEqual(naver_load["quote_source"], "toss")
        self.assertEqual(self._stock(naver_load, "005930")["ma20"], s["ma20"])
        self.assertEqual(self._stock(naver_load, "005930")["rsi"], s["rsi"])
        self.assertEqual(self._stock(naver_load, "005930")["close"], 17500.0)  # 저장된 토스 시세가 load에도 반영

        health = self.client.get("/api/health").get_json()
        self.assertEqual(health["quote_source"], "toss")
        self.assertTrue(health["toss_configured"])

    def test_refresh_with_scan_ok_and_toss(self):
        os.environ.update(token_env())
        candidates = [
            {
                "code": "005930",
                "name": "삼성전자",
                "market": "KOSPI",
                "market_cap": 5000,
                "trading_value": 100.0,
                "close": 16900.0,
                "source": "스캔",
            }
        ]
        quotes = {
            "005930": {
                "symbol": "005930",
                "price": 17100.0,
                "currency": "KRW",
                "timestamp": "2026-12-30T10:00:00+09:00",
            }
        }
        bars = {"005930": make_bars("005930")}
        with mock.patch.object(backend, "scan_candidates", return_value=candidates), \
                mock.patch.object(backend, "fetch_many", return_value=bars), \
                mock.patch.object(toss_api, "get_prices", return_value=quotes):
            j = self.client.post("/api/refresh-quotes", json={}).get_json()
        self.assertTrue(j["refresh"]["scan_ok"])
        self.assertEqual(j["quote_source"], "toss")
        self.assertEqual(j["refresh"]["quote_source"], "toss")
        self.assertEqual(self._stock(j, "005930")["close"], 17100.0)

    def test_overlay_same_date_uses_prev_close(self):
        os.environ.update(token_env())
        quotes = {
            "005930": {
                "symbol": "005930",
                "price": 17000.0,
                "currency": "KRW",
                "timestamp": "2026-12-29T15:30:00+09:00",  # 네이버 마지막 일봉과 같은 날짜
            }
        }
        with mock.patch.object(backend, "scan_candidates", return_value=[]), \
                mock.patch.object(backend, "fetch_many", return_value={}), \
                mock.patch.object(toss_api, "get_prices", return_value=quotes):
            j = self.client.post("/api/refresh-quotes", json={}).get_json()
        s = self._stock(j, "005930")
        self.assertEqual(s["date"], "2026-12-29")
        # 같은 날짜 → 전일 종가는 네이버 prev_close(16800)
        self.assertEqual(s["change_pct"], round((17000.0 - 16800.0) / 16800.0 * 100, 2))

    # ------------------------------------------------------------ refresh: toss fails → fallback
    def test_refresh_toss_403_falls_back_to_naver_with_message(self):
        os.environ.update(token_env())
        err = toss_api.TossAPIError(
            "토스증권 API 접근이 거부되었습니다(403). 토스증권 PC WTS > Open API 설정에서 이 서버의 고정 공인 IP 를 허용 IP 로 등록했는지 확인해 주세요.",
            status=403,
        )
        with mock.patch.object(backend, "scan_candidates", return_value=[]), \
                mock.patch.object(backend, "fetch_many", return_value={}), \
                mock.patch.object(toss_api, "get_prices", side_effect=err):
            j = self.client.post("/api/refresh-quotes", json={}).get_json()
        self.assertEqual(j["quote_source"], "naver")
        self.assertTrue(j["toss_configured"])
        self.assertIn("허용 IP", j["toss_error"])
        self.assertEqual(j["refresh"]["quote_source"], "naver")
        self.assertIn("허용 IP", j["refresh"]["toss_error"])
        self.assertEqual(j["refresh"]["toss_updated"], 0)
        s = self._stock(j, "005930")
        self.assertEqual(s["close"], 16900.0)  # 네이버 값 유지
        self.assertEqual(s["date"], "2026-12-29")
        # 이후 load / health 도 폴백 상태를 그대로 보여 준다
        j2 = self.client.get("/api/load").get_json()
        self.assertEqual(j2["quote_source"], "naver")
        self.assertIn("허용 IP", j2["toss_error"])
        h = self.client.get("/api/health").get_json()
        self.assertEqual(h["quote_source"], "naver")
        self.assertTrue(h["toss_configured"])
        self.assertIn("허용 IP", h["toss_error"])

    def test_refresh_toss_empty_response_falls_back(self):
        os.environ.update(token_env())
        with mock.patch.object(backend, "scan_candidates", return_value=[]), \
                mock.patch.object(backend, "fetch_many", return_value={}), \
                mock.patch.object(toss_api, "get_prices", return_value={}):
            j = self.client.post("/api/refresh-quotes", json={}).get_json()
        self.assertEqual(j["quote_source"], "naver")
        self.assertIn("찾지 못했", j["toss_error"])

    def test_refresh_toss_partial_keeps_toss_with_note(self):
        os.environ.update(token_env())
        quotes = {
            "005930": {
                "symbol": "005930",
                "price": 17100.0,
                "currency": "KRW",
                "timestamp": "2026-12-30T10:00:00+09:00",
            }
        }
        with mock.patch.object(backend, "scan_candidates", return_value=[]), \
                mock.patch.object(backend, "fetch_many", return_value={}), \
                mock.patch.object(toss_api, "get_prices", return_value=quotes):
            j = self.client.post("/api/refresh-quotes", json={}).get_json()
        self.assertEqual(j["quote_source"], "toss")
        self.assertEqual(j["refresh"]["toss_updated"], 1)
        self.assertIn("000660", j["toss_error"])
        # 시세가 없는 종목은 네이버 값 유지
        self.assertEqual(self._stock(j, "000660")["close"], 16900.0)
        self.assertEqual(self._stock(j, "000660")["quote_source"], "naver")
        self.assertEqual(self._stock(j, "005930")["close"], 17100.0)

    # ------------------------------------------------------------ 기존 APK 호환
    def test_existing_endpoints_compatible(self):
        # 예수금 수정
        r = self.client.post("/api/settings", json={"deposit": 500000})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), {"ok": True, "deposit": 500000})
        self.assertEqual(self.client.post("/api/settings", json={"deposit": -1}).status_code, 400)

        # 가상매매 추가
        r = self.client.post(
            "/api/paper-trade",
            json={"code": "005930", "signal": "T3_신고가", "entry_price": 16000, "memo": "테스트"},
        )
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["ok"])
        tid = body["trade"]["id"]
        self.assertEqual(body["trade"]["name"], "삼성전자")

        # 상태 수정(익절)
        r = self.client.post("/api/paper-trade", json={"id": tid, "status": "익절", "memo": "익절 메모"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["trade"]["status"], "익절")

        # 없는 코드는 400
        r = self.client.post("/api/paper-trade", json={"code": "999999", "entry_price": 1000})
        self.assertEqual(r.status_code, 400)

        # 삭제
        r = self.client.delete("/api/paper-trade/%d" % tid)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), {"ok": True, "deleted": tid})

        # OPTIONS CORS preflight
        r = self.client.options("/api/load")
        self.assertEqual(r.headers["Access-Control-Allow-Origin"], "*")
        self.assertIn("POST", r.headers["Access-Control-Allow-Methods"])
        self.assertIn("DELETE", r.headers["Access-Control-Allow-Methods"])

    def test_api_ip_endpoint(self):
        with mock.patch.object(toss_api, "get_outbound_ip", return_value="203.0.113.7"):
            j = self.client.get("/api/ip").get_json()
        self.assertTrue(j["ok"])
        self.assertEqual(j["ip"], "203.0.113.7")
        with mock.patch.object(toss_api, "get_outbound_ip", return_value=None):
            r = self.client.get("/api/ip")
        self.assertEqual(r.status_code, 502)
        self.assertFalse(r.get_json()["ok"])

    def test_no_secrets_in_example_env(self):
        path = os.path.join(BACKEND, ".env.example")
        self.assertTrue(os.path.exists(path))
        with open(path, encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
        values = {ln.split("=", 1)[0]: ln.split("=", 1)[1] for ln in lines}
        self.assertEqual(values.get("TOSS_CLIENT_ID"), "")
        self.assertEqual(values.get("TOSS_CLIENT_SECRET"), "")
        self.assertEqual(values.get("PORT"), "5000")


if __name__ == "__main__":
    unittest.main(verbosity=2)
