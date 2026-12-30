/*
 * 주식 신호 트래커 — 오프라인 로컬 API (Android APK 내장용)
 *
 * index.html 은 기존 Flask 백엔드와 같은 경로(api/load, api/settings, api/paper-trade,
 * api/refresh-quotes)로 요청합니다. 이 스크립트는 그 상대경로 fetch 요청을 가로채서
 *
 *   1) "백엔드 서버 URL"이 설정되어 있으면 → 그 서버로 그대로 전달(CORS 필요)
 *   2) 설정이 없으면 → 기기 localStorage 에 저장된 데이터로 응답 (오프라인 모드)
 *      - 최초 실행 시 내장 seed.json (스냅샷)으로 자동 채움
 *      - 예수금 수정, 매매 기록 추가/수정/삭제가 모두 기기에 저장됨
 *
 * HTML 쪽에서는 <script src="local-api.js"></script> 한 줄만 앞에 추가하면 됩니다.
 */
(function () {
  "use strict";

  var STATE_KEY = "stw-local-state-v1";
  var BACKEND_KEY = "stw-backend-url";
  var SEED_URL = "seed.json";

  var SIGNAL_TYPES = ["T1_반등", "T2_트렌드", "T3_신고가"];
  var LEGACY_SIGNALS = { "T3_돌파": "T3_신고가" };
  var STATUSES = ["진행중", "익절", "손절", "보류"];
  var CASH_TIERS = [50000, 100000, 150000, 200000, 300000, 500000];

  var realFetch = window.fetch ? window.fetch.bind(window) : null;

  var seedPayload = null;   // 내장 스냅샷 (종목 시세·스캔 정보 템플릿)
  var state = null;         // { version, seedStamp, deposit, trades: [...] }
  var readyPromise = null;
  var memoryState = null;   // localStorage 를 못 쓸 때를 위한 메모리 백업

  // ------------------------------------------------------------ storage
  function readLS(k) {
    try { return window.localStorage.getItem(k); } catch (e) { return null; }
  }
  function writeLS(k, v) {
    try { window.localStorage.setItem(k, v); } catch (e) { /* 저장 공간을 못 쓰는 경우 메모리 유지 */ }
  }
  function clone(o) { return JSON.parse(JSON.stringify(o)); }

  function getBackend() {
    var v = readLS(BACKEND_KEY) || "";
    try {
      var m = /[?&]backend=([^&#]+)/.exec(window.location.search || "");
      if (m) v = decodeURIComponent(m[1].replace(/\+/g, " "));
    } catch (e) {}
    v = String(v || "").trim();
    return v ? v.replace(/\/+$/, "") + "/" : "";
  }
  function setBackend(url) {
    var v = String(url || "").trim();
    if (v) writeLS(BACKEND_KEY, v);
    else { try { window.localStorage.removeItem(BACKEND_KEY); } catch (e) {} }
  }

  // ------------------------------------------------------------ helpers
  function normalizeSignal(sig) {
    return Object.prototype.hasOwnProperty.call(LEGACY_SIGNALS, sig) ? LEGACY_SIGNALS[sig] : sig;
  }
  function mean(values) {
    var vals = values.filter(function (v) { return v !== null && v !== undefined && !isNaN(v); });
    if (!vals.length) return null;
    var sum = 0;
    for (var i = 0; i < vals.length; i++) sum += vals[i];
    return sum / vals.length;
  }
  function todayKst() {
    return new Date(Date.now() + 9 * 3600 * 1000).toISOString().slice(0, 10);
  }

  function toStoredTrade(t) {
    return {
      id: t.id,
      code: t.code,
      name: t.name,
      signal: t.signal_raw != null ? t.signal_raw : t.signal,
      entry_price: t.entry_price,
      entry_date: t.entry_date,
      qty: t.qty,
      status: t.status || "진행중",
      memo: t.memo || "",
      exit_price: t.exit_price != null ? t.exit_price : null,
      current_price: t.current_price != null ? t.current_price : null,
      t1_return: t.t1_return != null ? t.t1_return : null,
      peak_return: t.peak_return != null ? t.peak_return : null,
      trough_return: t.trough_return != null ? t.trough_return : null
    };
  }

  function seedStateFromPayload(p) {
    return {
      version: 1,
      seedStamp: p.data_date || null,
      deposit: Number(p.deposit) || 0,
      trades: (p.trades || []).map(toStoredTrade)
    };
  }

  function saveStateTo(s) {
    memoryState = s;
    writeLS(STATE_KEY, JSON.stringify(s));
  }
  function saveState() { saveStateTo(state); }

  function loadState() {
    var raw = readLS(STATE_KEY);
    if (raw) {
      try {
        var s = JSON.parse(raw);
        if (s && typeof s === "object" && Array.isArray(s.trades)) {
          s.deposit = Number(s.deposit) || 0;
          s.seedStamp = seedPayload.data_date || s.seedStamp || null;
          memoryState = s;
          return s;
        }
      } catch (e) { /* 손상된 저장값은 내장 스냅샷으로 새로 시작 */ }
    }
    if (memoryState) return memoryState;
    var fresh = seedStateFromPayload(seedPayload);
    saveStateTo(fresh);
    return fresh;
  }

  function ensureReady() {
    if (readyPromise) return readyPromise;
    readyPromise = realFetch(SEED_URL, { cache: "no-store" })
      .then(function (r) {
        if (!r.ok) throw new Error("seed.json HTTP " + r.status);
        return r.json();
      })
      .then(function (p) {
        seedPayload = p;
        state = loadState();
      })
      .catch(function (e) {
        readyPromise = null;
        throw new Error("내장 데이터(seed.json)를 읽지 못했습니다: " + (e && e.message ? e.message : e));
      });
    return readyPromise;
  }

  function stockMap() {
    var map = {};
    (seedPayload.stocks || []).forEach(function (s) { map[s.code] = s; });
    return map;
  }

  // ------------------------------------------------------- calculation
  // app.py 의 trade_metrics / build_payload 를 오프라인 스냅샷 기준으로 단순화한 계산
  function buildTrade(t, stocks) {
    var entry = Number(t.entry_price);
    var qty = Number(t.qty) || 0;
    var stock = stocks[t.code];
    var current = (stock && stock.close != null) ? stock.close
      : (t.current_price != null ? t.current_price : null);
    var currentReturn = (entry && current != null) ? (current - entry) / entry * 100 : null;
    var status = t.status || "진행중";
    var exitPrice = t.exit_price != null ? t.exit_price : null;
    var resultReturn = currentReturn;
    if ((status === "익절" || status === "손절") && exitPrice) {
      resultReturn = entry ? (exitPrice - entry) / entry * 100 : null;
    }
    var cost = (entry || 0) * qty;
    var pnl = (cost && resultReturn != null) ? cost * resultReturn / 100 : 0.0;
    return {
      id: t.id,
      code: t.code,
      name: t.name,
      signal: normalizeSignal(t.signal),
      signal_raw: t.signal,
      entry_price: entry,
      entry_date: t.entry_date,
      qty: qty,
      status: status,
      memo: t.memo || "",
      exit_price: exitPrice,
      current_price: current,
      current_return: currentReturn,
      t1_return: t.t1_return != null ? t.t1_return : null,
      peak_return: t.peak_return != null ? t.peak_return : null,
      trough_return: t.trough_return != null ? t.trough_return : null,
      result_return: resultReturn,
      cost: cost,
      pnl: pnl
    };
  }

  function typeStats(trades, sig) {
    var rows = trades.filter(function (t) { return t.signal === sig; });
    var won = rows.filter(function (t) { return t.status === "익절"; });
    var lost = rows.filter(function (t) { return t.status === "손절"; });
    var decided = won.length + lost.length;
    var rets = rows.filter(function (t) { return t.result_return != null; })
      .map(function (t) { return t.result_return; });
    var t1s = rows.filter(function (t) { return t.t1_return != null; })
      .map(function (t) { return t.t1_return; });
    return {
      signal: sig,
      n: rows.length,
      ongoing: rows.filter(function (t) { return t.status === "진행중"; }).length,
      hold: rows.filter(function (t) { return t.status === "보류"; }).length,
      won: won.length,
      lost: lost.length,
      decided: decided,
      win_rate: decided ? won.length / decided * 100 : null,
      avg_return: mean(rets),
      avg_t1_return: mean(t1s),
      best_return: rets.length ? Math.max.apply(null, rets) : null,
      worst_return: rets.length ? Math.min.apply(null, rets) : null
    };
  }

  function tradeBrief(t) {
    if (!t) return null;
    return {
      id: t.id, code: t.code, name: t.name, signal: t.signal,
      entry_date: t.entry_date, entry_price: t.entry_price,
      current_price: t.current_price, result_return: t.result_return,
      t1_return: t.t1_return, peak_return: t.peak_return,
      status: t.status, qty: t.qty
    };
  }

  function buildCashSteps(stocks, deposit) {
    var priced = stocks.filter(function (s) { return s.close; })
      .map(function (s) { return [Number(s.close), String(s.code || ""), String(s.name || "")]; })
      .sort(function (a, b) {
        if (a[0] !== b[0]) return a[0] - b[0];
        return a[1] < b[1] ? -1 : (a[1] > b[1] ? 1 : 0);
      });
    var tierSet = {};
    CASH_TIERS.forEach(function (c) { tierSet[c] = true; });
    if (deposit) tierSet[Math.trunc(deposit)] = true;
    var tiers = Object.keys(tierSet).map(Number).sort(function (a, b) { return a - b; });
    var steps = [];
    var prev = 0;
    tiers.forEach(function (cash) {
      var names = priced.filter(function (p) { return p[0] <= cash; })
        .map(function (p) { return p[2]; });
      var isDeposit = !!deposit && cash === Math.trunc(deposit);
      if (names.length === prev && !isDeposit) return;
      var added = names.slice(prev);
      steps.push({
        cash: cash,
        stocks: names.length,
        added: added,
        names: (added.length && steps.length) ? "+ " + added.join(" · ") : added.join(" · "),
        is_deposit: isDeposit
      });
      prev = names.length;
    });
    return steps;
  }

  function buildPayload() {
    var stocks = clone(seedPayload.stocks || []);
    var byCode = {};
    stocks.forEach(function (s) { byCode[s.code] = s; });
    var trades = state.trades.map(function (t) { return buildTrade(t, byCode); });
    trades.sort(function (a, b) {
      var da = String(a.entry_date || "");
      var db = String(b.entry_date || "");
      if (da < db) return 1;
      if (da > db) return -1;
      return (Number(b.id) || 0) - (Number(a.id) || 0);
    });

    var deposit = Number(state.deposit) || 0;
    var ongoing = trades.filter(function (t) { return t.status === "진행중" || t.status === "보류"; });
    var cost = 0, value = 0;
    ongoing.forEach(function (t) {
      cost += t.cost || 0;
      value += ((t.current_price != null ? t.current_price : t.entry_price) || 0) * (t.qty || 0);
    });
    var pnl = value - cost;
    var won = trades.filter(function (t) { return t.status === "익절"; });
    var lost = trades.filter(function (t) { return t.status === "손절"; });
    var hold = trades.filter(function (t) { return t.status === "보류"; });
    var running = trades.filter(function (t) { return t.status === "진행중"; });
    var closed = won.length + lost.length;
    var returns = trades.filter(function (t) { return t.result_return != null; })
      .map(function (t) { return t.result_return; });
    var t1s = trades.filter(function (t) { return t.t1_return != null; })
      .map(function (t) { return t.t1_return; });
    var best = null, worst = null;
    trades.forEach(function (t) {
      if (t.result_return == null) return;
      if (!best || t.result_return > best.result_return) best = t;
      if (!worst || t.result_return < worst.result_return) worst = t;
    });
    var totalPnl = 0;
    trades.forEach(function (t) { totalPnl += t.pnl || 0; });

    return {
      deposit: deposit,
      data_date: seedPayload.data_date || null,
      seeded: true,
      scan: clone(seedPayload.scan || {}),
      account: {
        deposit: deposit,
        cost: cost,
        value: value,
        pnl: pnl,
        pnl_rate: cost ? pnl / cost * 100 : 0.0,
        cash_left: deposit - cost,
        ongoing_count: running.length,
        hold_count: hold.length
      },
      stats: {
        total: trades.length,
        ongoing: running.length,
        won: won.length,
        lost: lost.length,
        hold: hold.length,
        closed: closed,
        win_rate: closed ? won.length / closed * 100 : null,
        avg_return: mean(returns),
        avg_t1_return: mean(t1s),
        total_pnl: totalPnl
      },
      types: SIGNAL_TYPES.map(function (sig) { return typeStats(trades, sig); }),
      best: tradeBrief(best),
      worst: tradeBrief(worst),
      cash_steps: buildCashSteps(stocks, deposit),
      stocks: stocks,
      trades: trades
    };
  }

  // ------------------------------------------------------- api handlers
  function ok(json, status) {
    var st = status || 200;
    return {
      ok: st >= 200 && st < 300,
      status: st,
      json: function () { return Promise.resolve(json); },
      text: function () { return Promise.resolve(JSON.stringify(json)); }
    };
  }
  function fail(message, status) {
    return ok({ ok: false, error: message }, status || 400);
  }

  function updateTrade(body) {
    var tid = Number(body.id);
    var t = null;
    for (var i = 0; i < state.trades.length; i++) {
      if (Number(state.trades[i].id) === tid) { t = state.trades[i]; break; }
    }
    if (!t) return fail("기록을 찾을 수 없습니다.", 404);
    var status = body.status !== undefined ? body.status : t.status;
    if (STATUSES.indexOf(status) < 0) return fail("잘못된 상태입니다.");
    var memo = body.memo !== undefined ? String(body.memo) : (t.memo || "");
    var map = stockMap();
    var stock = map[t.code];
    var liveClose = (stock && stock.close != null) ? stock.close : t.current_price;
    var exitPrice = t.exit_price != null ? t.exit_price : null;
    if ((status === "익절" || status === "손절") && exitPrice == null) {
      exitPrice = (body.exit_price !== undefined && body.exit_price !== null && body.exit_price !== "")
        ? Number(body.exit_price)
        : (liveClose != null ? liveClose : null);
    }
    if (status === "진행중" || status === "보류") exitPrice = null;
    t.status = status;
    t.memo = memo;
    t.exit_price = exitPrice;
    if (liveClose != null) t.current_price = liveClose;
    saveState();
    return ok({ ok: true, trade: buildTrade(t, map) });
  }

  function addTrade(body) {
    var code = String(body.code || "").trim();
    var map = stockMap();
    var stock = map[code] || null;
    var name = stock ? stock.name : null;
    if (!name) {
      for (var i = state.trades.length - 1; i >= 0; i--) {
        if (state.trades[i].code === code) { name = state.trades[i].name; break; }
      }
    }
    if (!name) return fail("스캔 목록에 없는 코드입니다.");

    var entry = body.entry_price;
    if (entry === undefined || entry === null || entry === "") {
      entry = (stock && stock.close != null) ? stock.close : null;
    }
    entry = Number(entry);
    if (!isFinite(entry) || entry <= 0) return fail("진입가를 확인하세요.");

    var signal = normalizeSignal(body.signal || "직접입력");
    var entryDate = body.entry_date || (stock && stock.date ? stock.date : todayKst());
    var memo = body.memo || "";
    var qty = body.qty;
    if (qty === undefined || qty === null || qty === "" || Number(qty) === 0) {
      var dep = Number(state.deposit) || 300000;
      qty = Math.max(1, Math.floor(dep / entry));
    }
    qty = Math.max(1, parseInt(qty, 10) || 1);

    var maxId = 0;
    state.trades.forEach(function (t) { if (Number(t.id) > maxId) maxId = Number(t.id); });
    var priceNow = (stock && stock.close != null) ? stock.close : entry;
    var sinceEntry = entry ? (priceNow - entry) / entry * 100 : 0;
    var t = {
      id: maxId + 1,
      code: code,
      name: name,
      signal: signal,
      entry_price: entry,
      entry_date: String(entryDate),
      qty: qty,
      status: "진행중",
      memo: memo,
      exit_price: null,
      current_price: priceNow,
      t1_return: null,
      peak_return: sinceEntry,
      trough_return: sinceEntry
    };
    state.trades.push(t);
    saveState();
    return ok({ ok: true, trade: buildTrade(t, map) });
  }

  function handleLocal(method, path, bodyText) {
    return ensureReady().then(function () {
      var body = {};
      if (bodyText) {
        try { body = JSON.parse(bodyText) || {}; } catch (e) { body = {}; }
      }
      var clean = String(path).replace(/^\.?\//, "").split("?")[0];

      if (clean === "api/load") {
        return ok(buildPayload());
      }

      if (clean === "api/settings" && method === "POST") {
        var dep = Number(body.deposit);
        if (!isFinite(dep)) return fail("예수금 금액을 확인하세요.");
        if (dep < 0) return fail("예수금은 0원 이상이어야 합니다.");
        state.deposit = dep;
        saveState();
        return ok({ ok: true, deposit: dep });
      }

      if (clean === "api/paper-trade" && method === "POST") {
        if (body.id !== undefined && body.id !== null) return updateTrade(body);
        return addTrade(body);
      }

      var m = /^api\/paper-trade\/(\d+)$/.exec(clean);
      if (m && method === "DELETE") {
        var id = Number(m[1]);
        var idx = -1;
        for (var i = 0; i < state.trades.length; i++) {
          if (Number(state.trades[i].id) === id) { idx = i; break; }
        }
        if (idx < 0) return fail("기록을 찾을 수 없습니다.", 404);
        state.trades.splice(idx, 1);
        saveState();
        return ok({ ok: true, deleted: id });
      }

      if (clean === "api/refresh-quotes") {
        return fail(
          "오프라인 모드입니다. 저장된 스냅샷(" + (seedPayload.data_date || "—") +
          ") 시세를 표시 중입니다. 실시간 시세는 ⚙ 설정에서 백엔드 서버 URL을 연결하면 됩니다.",
          400
        );
      }

      return fail("지원하지 않는 요청입니다: " + method + " " + clean, 404);
    });
  }

  // ------------------------------------------------------- fetch bridge
  function isApiPath(url) {
    return /^(\.\/|\/)?api\//.test(url);
  }

  window.fetch = function (input, init) {
    var url = typeof input === "string" ? input : ((input && input.url) || "");
    var method = String((init && init.method) || (input && input.method) || "GET").toUpperCase();
    var bodyText = (init && init.body) ? String(init.body) : null;

    if (isApiPath(url)) {
      var base = getBackend();
      if (base && realFetch) {
        var target = base + url.replace(/^\.?\//, "");
        var opts = {};
        if (init) {
          for (var k in init) {
            if (Object.prototype.hasOwnProperty.call(init, k)) opts[k] = init[k];
          }
        }
        opts.method = method;
        return realFetch(target, opts).then(function (r) {
          return r.text().then(function (txt) {
            var parsed = null;
            try { parsed = JSON.parse(txt); } catch (e) { parsed = null; }
            if (!parsed) {
              return fail("서버 응답을 해석하지 못했습니다. (HTTP " + r.status + ")", r.status || 502);
            }
            return ok(parsed, r.status);
          });
        }).catch(function (e) {
          return fail(
            "서버에 연결하지 못했습니다. 주소를 확인해 주세요. (" + (e && e.message ? e.message : e) + ")",
            503
          );
        });
      }
      return handleLocal(method, url, bodyText).catch(function (e) {
        return fail(e && e.message ? e.message : String(e), 500);
      });
    }
    return realFetch(input, init);
  };

  // ------------------------------------------------------- backup / restore
  function numOrNull(v) {
    return (v !== null && v !== undefined && v !== "" && isFinite(Number(v))) ? Number(v) : null;
  }

  // 백업 JSON({app, state:{...}} 또는 state 그대로)을 검증해 저장 가능한 상태로 정리합니다.
  function parseImportedState(body) {
    var s = body;
    if (s && typeof s === "object" && s.state && typeof s.state === "object") s = s.state;
    if (!s || typeof s !== "object" || !Array.isArray(s.trades)) return null;
    var deposit = Number(s.deposit);
    if (!isFinite(deposit) || deposit < 0) return null;
    var trades = [];
    var seen = {};
    for (var i = 0; i < s.trades.length; i++) {
      var t = s.trades[i];
      if (!t || typeof t !== "object") return null;
      var id = Number(t.id);
      if (!isFinite(id) || id <= 0 || Math.floor(id) !== id || seen[id]) return null;
      seen[id] = true;
      var code = String(t.code === null || t.code === undefined ? "" : t.code).trim();
      var name = String(t.name === null || t.name === undefined ? "" : t.name).trim();
      if (!code || !name) return null;
      var entry = Number(t.entry_price);
      if (!isFinite(entry) || entry <= 0) return null;
      var qty = parseInt(t.qty, 10);
      if (!isFinite(qty) || qty < 1) return null;
      var status = STATUSES.indexOf(t.status) >= 0 ? t.status : "진행중";
      var exitPrice = numOrNull(t.exit_price);
      if (status === "진행중" || status === "보류") exitPrice = null;
      var sig = t.signal !== null && t.signal !== undefined ? t.signal
        : (t.signal_raw !== null && t.signal_raw !== undefined ? t.signal_raw : "직접입력");
      trades.push({
        id: id,
        code: code,
        name: name,
        signal: normalizeSignal(sig),
        entry_price: entry,
        entry_date: String(t.entry_date === null || t.entry_date === undefined ? "" : t.entry_date),
        qty: qty,
        status: status,
        memo: t.memo !== null && t.memo !== undefined ? String(t.memo) : "",
        exit_price: exitPrice,
        current_price: numOrNull(t.current_price),
        t1_return: numOrNull(t.t1_return),
        peak_return: numOrNull(t.peak_return),
        trough_return: numOrNull(t.trough_return)
      });
    }
    return {
      version: 1,
      seedStamp: (seedPayload && seedPayload.data_date) || s.seedStamp || null,
      deposit: deposit,
      trades: trades
    };
  }

  function currentStateCopy() {
    var raw = readLS(STATE_KEY);
    if (raw) {
      try {
        var s = JSON.parse(raw);
        if (s && typeof s === "object" && Array.isArray(s.trades)) {
          s.deposit = Number(s.deposit) || 0;
          return clone(s);
        }
      } catch (e) { /* 손상된 값은 메모리 백업으로 대체 */ }
    }
    if (memoryState) return clone(memoryState);
    return null;
  }

  window.StockLocalConfig = {
    getBackend: function () {
      var b = getBackend();
      return b ? b.replace(/\/+$/, "") : "";
    },
    setBackend: setBackend,
    isLocalMode: function () { return !getBackend(); },
    // 기기에 저장된 예수금·매매 기록 상태 사본 (JSON 백업용)
    getState: currentStateCopy,
    // 백업 파일 내용을 검증만 하고 정리된 상태를 돌려줍니다 (복원 확인 화면용)
    inspectState: function (body) { return parseImportedState(body); },
    // 백업 파일 내용으로 기기 기록을 교체합니다.
    importState: function (body) {
      var norm = parseImportedState(body);
      if (!norm) return false;
      state = norm;
      saveStateTo(norm);
      return true;
    }
  };
})();
