#!/usr/bin/env python3
"""QuickJS smoke test for app/src/main/assets/local-api.js (no Android needed).

Run: python3 tests/test_local_api.py
Requires: pip install quickjs
"""
import json
import os
import sys

import quickjs

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(ROOT, "app", "src", "main", "assets")
SEED = open(os.path.join(ASSETS, "seed.json"), encoding="utf-8").read()
LOCAL_API = open(os.path.join(ASSETS, "local-api.js"), encoding="utf-8").read()


def make_ctx(saved_ls=None):
    ctx = quickjs.Context()
    ctx.eval(
        """
        var __ls = %s;
        var __calls = [];
        var __localStorage = {
          getItem: function(k){ return Object.prototype.hasOwnProperty.call(__ls, k) ? __ls[k] : null; },
          setItem: function(k, v){ __ls[k] = String(v); },
          removeItem: function(k){ delete __ls[k]; }
        };
        var localStorage = __localStorage;
        var window = { location: { search: "" }, localStorage: __localStorage };
        """
        % (json.dumps(saved_ls or {}))
    )
    ctx.eval("var __SEED_TEXT = " + json.dumps(SEED) + ";")
    ctx.eval(
        """
        window.fetch = function(url, init) {
          __calls.push(String(url));
          if (url === 'seed.json') {
            return Promise.resolve({
              ok: true, status: 200,
              json: function(){ return Promise.resolve(JSON.parse(__SEED_TEXT)); },
              text: function(){ return Promise.resolve(__SEED_TEXT); }
            });
          }
          var body = '{"ok":true,"from":"mock-backend","url":"' + String(url) + '"}';
          return Promise.resolve({
            ok: true, status: 200,
            json: function(){ return Promise.resolve(JSON.parse(body)); },
            text: function(){ return Promise.resolve(body); }
          });
        };
        """
    )
    ctx.eval(LOCAL_API)
    return ctx


def run(ctx, expr):
    ctx.eval("var __done = null; var __err = null;")
    ctx.eval(
        "Promise.resolve().then(function(){ return (%s); })"
        ".then(function(r){ return r.json(); })"
        ".then(function(j){ __done = j; }, function(e){ __err = String(e && e.message || e); });"
        % expr
    )
    for _ in range(10000):
        if ctx.eval("__done !== null || __err !== null"):
            break
        ctx.execute_pending_job()
    out = json.loads(ctx.eval("JSON.stringify({done: __done, err: __err})"))
    if out["err"] is not None:
        raise AssertionError("JS error: " + out["err"])
    return out["done"]


def run_raw(ctx, expr):
    """Run an expression returning a promise; return its raw (already-json'ed) value."""
    ctx.eval("var __done = null; var __err = null;")
    ctx.eval(
        "Promise.resolve().then(function(){ return (%s); })"
        ".then(function(r){ return r.text(); })"
        ".then(function(t){ __done = JSON.parse(t); }, function(e){ __err = String(e && e.message || e); });"
        % expr
    )
    for _ in range(10000):
        if ctx.eval("__done !== null || __err !== null"):
            break
        ctx.execute_pending_job()
    out = json.loads(ctx.eval("JSON.stringify({done: __done, err: __err})"))
    return out


def approx(a, b, eps=1e-6):
    return abs(float(a) - float(b)) <= eps


def same(a, b, eps=1e-9):
    """Recursive equality where numbers are compared with a tolerance."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return approx(a, b, eps)
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a.keys()) == set(b.keys()) and all(same(a[k], b[k], eps) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y, eps) for x, y in zip(a, b))
    return a == b


def main():
    seed = json.loads(SEED)
    ctx = make_ctx()

    # 1) first load == bundled seed snapshot
    p = run(ctx, 'window.fetch("api/load")')
    assert p["deposit"] == seed["deposit"], p["deposit"]
    assert same(p["stats"], seed["stats"]), (p["stats"], seed["stats"])
    assert approx(p["account"]["cost"], seed["account"]["cost"])
    assert approx(p["account"]["value"], seed["account"]["value"])
    assert approx(p["account"]["pnl"], seed["account"]["pnl"])
    assert approx(p["account"]["cash_left"], seed["account"]["cash_left"])
    assert p["account"]["ongoing_count"] == seed["account"]["ongoing_count"]
    assert p["cash_steps"] == seed["cash_steps"], (p["cash_steps"], seed["cash_steps"])
    assert same(p["types"], seed["types"]), (p["types"], seed["types"])
    assert len(p["trades"]) == len(seed["trades"]) == 21
    assert p["best"]["id"] == seed["best"]["id"] and p["worst"]["id"] == seed["worst"]["id"]
    assert p["data_date"] == seed["data_date"]
    print("1) api/load matches seed snapshot: OK")

    # 2) deposit edit (예수금 수정) persists and recalculates
    r = run(ctx, 'window.fetch("api/settings", {method:"POST", body: JSON.stringify({deposit: 500000})})')
    assert r == {"ok": True, "deposit": 500000}, r
    p2 = run(ctx, 'window.fetch("api/load")')
    assert p2["deposit"] == 500000
    assert approx(p2["account"]["cash_left"], 500000 - seed["account"]["cost"])
    dep_step = [s for s in p2["cash_steps"] if s["is_deposit"]]
    assert len(dep_step) == 1 and dep_step[0]["cash"] == 500000, p2["cash_steps"]
    assert run(ctx, 'window.fetch("api/settings", {method:"POST", body: JSON.stringify({deposit: -1})})')["ok"] is False
    print("2) api/settings deposit edit + cash_steps: OK")

    # 3) update trade (close as 익절)
    close73 = next(s["close"] for s in seed["stocks"] if s["code"] == "054920")
    upd = run(ctx, 'window.fetch("api/paper-trade", {method:"POST", body: JSON.stringify({id:73, status:"익절", memo:"테스트 메모"})})')
    assert upd["ok"] is True and upd["trade"]["status"] == "익절" and upd["trade"]["memo"] == "테스트 메모"
    assert approx(upd["trade"]["exit_price"], close73), upd["trade"]
    p3 = run(ctx, 'window.fetch("api/load")')
    assert p3["stats"]["won"] == seed["stats"]["won"] + 1
    assert p3["stats"]["ongoing"] == seed["stats"]["ongoing"] - 1
    print("3) api/paper-trade update (status/memo/exit_price): OK")

    # 4) add trade
    add = run(
        ctx,
        'window.fetch("api/paper-trade", {method:"POST", body: JSON.stringify({code:"263860", signal:"T3_신고가", entry_price:88000, entry_date:"2026-12-30", memo:"추가 테스트"})})',
    )
    assert add["ok"] is True, add
    assert add["trade"]["id"] == 74 and add["trade"]["qty"] == 5 and add["trade"]["name"] == "지니언스", add["trade"]
    p4 = run(ctx, 'window.fetch("api/load")')
    assert p4["stats"]["total"] == 22 and p4["stats"]["ongoing"] == seed["stats"]["ongoing"]
    # first row should be the new trade (same date, higher id)
    assert p4["trades"][0]["id"] == 74, p4["trades"][0]
    bad = run(ctx, 'window.fetch("api/paper-trade", {method:"POST", body: JSON.stringify({code:"000000", entry_price:1000})})')
    assert bad["ok"] is False, bad
    print("4) api/paper-trade add + validation: OK")

    # 5) delete trade
    d = run(ctx, 'window.fetch("api/paper-trade/74", {method:"DELETE"})')
    assert d == {"ok": True, "deleted": 74}, d
    d2 = run(ctx, 'window.fetch("api/paper-trade/74", {method:"DELETE"})')
    assert d2["ok"] is False, d2
    p5 = run(ctx, 'window.fetch("api/load")')
    assert p5["stats"]["total"] == 21
    print("5) api/paper-trade DELETE: OK")

    # 6) refresh-quotes in offline mode → clear Korean notice, state unchanged
    rf = run(ctx, 'window.fetch("api/refresh-quotes", {method:"POST", body: "{}"})')
    assert rf["ok"] is False and "오프라인" in rf["error"], rf
    print("6) api/refresh-quotes offline notice: OK")

    # 7) persistence across app restarts (localStorage round trip)
    lst = json.loads(ctx.eval("JSON.stringify(__ls)"))
    assert "stw-local-state-v1" in lst
    ctx2 = make_ctx(lst)
    p6 = run(ctx2, 'window.fetch("api/load")')
    assert p6["deposit"] == 500000 and p6["stats"]["total"] == 21 and p6["stats"]["won"] == seed["stats"]["won"] + 1
    print("7) localStorage persistence across restart: OK")

    # 8) backend URL proxy mode
    ctx2.eval('window.StockLocalConfig.setBackend("https://srv.example.com/")')
    assert ctx2.eval("window.StockLocalConfig.getBackend()") == "https://srv.example.com"
    proxied = run(ctx2, 'window.fetch("api/load")')
    assert proxied.get("from") == "mock-backend" and proxied.get("url") == "https://srv.example.com/api/load", proxied
    ctx2.eval('window.StockLocalConfig.setBackend("")')
    assert ctx2.eval("window.StockLocalConfig.isLocalMode()") is True
    print("8) backend URL proxy mode: OK")

    # 9) backup / restore (getState · inspectState · importState) + explicit exit_price
    ctx3 = make_ctx()
    run(ctx3, 'window.fetch("api/load")')
    st0 = json.loads(ctx3.eval("JSON.stringify(window.StockLocalConfig.getState())"))
    assert st0 is not None and isinstance(st0["trades"], list) and len(st0["trades"]) == 21, st0
    assert approx(st0["deposit"], 300000)
    backup = {
        "app": "stock-signal-tracker",
        "version": 1,
        "state": {
            "deposit": 250000,
            "trades": [
                {"id": 1, "code": "263860", "name": "지니언스", "signal": "T3_신고가", "entry_price": 90000,
                 "entry_date": "2026-12-30", "qty": 2, "status": "진행중", "memo": "복원 테스트",
                 "exit_price": None, "current_price": None, "t1_return": None, "peak_return": None, "trough_return": None}
            ],
        },
    }
    inspect = json.loads(ctx3.eval("(function(){var s=window.StockLocalConfig.inspectState(%s);return JSON.stringify(s);})()" % json.dumps(backup)))
    assert inspect is not None and inspect["deposit"] == 250000 and len(inspect["trades"]) == 1, inspect
    assert ctx3.eval("window.StockLocalConfig.inspectState({deposit: 1, trades: 'nope'}) === null") is True
    assert ctx3.eval("window.StockLocalConfig.inspectState({deposit: -5, trades: []}) === null") is True
    assert ctx3.eval("window.StockLocalConfig.importState(%s)" % json.dumps({"deposit": 1})) is False
    assert ctx3.eval("window.StockLocalConfig.importState(%s)" % json.dumps(backup)) is True
    p7 = run(ctx3, 'window.fetch("api/load")')
    assert p7["deposit"] == 250000 and p7["stats"]["total"] == 1 and p7["stats"]["ongoing"] == 1, p7["stats"]
    t1 = p7["trades"][0]
    assert t1["memo"] == "복원 테스트" and approx(t1["current_price"], next(s["close"] for s in seed["stocks"] if s["code"] == "263860"))
    # quick close passes current_price as exit_price
    qc = run(ctx3, 'window.fetch("api/paper-trade", {method:"POST", body: JSON.stringify({id:1, status:"손절", exit_price: 95000})})')
    assert qc["ok"] is True and qc["trade"]["status"] == "손절" and approx(qc["trade"]["exit_price"], 95000), qc
    assert approx(qc["trade"]["result_return"], (95000 - 90000) / 90000 * 100)
    # restored state persisted in localStorage
    lst3 = json.loads(ctx3.eval("JSON.stringify(__ls)"))
    assert "stw-local-state-v1" in lst3 and "복원 테스트" in lst3["stw-local-state-v1"]
    print("9) backup/restore state + quick-close exit_price: OK")

    print("ALL TESTS PASSED")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        print("FAILED:", e)
        sys.exit(1)
