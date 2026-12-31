/* ==========================================================================
   Part13 · 两融资金 —— 日度全市场融资融券 KPI + 余额曲线 + Top20 异动
   数据：/api/margin/daily（服务端 margin_scheduler 盘后归档 data/margin/{日}.json；
         云端靠 datatransfer 中继近 30 日，/data 回收后 3min 自愈）。金额单位＝亿元。
   口径：柱＝每日两融余额净变化（当日−前日，交易所口径）红涨绿跌；
         线＝两融余额（右轴，10000 亿＝1 万亿换算显示）；数据 T 日盘后发布（约 15:30–16:30）。
   交互：切入视图即刷新 + 视图可见时 5min 轮询；依赖 echarts（board.html 顶部已载）。
   ========================================================================== */
(function () {
  "use strict";

  function $(id) { return document.getElementById(id); }
  function num(v, d) { return (v == null || isNaN(Number(v))) ? "--" : Number(v).toLocaleString("zh-CN", { minimumFractionDigits: d || 0, maximumFractionDigits: d || 0 }); }
  function sign(v, d) { var x = Number(v); return (v == null || isNaN(x)) ? "--" : (x > 0 ? "+" : "") + num(x, d == null ? 1 : d); }
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]; }); }
  /* 亿元 → 展示（≥10000 亿转万亿） */
  function money(v) {
    if (v == null || isNaN(Number(v))) return "--";
    var x = Number(v);
    return Math.abs(x) >= 10000 ? (x / 10000).toFixed(2) + "万亿" : Math.round(x).toLocaleString("zh-CN") + "亿";
  }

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
            if (d && d.ok === false) throw new Error(d.reason || d.error || "接口错误");
            resolve(d);
          })
          .catch(function (e) { if (n >= max) reject(e); else setTimeout(go, 200 * n); });
      })();
    });
  }

  var chart = null, busy = false, lastLoad = 0, lastData = null;

  function kpiCard(k, v, dTxt, dCls) {
    return '<div class="mg-kpi"><div class="k">' + esc(k) + '</div><div class="v">' + esc(v) +
           '</div><div class="d ' + (dCls || "") + '">' + esc(dTxt) + '</div></div>';
  }

  function renderKpis(d) {
    var last = function (arr) { return arr && arr.length ? arr[arr.length - 1] : null; };
    var rzrq = last(d.rzrq), rz = last(d.rz), rq = last(d.rq), buy = last(d.buy);
    var dl = d.lastDelta, dlCls = dl > 0 ? "pos" : (dl < 0 ? "neg" : "");
    var dlLabel = dl == null ? "--" : sign(dl) + " 亿" + (d.lastDeltaDate ? "（" + d.lastDeltaDate + "）" : "");
    var ratio = (rzrq && rq != null) ? Math.round(rq / rzrq * 100) + "%" : "--";
    var md = d.mktdelta || {};
    var mLine = ["沪", "深", "北"].map(function (k) {
      var v = md[k];
      return k + " " + (v == null ? "--" : sign(v, 0) + "亿");
    }).join(" · ");
    var html = "";
    html += kpiCard("两融余额（融资+融券）", money(rzrq), "净变化 " + dlLabel, dlCls);
    html += kpiCard("融资余额", money(rz), "今日融资买入 " + num(buy, 0) + " 亿", "");
    html += kpiCard("融券余额", money(rq), "占两融余额 " + ratio, "");
    html += kpiCard("单日净变化（分交易所）", dl == null ? "--" : sign(dl) + " 亿", mLine, dlCls);
    $("mgKpis").innerHTML = html;
  }

  function renderNote(d) {
    var n = $("mgNote");
    if (!d || !d.count) { n.style.display = "none"; return; }
    var lines = "数据截至 " + d.latest + "（" + d.count + " 日）· T 日数据交易所盘后公布（约 15:30–16:30），源可能滞后";
    if (d.topBasis === "level") lines += " · Top20 为余额序（前日明细不可得，未排异动）";
    if (d.selfcheck === "warn") lines += " · ⚠ 存档自检异常（两日总余额偏差 15%–50%）";
    n.textContent = lines;
    n.className = "mg-note" + (d.selfcheck === "warn" ? " warn" : "");
    n.style.display = "";
  }

  function renderTop(d) {
    var tb = $("mgTopTable");
    if (!d || !d.top || !d.top.length) { tb.innerHTML = ""; return; }
    var head = "<tr><th>#</th><th>代码</th><th>名称</th><th>两融余额(亿)</th><th>单日净变化(亿)</th><th>较前日</th></tr>";
    var rows = d.top.map(function (x, i) {
      var hasDlt = x.dlt != null;
      var prev = hasDlt ? x.rzrq - x.dlt : null;
      var pct = (hasDlt && prev > 0) ? sign(x.dlt / prev * 100, 1) + "%" : "--";
      var cls = !hasDlt ? "" : (x.dlt > 0 ? "up" : (x.dlt < 0 ? "dn" : ""));
      return "<tr><td>" + (i + 1) + "</td><td>" + esc(x.code) + "</td><td>" + esc(x.name) +
             "</td><td>" + num(x.rzrq, 1) + "</td><td class='" + cls + "'>" + (hasDlt ? sign(x.dlt, 1) : "--") +
             "</td><td class='" + cls + "'>" + pct + "</td></tr>";
    }).join("");
    tb.innerHTML = head + rows;
  }

  function renderChart(d) {
    var el = $("marginChart");
    if (!el || !window.echarts || !d.count) return;
    if (!chart) chart = echarts.init(el);
    var barData = (d.delta || []).map(function (v) {
      if (v == null) return null;
      return { value: v, itemStyle: { color: v >= 0 ? "#d93630" : "#0aa06e" } };
    });
    chart.setOption({
      title: { text: "全市场两融余额（万亿）与每日净变化（亿元）", left: 8, top: 2,
               textStyle: { fontSize: 12, color: "#535c69" } },
      tooltip: {
        trigger: "axis", axisPointer: { type: "cross" },
        formatter: function (ps) {
          var i = ps && ps[0] ? ps[0].dataIndex : 0, out = ps && ps[0] ? esc(ps[0].axisValue) : "";
          (ps || []).forEach(function (p) {
            if (p == null || p.value == null) return;
            if (p.seriesName === "两融余额") out += "<br/>余额：" + money(p.value) +
              "（融资 " + num(d.rz[i]) + " 亿 / 融券 " + num(d.rq[i]) + " 亿）";
            else out += "<br/>日净变化：" + (d.delta[i] == null ? "—" : sign(d.delta[i]) + " 亿") +
              " · 融资买入 " + num(d.buy[i]) + " 亿";
          });
          return out;
        }
      },
      legend: { data: ["两融余额", "日净变化"], top: 2, right: 10, textStyle: { fontSize: 11 } },
      grid: { left: 58, right: 62, top: 34, bottom: 44 },
      dataZoom: [{ type: "inside" }, { type: "slider", height: 15, bottom: 6 }],
      xAxis: { type: "category", data: d.dates, axisLabel: { fontSize: 10, color: "#8a94a8" } },
      yAxis: [
        { type: "value", name: "净变化", nameTextStyle: { fontSize: 10, color: "#8a94a8" },
          axisLabel: { fontSize: 10, color: "#8a94a8" }, splitLine: { lineStyle: { color: "#e8edf5" } } },
        { type: "value", name: "余额(万亿)", nameTextStyle: { fontSize: 10, color: "#8a94a8" },
          axisLabel: { fontSize: 10, color: "#8a94a8",
            formatter: function (v) { return (v / 10000).toFixed(1); } } }
      ],
      series: [
        { name: "两融余额", type: "line", yAxisIndex: 1, data: d.rzrq, symbol: "none",
          smooth: 0.3, connectNulls: true, z: 3,
          lineStyle: { width: 2, color: "#3563c4" }, itemStyle: { color: "#3563c4" } },
        { name: "日净变化", type: "bar", data: barData, barMaxWidth: 10, z: 2 }
      ]
    }, true);
  }

  function showEmpty(msg) {
    $("mgEmpty").textContent = msg || "暂无两融数据（服务端首启回补近 60 交易日约 15 分钟，完成后自动出图）";
    $("mgEmpty").style.display = "";
    $("mgKpis").innerHTML = ""; $("mgTopTable").innerHTML = ""; $("mgNote").style.display = "none";
  }

  function refresh(force) {
    if (busy) return;
    var age = Date.now() - lastLoad;
    if (!force && lastData && age < 300000) return;
    busy = true;
    fetchJsonRetry("/api/margin/daily?days=60")
      .then(function (d) {
        lastData = d; lastLoad = Date.now();
        showEmpty("");
        renderKpis(d); renderChart(d); renderTop(d); renderNote(d);
      })
      .catch(function (e) {
        if (lastData) return;                    /* 有旧数据则保持旧图，仅控制台记录 */
        showEmpty("两融数据暂不可用：" + (e && e.message ? e.message : "接口失败"));
      })
      .then(function () { busy = false; });
  }

  /* 切入即刷新；视图可见时每 5min 轮询（两融为日度数据，盘中无需高频） */
  var prevHook = window.__onViewShown;
  window.__onViewShown = function (id) {
    if (typeof prevHook === "function") prevHook(id);
    if (id === "part13") refresh(true);
  };
  setInterval(function () {
    var el = $("part13");
    if (el && el.classList.contains("on")) refresh(false);
  }, 300000);
  window.addEventListener("resize", function () { if (chart) chart.resize(); });
})();
