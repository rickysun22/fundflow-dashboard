/* ==========================================================================
   Part12 · 竞价猎龙（自算版）——参照「竞价猎龙」设计逻辑的本地化模块
   流程：09:15–09:25 竞价进行中（过程拍预览）→ 09:25:40 全市场终值 → 四策略名单。
   数据：/api/auction/board（卡片+日期） /api/auction/rows（名单） /api/auction/live（过程预览）
   口径：动能=竞价成交额；能比=竞价额/流通市值；动比=量比(f10)；主力净额=9:26快照f62。
   胜率：买价=9:25竞价价，1/3/5日窗口内最高价>竞价价的占比（自上线日累积；
         卡片 tooltip 附原站 2026-11-13 快照参考值）。
   颜色沿用看板约定：红=上涨/净流入，绿=下跌/净流出。
   ========================================================================== */
(function () {
  "use strict";

  function $(id) { return document.getElementById(id); }
  function on(el, ev, fn) { if (el && typeof el.addEventListener === "function") el.addEventListener(ev, fn, false); }
  function fmt(v, n) { return (v == null || isNaN(Number(v))) ? "--" : Number(v).toFixed(n == null ? 2 : n); }
  function sign(v, n) { return (v == null || isNaN(Number(v))) ? "--" : (v > 0 ? "+" : "") + Number(v).toFixed(n == null ? 2 : n); }
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]; }); }
  function wan(v) {   /* 元 → 万/亿 */
    if (v == null || isNaN(Number(v))) return "--";
    var x = Number(v);
    if (Math.abs(x) >= 1e8) return (x / 1e8).toFixed(2) + "亿";
    return Math.round(x / 1e4).toLocaleString("zh-CN") + "万";
  }
  function yi(v) { return (v == null || isNaN(Number(v))) ? "--" : (Number(v) / 1e8).toFixed(1) + "亿"; }

  function fetchJsonRetry(url, tries) {
    var max = tries || 3;
    return new Promise(function (resolve, reject) {
      var n = 0;
      (function go() {
        n++;
        fetch(url, { cache: "no-store" })
          .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.text(); })
          .then(function (t) {
            if (!t || t.length < 2) throw new Error("empty body");
            var d = JSON.parse(t);
            if (d && d.ok === false) throw new Error(d.error || "接口错误");
            resolve(d);
          })
          .catch(function (e) { if (n >= max) reject(e); else setTimeout(go, 200 * n); });
      })();
    });
  }

  /* ---------- 状态 ---------- */
  var state = {
    phase: "", serverTime: "", today: "", date: "",   // date=""＝最新
    datePinned: false,                                 // 用户手动选日＝true（不再跟随服务端回退）
    dates: [], strategy: "one_word", cards: [],
    rows: [], sort: { key: "rank", dir: 1 },
    expanded: "", timer: null, loading: false, lastNote: ""
  };
  var SORT_KEYS = {
    rank: 1, c: 1, n: 1, a_pct: 1, amt: 1, qty: 1, energy: 1,
    main_net: 1, float_mv: 1, c_pct: 1
  };
  var PHASE_TXT = {
    pre: "竞价未开始 · 展示最近交易日", live: "竞价进行中 · 9:25:40 出名单",
    settle: "撮合完成 · 终值落库中…", done: "已出结果 · 可切日期复盘"
  };

  function setTag(id, txt, cls) {
    var t = $(id);
    if (!t) return;
    t.textContent = txt;
    t.className = cls || "tag";
  }

  /* ---------- 卡片 ---------- */
  function winLine(win) {
    if (!win || !win.n) return "胜率 -- · 样本积累中";
    var w = [win.win1, win.win3, win.win5].map(function (v) { return v == null ? "--" : v; });
    var g = [win.gain1, win.gain3, win.gain5].map(function (v) { return v == null ? "--" : sign(v, 1); });
    return "胜率 " + w.join("/") + "% · 幅 " + g.join("/") + "% · 样本 " + win.n;
  }
  function refLine(ref) {
    if (!ref) return "";
    return "原站参考：胜率 " + ref.win.join("/") + "% · 幅 " + ref.gain.join("/") + "%";
  }
  function renderCards() {
    var box = $("acCards");
    if (!box) return;
    if (!state.cards.length) { box.innerHTML = '<div class="ac-empty">暂无策略数据（全市场终值 9:25:40 采集，历史自上线日积累）</div>'; return; }
    box.innerHTML = state.cards.map(function (c) {
      var live = (state.phase === "live" || state.phase === "settle");
      var cnt = live ? "待撮合" : c.count;
      return '<button type="button" class="ac-card' + (state.strategy === c.id ? " on" : "") + '" data-ac="' + c.id + '" ' +
        'title="' + esc(c.desc) + "\n" + esc(winLine(c.win)) + "\n" + esc(refLine(c.ref)) + '">' +
        '<span class="t"><span>' + esc(c.name) + '</span><b class="cnt">' + cnt + "</b></span>" +
        '<span class="s">' + esc(winLine(c.win)) + "</span>" +
        "</button>";
    }).join("");
    Array.prototype.forEach.call(box.querySelectorAll("[data-ac]"), function (b) {
      b.addEventListener("click", function () {
        state.strategy = b.getAttribute("data-ac");
        state.expanded = "";
        renderCards();
        loadRows();
      });
    });
  }

  /* ---------- 名单表 ---------- */
  function cellPct(v) {
    if (v == null || isNaN(Number(v))) return "--";
    var x = Number(v), col = x > 0 ? "#c64e48" : (x < 0 ? "#14816c" : "#5a6472");
    return '<span style="color:' + col + ';font-weight:600">' + sign(x, 2) + "%</span>";
  }
  function cellNet(v) {
    if (v == null || isNaN(Number(v))) return "--";
    var x = Number(v), col = x > 0 ? "#c64e48" : (x < 0 ? "#14816c" : "#5a6472");
    return '<span style="color:' + col + ';font-weight:600">' + wan(x) + "</span>";
  }
  function renderTable() {
    var tbl = $("acTable");
    if (!tbl) return;
    var rs = state.rows.slice();
    var k = state.sort.key, dir = state.sort.dir;
    rs.sort(function (a, b) {
      var va = a[k], vb = b[k];
      if (k === "c" || k === "n" || k === "theme") { va = String(va || ""); vb = String(vb || ""); return va < vb ? -dir : (va > vb ? dir : 0); }
      va = (va == null || isNaN(Number(va))) ? -1e18 : Number(va);
      vb = (vb == null || isNaN(Number(vb))) ? -1e18 : Number(vb);
      return (va - vb) * dir;
    });
    var live = state.phase === "live";
    var isHistory = state.date && state.date !== (state.today || state.date);
    var head = "<thead><tr>" +
      ["代码", "名称", "题材", "现涨幅", "竞价涨幅", "动比", "能比", "竞价额", "主力净额", "流通值", "顺位", "竞价走势"]
        .map(function (h, i) {
          var keys = ["c", "n", "theme", "c_pct", "a_pct", "qty", "energy", "amt", "main_net", "float_mv", "rank", ""];
          var sortAttr = keys[i] && !live ? ' data-ack="' + keys[i] + '" style="cursor:pointer"' : "";
          var arrow = keys[i] === k ? (dir > 0 ? " ↑" : " ↓") : "";
          var title = "";
          if (h === "现涨幅") title = isHistory ? ' title="历史日期＝当日收盘涨幅"' : ' title="实时快照涨幅"';
          if (h === "动比") title = ' title="竞价量比（东财限流期间重建日暂缺）"';
          if (h === "竞价额") title = ' title="集合竞价成交额（9:25 撮合口径）"';
          return "<th" + sortAttr + title + ">" + h + arrow + "</th>";
        }).join("") + "</tr></thead>";
    if (live) {
      tbl.innerHTML = head + '<tbody><tr><td colspan="12" style="text-align:center;color:#7a8698;padding:18px 0">' +
        "竞价进行中——过程拍预览见上方「竞价预览」表；9:25:40 全市场终值落库后此处出策略名单。</td></tr></tbody>";
      return;
    }
    if (!rs.length) {
      var emptyMsg;
      if (state.date && state.dates.indexOf(state.date) < 0) emptyMsg = "该交易日无数据（历史数据由服务端自愈线程回补）";
      else if (state.lastNote) emptyMsg = state.lastNote;
      else emptyMsg = "当日该策略无命中（规则常量可在 server.py Part12 区调整）";
      tbl.innerHTML = head + '<tbody><tr><td colspan="12" style="text-align:center;color:#7a8698;padding:18px 0">' +
        emptyMsg + "</td></tr></tbody>";
      return;
    }
    var body = rs.map(function (r) {
      var exp = state.expanded === r.c;
      var main = "<tr class=\"ac-row" + (exp ? " on" : "") + "\" data-acr=\"" + r.c + "\">" +
        '<td class="mono">' + r.c + "</td>" +
        "<td>" + esc(r.n) + "</td>" +
        '<td style="max-width:150px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="' + esc(r.theme) + '">' + esc(r.theme || "-") + "</td>" +
        "<td>" + cellPct(r.c_pct) + "</td>" +
        "<td>" + cellPct(r.a_pct) + "</td>" +
        '<td class="mono">' + fmt(r.qty) + "</td>" +
        '<td class="mono">' + (r.energy == null ? "--" : fmt(r.energy, 0)) + "</td>" +
        '<td class="mono">' + wan(r.amt) + "</td>" +
        "<td>" + cellNet(r.main_net) + "</td>" +
        '<td class="mono">' + yi(r.float_mv) + "</td>" +
        '<td class="mono">' + r.rank + "</td>" +
        '<td style="color:#7a8698">' + (exp ? "收起 ▲" : "走势 ▼") + "</td>" +
        "</tr>";
      if (exp) main += '<tr class="ac-exp"><td colspan="12">' + sparkHtml(r) + "</td></tr>";
      return main;
    }).join("");
    tbl.innerHTML = head + "<tbody>" + body + "</tbody>";
    Array.prototype.forEach.call(tbl.querySelectorAll("[data-acr]"), function (tr) {
      tr.addEventListener("click", function () {
        var c = tr.getAttribute("data-acr");
        state.expanded = state.expanded === c ? "" : c;
        renderTable();
      });
    });
    Array.prototype.forEach.call(tbl.querySelectorAll("[data-ack]"), function (th) {
      th.addEventListener("click", function () {
        var key = th.getAttribute("data-ack");
        if (state.sort.key === key) state.sort.dir = -state.sort.dir;
        else { state.sort.key = key; state.sort.dir = (key === "rank") ? 1 : -1; }
        renderTable();
      });
    });
  }

  /* ---------- 行展开：竞价额走势（过程拍）SVG ---------- */
  function sparkHtml(r) {
    var tickPath = (r.ticks && r.ticks.length > 1) ? ticksSvg(r.ticks) :
      '<span style="color:#9aa5b5">无过程拍（该股不在当日候选池：候选 = 昨日涨停 ∪ 9:21 竞价涨幅≥3%）</span>';
    var jump = ' <a href="javascript:void(0)" data-acgo="' + r.c + '" style="color:#315b96;font-weight:600">跳个股查询 →</a>';
    var meta = "竞价额 " + wan(r.amt) + " · 竞价价 " + fmt(r.price) +
      (r.main_net != null ? " · 主力净额 " + wan(r.main_net) : "") +
      (r.lbc ? " · 昨日 " + r.lbc + " 板" : "") +
      (r.energy != null ? " · 能比 " + fmt(r.energy, 0) : "");
    return '<div class="ac-exp-box">' +
      '<div style="font-size:11px;color:#5a6472;margin-bottom:4px">' + meta + jump + "</div>" +
      '<div class="ac-spark">' + tickPath + "</div>" +
      '<div style="font-size:10px;color:#9aa5b5;margin-top:2px">过程拍（9:20–9:25 每 12 秒）：竞价额走势 · 拍数 ' +
      (r.ticks ? r.ticks.length : 0) + "</div></div>";
  }
  function ticksSvg(ticks) {
    var W = 560, H = 46, n = ticks.length;
    var amts = ticks.map(function (t) { return Number(t[1]) || 0; });
    var lo = Math.min.apply(null, amts), hi = Math.max.apply(null, amts);
    if (hi <= lo) hi = lo + 1;
    var pts = amts.map(function (a, i) {
      var x = (i / (n - 1)) * (W - 8) + 4;
      var y = H - 6 - ((a - lo) / (hi - lo)) * (H - 14);
      return x.toFixed(1) + "," + y.toFixed(1);
    }).join(" ");
    return '<svg width="' + W + '" height="' + H + '" style="max-width:100%">' +
      '<polyline points="' + pts + '" fill="none" stroke="#648bc1" stroke-width="1.6"/>' +
      '<circle cx="' + ((W - 8).toFixed(1)) + '" cy="' + (H - 6 - ((amts[n - 1] - lo) / (hi - lo)) * (H - 14)).toFixed(1) +
      '" r="2.4" fill="#c64e48"/></svg>';
  }

  /* ---------- 数据加载 ---------- */
  function applyBoard(d) {
    state.phase = d.phase || "done";
    state.serverTime = d.server_time || "";
    state.today = d.today || "";
    state.dates = d.dates || [];
    state.cards = d.cards || [];
    /* 用户未手动钉住日期时，跟随服务端返回（含非交易日自动回退到最近有数据的交易日） */
    if (!state.datePinned) state.date = d.date || "";
    if (state.date && state.dates.indexOf(state.date) < 0) state.date = state.dates[0] || "";
    setTag("acTagPhase", PHASE_TXT[state.phase] || state.phase,
      state.phase === "live" ? "tag ok" : (state.phase === "settle" ? "tag warn" : "tag"));
    var sel = $("acDateSel");
    if (sel) {
      var opts = '<option value="">最新</option>';
      state.dates.forEach(function (dt) {
        opts += '<option value="' + dt + '">' + dt + (dt === state.dates[0] ? "（最新）" : "") + "</option>";
      });
      sel.innerHTML = opts;
      sel.value = state.date || "";
    }
    renderCards();
    var qMap = { "live": "实时采集", "rebuild-exact": "精确重建", "backfill-sina": "旧回补" };
    var qTag = qMap[d.market_quality] || "";
    var mts = d.market_ts ? ((d.market_count || 0) + " 只 · " + d.market_ts + (qTag ? " · " + qTag : "")) : "尚无数据";
    var mt = $("acTagMkt");
    if (mt) {
      mt.textContent = mts;
      /* 近似重建不再显示标签/告警色（2026-12-02 用户要求去掉「近似重建」字样；结果已锁定，质量档不扰民） */
      mt.className = "tag" + (d.market_quality && d.market_quality !== "live" && d.market_quality !== "rebuild-approx" ? " warn" : "");
      mt.title = d.market_note || "";
    }
    var liveWrap = $("acLiveWrap");
    if (liveWrap) liveWrap.style.display = state.phase === "live" ? "" : "none";
  }

  function loadBoard(quiet) {
    var q = state.date ? "?date=" + encodeURIComponent(state.date) : "";
    return fetchJsonRetry("/api/auction/board" + q, quiet ? 1 : 2)
      .then(function (d) { applyBoard(d); })
      .catch(function (e) {
        if (!quiet) setTag("acTagPhase", "加载失败：" + e.message, "tag err");
      });
  }

  function loadRows() {
    var day = state.date || "";
    return fetchJsonRetry("/api/auction/rows?strategy=" + encodeURIComponent(state.strategy) +
      (day ? "&date=" + encodeURIComponent(day) : ""), 2)
      .then(function (d) {
        state.rows = d.items || [];
        state.lastNote = d.note || "";
        var note = d.note ? (" · " + d.note) : "";
        $("acMeta") && ($("acMeta").textContent =
          (state.phase === "live" ? "竞价进行中" :
           (({ "one_word": "一字定方向", "daily_one": "每日一票", "two_guns": "二炮", "grab": "竞价抢筹", "weak_to_strong": "弱转强首板" })[state.strategy] || "") +
           " · " + state.rows.length + " 只 · 快照 " + (d.ts || "--")) + note);
        /* 行展开时补过程拍 */
        var need = state.rows.filter(function (r) { return r.c === state.expanded && !r.ticks; });
        var p = Promise.resolve();
        if (state.expanded && need.length) p = attachTicks(state.rows);
        return p.then(renderTable);
      })
      .catch(function (e) {
        $("acMeta") && ($("acMeta").textContent = "名单加载失败：" + e.message);
      });
  }

  function attachTicks(rows) {
    var day = state.date || state.today;
    var secids = rows.map(function (r) { return r.secid; }).join(",");
    return fetchJsonRetry("/api/auction/ticks?date=" + encodeURIComponent(day) +
      "&secids=" + encodeURIComponent(secids), 1)
      .then(function (d) {
        var map = d.ticks || {};
        rows.forEach(function (r) { r.ticks = map[r.secid] || []; });
      })
      .catch(function () {
        rows.forEach(function (r) { r.ticks = []; });
      });
  }

  function loadLive() {
    return fetchJsonRetry("/api/auction/live", 1)
      .then(function (d) {
        var tbl = $("acLiveTable");
        if (!tbl) return;
        var items = d.items || [];
        setTag("acLiveTag", "候选池 " + items.length + " 只 · 最后拍 " + (d.ts || "--"), "tag");
        if (!items.length) {
          tbl.innerHTML = '<tr><td colspan="6" style="text-align:center;color:#7a8698;padding:14px 0">等待 9:21 预筛（候选=昨日涨停 ∪ 9:21 竞价涨幅≥3%）</td></tr>';
          return;
        }
        tbl.innerHTML = items.map(function (r) {
          return "<tr><td class=\"mono\">" + esc(r.c || (String(r.secid || "").split(".")[1] || "")) + "</td><td>" + esc(r.name || "") + "</td>" +
            "<td>" + cellPct(r.pct) + "</td><td class=\"mono\">" + wan(r.amt) + "</td>" +
            '<td class="mono">' + fmt(r.price) + "</td><td>" + esc(r.ts || "") + "</td></tr>";
        }).join("");
      })
      .catch(function () {});
  }

  /* ---------- 竞态与轮询 ---------- */
  function stopTimer() { if (state.timer) { clearInterval(state.timer); state.timer = null; } }
  function startTimer(ms) {
    stopTimer();
    state.timer = setInterval(function () {
      var isToday = !state.date || state.date === (state.dates[0] || state.today);
      if (state.phase === "live") { loadBoard(true); loadLive(); }
      else if (state.phase === "settle") { loadBoard(true); loadRows(); }
      else if (state.phase === "done" && isToday) {
        /* 盘后温和轮询（60s）：捕捉主力净额回填 / 东财恢复自动升级 / 抢筹重算，页面自动更新；
           查看历史日期（复盘）则停止轮询 */
        loadBoard(true); loadRows();
        startTimer(60000);
      } else stopTimer();
    }, ms || 12000);
  }

  /* ---------- 初始化 ---------- */
  function init() {
    if (!$("acCards")) return;   /* 区块不存在（未接入）直接退出 */
    on($("acRefresh"), "click", function () { state.date = $("acDateSel") ? ($("acDateSel").value || "") : ""; loadBoard(); loadRows(); loadLive(); });
    on($("acDateSel"), "change", function () {
      state.date = this.value || "";
      state.datePinned = true;
      state.expanded = "";
      loadBoard(true);
      loadRows();
      startTimer();   /* 今日视图恢复轮询；历史复盘由下一 tick 自动停 */
    });
    document.addEventListener("click", function (e) {
      var a = e.target && e.target.closest && e.target.closest("[data-acgo]");
      if (a && window.__goStock) {
        window.__goStock(a.getAttribute("data-acgo"), "");
        var tr = a.closest("tr.ac-row");
        state.expanded = "";
        renderTable();
      }
    });
    loadBoard().then(function () {
      if (state.phase === "live") loadLive();
      loadRows();
      startTimer();
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
