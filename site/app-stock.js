/* ==========================================================================
   第四部分 · 个股暗盘资金查询（原生JS，无框架无构建；仅依赖 echarts 与自身 /api/stock/* 接口）
   「暗盘资金」三个可观测口径：
     1) 主力资金流＝超大单+大单净流入（Level-1 逐笔拆单推算，分钟 + 日度）
     2) 大宗交易（场外协议成交：折溢价、成交额、买卖营业部）
     3) 龙虎榜席位（公开披露的异动资金）
   颜色沿用看板约定：红=净流入/上涨，绿=净流出/下跌，蓝=量能类。
   ========================================================================== */
(function () {
  "use strict";
  if (typeof echarts === "undefined") return;

  function $(id) { return document.getElementById(id); }
  function on(el, ev, fn) { if (el && typeof el.addEventListener === "function") el.addEventListener(ev, fn, false); }
  function fmt(v, n) { return (v == null || isNaN(Number(v))) ? "--" : Number(v).toFixed(n == null ? 2 : n); }
  function sign(v, n) { return (v == null || isNaN(Number(v))) ? "--" : (v > 0 ? "+" : "") + Number(v).toFixed(n == null ? 2 : n); }

  /* 带重试的 JSON 拉取（上游偶发空响应；登录态失效时给出明确提示） */
  function fetchJsonRetry(url, tries) {
    var max = tries || 3;
    return new Promise(function (resolve, reject) {
      var n = 0;
      (function go() {
        n++;
        fetch(url, { cache: "no-store" })
          .then(function (r) {
            if (r.status === 401) throw new Error("登录态失效，请刷新页面重新进入");
            if (!r.ok) throw new Error("HTTP " + r.status);
            return r.text();
          })
          .then(function (t) {
            if (!t || t.length < 2) throw new Error("empty body");
            var d = JSON.parse(t);
            if (d && d.ok === false) throw new Error(d.error || "上游错误");
            resolve(d);
          })
          .catch(function (e) {
            if (n >= max) reject(e);
            else setTimeout(go, 180 * n);
          });
      })();
    });
  }

  function isTradingTime() {
    var d = new Date(), day = d.getDay();
    if (day === 0 || day === 6) return false;
    var hm = d.getHours() * 100 + d.getMinutes();
    return (hm >= 915 && hm <= 1505);
  }

  /* 红绿柱系列的图例图标：硬分界线性渐变 → 左半红、右半绿，与柱子配色一致 */
  function rgLegendItem(name) {
    return {
      name: name,
      itemStyle: {
        color: {
          type: "linear", x: 0, y: 0, x2: 1, y2: 0,
          colorStops: [
            { offset: 0, color: "#d93630" }, { offset: 0.5, color: "#d93630" },
            { offset: 0.5, color: "#0aa06e" }, { offset: 1, color: "#0aa06e" }
          ]
        }
      }
    };
  }

  function setTag(txt, clsName) {
    var t = $("stockTag");
    if (!t) return;
    t.textContent = txt;
    t.className = clsName || "tag";
  }

  /* ---------- 状态 ---------- */
  var state = {
    secid: null, code: "", name: "",
    tab: "min",
    queryDate: "",       // 锚定日期 ""＝最新交易日；选历史日后 卡片/明暗双盘/日度图 均以该日为锚
    snap: null,          // {price, pct, amount亿, turnover, qtyRatio, mktcap亿, mainNet亿}
    ffday: null,         // 解析后的日度资金流数组（默认 250 日）
    todayMainSum: null,  // 分钟口径的当日主力净流入合计（亿），兜底 f62 缺失
    mxDark: null,        // {byDate: {date: 亿}} 妙想暗盘资金历史（东财APP专有口径）
    chip: null,          // 主力透视：筹码分布+主力成本估算 {ok, avgCost, mainCost, mainPnlPct, buckets[]}
    auction: null,       // 竞价额：{ok, today, history[], todayTicks[]} 服务端9:25自采终值
    rtAxis: null,        // 分时图固定轴：{day, code, dev, vmax} 当日只放大不缩小
    ffAxis: null,        // 分钟资金图固定轴：{day, code, vmax, cumLo, cumHi, dev} 当日只放大不缩小
    loading: false
  };
  var charts = { min: null, day: null, rt: null, dk: null };
  var lastMinData = null;

  function secidToSymbol(secid) {
    var p = String(secid || "").split(".");
    return (p[0] === "1" ? "sh" : "sz") + p[1];
  }

  /* ---------- 锚定日期（queryDate）视图助手 ----------
     queryDate="" 为最新交易日；否则卡片/明暗双盘/日度图都以该日为窗口右端。 */
  function viewRows() {
    var rows = state.ffday || [];
    if (!state.queryDate) return rows;
    for (var i = rows.length - 1; i >= 0; i--) {
      if (rows[i].date === state.queryDate) return rows.slice(0, i + 1);
    }
    return rows;   // 锚日不在窗口内（如刚换股）则退回全量
  }
  function viewLast() {
    var r = viewRows();
    return r.length ? r[r.length - 1] : null;
  }
  function isHistorical() {
    if (!state.queryDate || !state.ffday || !state.ffday.length) return false;
    return state.ffday[state.ffday.length - 1].date !== state.queryDate;
  }

  /* 暗盘基准日：锚定日 → 锚日；最新模式 → 今天。
     注意不能用 viewLast().date：东财日度资金流(fflow/daykline)最后一行滞后约2个交易日，
     拿它做「今日暗盘」参照会把几天前的暗盘值当今天的展示（与东财APP对不上）。
     周末/节假日妙想无「今日」暗盘 → 退回 ffday 末日（最近一个有暗盘值的交易日） */
  function darkRefDate() {
    var last = viewLast();
    if (!last) return null;
    if (isHistorical()) return last.date;
    var t = new Date();
    if (t.getDay() === 0 || t.getDay() === 6) return last.date;
    var pad = function (x) { return (x < 10 ? "0" : "") + x; };
    return t.getFullYear() + "-" + pad(t.getMonth() + 1) + "-" + pad(t.getDate());
  }

  function ensureMinChart() {
    var el = $("chartFfMin");
    if (!el) return null;
    if (!charts.min) charts.min = echarts.init(el);
    return charts.min;
  }
  function ensureDayChart() {
    var el = $("chartFfDay");
    if (!el) return null;
    if (!charts.day) charts.day = echarts.init(el);
    return charts.day;
  }
  function ensureRtChart() {
    var el = $("chartFfRt");
    if (!el) return null;
    if (!charts.rt) charts.rt = echarts.init(el);
    return charts.rt;
  }
  function ensureDkChart() {
    var el = $("chartFfDk");
    if (!el) return null;
    if (!charts.dk) charts.dk = echarts.init(el);
    return charts.dk;
  }

  /* ---------- 概览卡片 ---------- */
  function sumLastN(rows, n) {
    var s = 0, c = 0;
    for (var i = Math.max(0, rows.length - n); i < rows.length; i++) {
      if (rows[i] && rows[i].main != null) { s += rows[i].main; c++; }
    }
    return c ? s : null;
  }

  function cardHtml(k, v, sub, vCls) {
    return '<div class="card"><div class="k">' + k + '</div>' +
      '<div class="v ' + (vCls || "") + '">' + v + '</div>' +
      (sub ? '<div class="s">' + sub + '</div>' : '') + '</div>';
  }

  function renderCards() {
    var box = $("stockCards");
    if (!box) return;
    var s = state.snap;
    var hist = isHistorical();
    var last = viewLast();
    if (!s && !state.ffday && state.todayMainSum == null) return;
    var html = "";
    /* 价量卡：历史锚定日 → 用该日收盘价/涨跌幅（东财资金流日K无当日换手/市值口径）；
       最新交易日 → 实时快照 */
    if (hist && last) {
      var pCls = last.pct > 0 ? "up" : (last.pct < 0 ? "down" : "");
      html += cardHtml("收盘价", fmt(last.close, 2), last.date, pCls);
      html += cardHtml("涨跌幅", sign(last.pct, 2) + "%", "", pCls);
      html += cardHtml("当日主力(明盘)", sign(last.main / 1e8, 2) + " 亿", "",
        last.main > 0 ? "up" : (last.main < 0 ? "down" : ""));
    } else if (s) {
      var pctCls = s.pct > 0 ? "up" : (s.pct < 0 ? "down" : "");
      html += cardHtml("现价", fmt(s.price, 2), "", pctCls);
      html += cardHtml("成交额", fmt(s.amountYi, 2) + " 亿", "", "");
      html += cardHtml("换手率", fmt(s.turnover, 2) + "%", "", "");
      html += cardHtml("总市值", fmt(s.mktcapYi, 0) + " 亿", "", "");
    }
    /* 竞价行（第一行末尾）：今日竞价额卡（9:26 终值入库后填充；
       当日未采到时回退最近一个有数据的交易日并标注日期）+ 竞价预览图；其后明暗盘卡整体换行 */
    var _ad = (state.auction && state.auction.ok) ? state.auction : null;
    var at = _ad ? _ad.today : null;
    var ah = (!at && _ad && _ad.history && _ad.history.length)
      ? _ad.history[_ad.history.length - 1] : null;
    if (at) {
      html += cardHtml("今日竞价额", amtCn(at.amt),
        "竞价" + sign(at.pct, 2) + "% · " + (at.ts || at.date || ""),
        at.pct > 0 ? "up" : (at.pct < 0 ? "down" : ""));
    } else if (ah) {
      var _ahd = String(ah.date || "");
      html += cardHtml("竞价额·" + _ahd.slice(5), amtCn(ah.amt),
        "竞价" + sign(ah.pct, 2) + "% · " + _ahd,
        ah.pct > 0 ? "up" : (ah.pct < 0 ? "down" : ""));
    } else {
      html += cardHtml("今日竞价额", "--", "9:26 后更新", "");
    }
    html += auctionPreviewHtml();
    html += '<div class="cards-break"></div>';
    /* 资金框一分为二：上排明盘（公开口径主力资金流），下排妙想暗盘（东财APP专有口径） */
    var rows = viewRows();
    var mainToday = hist
      ? (last ? last.main / 1e8 : null)
      : (s ? ((s.mainNetYi != null) ? s.mainNetYi : state.todayMainSum) : state.todayMainSum);
    var dayLabel = hist ? "当日" : "今日";
    if (rows.length) {
      /* sumLastN 求和的原始单位是元，展示统一换算成亿 */
      var d5 = sumLastN(rows, 5), d10 = sumLastN(rows, 10);
      if (mainToday != null) {
        html += cardHtml(dayLabel + "明盘流入", sign(mainToday, 2) + " 亿", hist ? rows[rows.length - 1].date : "",
          mainToday > 0 ? "up" : (mainToday < 0 ? "down" : ""));
      }
      if (d5 != null) {
        html += cardHtml("5日明盘流入", sign(d5 / 1e8, 2) + " 亿", "",
          d5 > 0 ? "up" : (d5 < 0 ? "down" : ""));
      }
      if (d10 != null) {
        html += cardHtml("10日明盘流入", sign(d10 / 1e8, 2) + " 亿", "",
          d10 > 0 ? "up" : (d10 < 0 ? "down" : ""));
      }
      if (state.mxDark) {
        var k1 = mxSum(1), k5 = mxSum(5), k10 = mxSum(10);
        var roTip = state.mxNokey ? " · 库缺未采（侧栏⚙填Key解锁）" : "";
        if (k1) {
          html += cardHtml(dayLabel + "暗盘流入", sign(k1.sum, 2) + " 亿", hist ? last.date : "",
            k1.sum > 0 ? "up" : (k1.sum < 0 ? "down" : ""));
        }
        if (k5) {
          html += cardHtml("5日暗盘流入", sign(k5.sum, 2) + " 亿",
            "实采 " + k5.have + "/" + k5.of + " 日" + (k5.have < k5.of ? roTip : ""),
            k5.sum > 0 ? "up" : (k5.sum < 0 ? "down" : ""));
        }
        if (k10) {
          html += cardHtml("10日暗盘流入", sign(k10.sum, 2) + " 亿",
            "实采 " + k10.have + "/" + k10.of + " 日" + (k10.have < k10.of ? roTip : ""),
            k10.sum > 0 ? "up" : (k10.sum < 0 ? "down" : ""));
        }
      }
    }
    box.innerHTML = html || '<span class="tag">未取得行情快照</span>';
    renderFlowPanels();
  }

  /* 妙想暗盘最近 n 个交易日的净额合计（byDate 值已是亿元，窗口右端=锚定日/今日），缺数的日子跳过；无任何数据返回 null */
  function mxSum(n) {
    var rows = viewRows();
    if (!state.mxDark || !rows.length) return null;
    var ref = darkRefDate();
    var dates;
    if (ref && rows[rows.length - 1].date !== ref) {
      /* 最新模式：窗口右端移到今天 → 前 (n-1) 个交易日 + 今天。
         注意 JS 的 slice(-0)≡slice(0)：n=1 时前 0 日应为空，误取全会把「今日」算成整段合计 */
      var prev = rows.slice(Math.max(0, rows.length - (n - 1))).map(function (r) { return r.date; });
      dates = prev.concat([ref]);
    } else {
      dates = rows.slice(-n).map(function (r) { return r.date; });
    }
    var sum = 0, have = 0;
    dates.forEach(function (d) {
      var v = state.mxDark.byDate[d];
      if (v != null && !isNaN(Number(v))) { sum += Number(v); have++; }
    });
    return have ? { sum: sum, have: have, of: n } : null;
  }

  /* ---------- 图表上方的两块面板：主力动向 / 明暗双盘 ---------- */
  function wanYuan(v) {
    if (v == null || isNaN(Number(v))) return "--";
    return Math.round(Number(v) / 1e4).toLocaleString("en-US");
  }

  function fmtYiWan(v) {   // 亿 -> "4.45亿" / "-8239万"
    if (v == null || isNaN(Number(v))) return "--";
    var yuan = Number(v) * 1e8;
    return Math.abs(yuan) >= 1e8 ? (yuan / 1e8).toFixed(2) + "亿" : (yuan / 1e4).toFixed(0) + "万";
  }

  function absYiWan(v) {   // 亿 -> 无符号绝对值 "4.45亿" / "8239万"（方向词另配）
    if (v == null || isNaN(Number(v))) return "--";
    var yuan = Math.abs(Number(v)) * 1e8;
    return yuan >= 1e8 ? (yuan / 1e8).toFixed(2) + "亿" : (yuan / 1e4).toFixed(0) + "万";
  }

  function absYiWanParts(v) {   // 亿 -> {num, unit} 拆分数值与单位，供 kpi-v 数值大字 + small 小灰单位
    if (v == null || isNaN(Number(v))) return { num: "--", unit: "" };
    var yuan = Math.abs(Number(v)) * 1e8;
    return yuan >= 1e8
      ? { num: (yuan / 1e8).toFixed(2), unit: "亿" }
      : { num: (yuan / 1e4).toFixed(0), unit: "万" };
  }

  function renderFlowPanels() {
    var box = $("ffPanels");
    if (!box) return;
    var s = state.snap;
    /* 历史锚定日不依赖实时快照（面板取该日日度口径）；最新日无快照则面板隐藏 */
    if (!s && !isHistorical()) { box.innerHTML = ""; box.style.display = "none"; return; }
    box.style.display = "";

    /* 面板A · 主力动向：左三行 KPI、右侧四柱以中间 0 轴为界——正值红柱自 0 轴向上、负值绿柱自 0 轴向下
       历史锚定日：无公开分流入/流出口径，四柱/主力净改用该日日度净额（f53~f56），流入流出置 "--" */
    var histA = isHistorical(), lastRow = viewLast();
    var bars = (histA && lastRow)
      ? [["净超大", lastRow.huge], ["净大单", lastRow.big],
         ["净中单", lastRow.mid], ["净小单", lastRow.small]]
      : [["净超大", s.hugeNetYuan], ["净大单", s.bigNetYuan],
         ["净中单", s.midNetYuan], ["净小单", s.smallNetYuan]];
    var netMain = (histA && lastRow) ? lastRow.main : s.mainNetYuan;
    var maxAbs = 0;
    bars.forEach(function (b) { maxAbs = Math.max(maxAbs, Math.abs(b[1]) || 0); });
    if (!maxAbs) maxAbs = 1;
    var barsHtml = bars.map(function (b) {
      var v = b[1], neg = (v || 0) < 0;
      var h = Math.max(2, Math.round(Math.abs(v) / maxAbs * 50));
      return '<div class="ffbar">' +
        '<div class="bv' + (neg ? " down" : " up") + '">' + wanYuan(v) + '</div>' +
        '<div class="btrack"><div class="bfill ' + (neg ? "green" : "red") +
          '" style="' + (neg ? "top" : "bottom") + ':50%;height:' + h + '%"></div></div>' +
        '<div class="bl">' + b[0] + '</div></div>';
    }).join("");
    var netCls = netMain > 0 ? "up" : (netMain < 0 ? "down" : "");
    var panelA = '<div class="ffpanel ffpanel-a"><div class="ffp-title"><i></i>主力动向' +
      (histA ? '<span class="ffp-note">' + lastRow.date + ' · 分流入出无历史口径</span>' : '') + '</div>' +
      /* 上：三项文字 KPI 横排一行（小灰标签在上、粗体数值在下，参照主力透视） */
      '<div class="kpi-row">' +
      '<div class="kpi"><div class="kpi-k">主力流入</div>' +
        '<div class="kpi-v up">' + (histA ? "--" : wanYuan(s.mainInYuan) + '<small> 万</small>') + '</div></div>' +
      '<div class="kpi"><div class="kpi-k">主力流出</div>' +
        '<div class="kpi-v down">' + (histA ? "--" : wanYuan(s.mainOutYuan) + '<small> 万</small>') + '</div></div>' +
      '<div class="kpi"><div class="kpi-k">主力净流入</div>' +
        '<div class="kpi-v ' + netCls + '">' + wanYuan(netMain) + '<small> 万</small></div></div>' +
      '</div>' +
      /* 下：四柱整宽，填满剩余高度（0轴居中，绿柱向下 / 红柱向上） */
      '<div class="ffp-bars">' + barsHtml + '</div></div>';

    /* 面板B · 暗盘资金：上方 KPI + 下方三柱（暗盘/明盘/总量，0轴居中，同主力动向）
       明盘/暗盘均以锚定日为右端：历史日 → 该日日度主力净额 + 该日妙想暗盘；最新日 → 快照 f137 + 当日暗盘 */
    var histB = isHistorical(), anchorRow = viewLast();
    var mxToday = null;
    if (state.mxDark && anchorRow) {
      mxToday = state.mxDark.byDate[darkRefDate()];   /* 最新模式取「今日」暗盘，与明盘快照同日；锚定/周末=锚日/ffday末日 */
    }
    var mainYi;
    if (histB && anchorRow) mainYi = anchorRow.main / 1e8;
    else mainYi = (s.mainNetYuan != null && !isNaN(Number(s.mainNetYuan)))
      ? Number(s.mainNetYuan) / 1e8          // 精确口径（f137），与左侧主力动向面板一致
      : state.todayMainSum;                  // 兜底：分钟累计
    var darkYi = (mxToday != null && !isNaN(Number(mxToday))) ? Number(mxToday) : null;
    var totalYi = (mainYi != null && darkYi != null) ? (mainYi + darkYi) : null;
    var dirBadge = "", dirBody;
    if (mainYi != null && darkYi != null) {
      var same = (darkYi > 0) === (mainYi > 0);
      dirBadge = '<span class="badge ' + (same ? "same" : "div") + '">' + (same ? "一致" : "背离") + '</span>';
      /* 参照图一图二：只保留方向词 + 实心三角箭头，不再展示数字 */
      dirBody = '<div class="kpi-v ' + (darkYi > 0 ? "up" : "down") + '">暗盘' +
        (darkYi > 0 ? "流入 ▲" : "流出 ▼") + '</div>' +
        '<div class="kpi-v ' + (mainYi > 0 ? "up" : "down") + '">明盘' +
        (mainYi > 0 ? "流入 ▲" : "流出 ▼") + '</div>';
    } else {
      dirBody = '<div class="kpi-v muted">暗盘数据加载中…</div>';
    }
    var mainDirTxt = mainYi == null ? "--" : "主力净" + (mainYi > 0 ? "流入 ▲" : "流出 ▼");
    var mainDirCls = mainYi == null ? "" : (mainYi > 0 ? "up" : "down");
    /* 面板B下：三柱图（与主力动向同构，0轴居中：净流入红柱向上、净流出绿柱向下）
       左→右：暗盘 / 明盘 / 总量（总量 = 明盘 + 暗盘，自动含方向抵消）；
       柱高按 |值| 相对三者最大值缩放，最大柱顶到 0 轴上/下半区顶端 */
    var barSpecs = [["主力暗盘", darkYi], ["主力明盘", mainYi], ["总量", totalYi]];
    var maxAbsB = 0;
    barSpecs.forEach(function (b) { if (b[1] != null) maxAbsB = Math.max(maxAbsB, Math.abs(b[1])); });
    if (!maxAbsB) maxAbsB = 0.0001;
    var barsBHtml = barSpecs.map(function (b) {
      var v = b[1], neg = (v || 0) < 0;
      var h = (v == null) ? 0 : Math.max(2, Math.round(Math.abs(v) / maxAbsB * 50));
      return '<div class="ffbar">' +
        '<div class="bv' + (v == null ? " muted" : (neg ? " down" : " up")) + '">' +
          (v == null ? "--" : fmtYiWan(v)) + '</div>' +
        '<div class="btrack"><div class="bfill ' + (neg ? "green" : "red") +
          '" style="' + (neg ? "top" : "bottom") + ':50%;height:' + h + '%"></div></div>' +
        '<div class="bl">' + b[0] + '</div></div>';
    }).join("");
    var panelB = '<div class="ffpanel ffpanel-b"><div class="ffp-title"><i></i>暗盘资金</div>' +
      /* 上：三项文字 KPI 一行（左总量 / 中主力流向 / 右明暗盘方向），与主力动向同构 */
      '<div class="kpi-row">' +
      '<div class="kpi"><div class="kpi-k">主力净流入(含暗盘)</div>' +
        '<div class="kpi-v ' + (totalYi == null ? "" : (totalYi > 0 ? "up" : "down")) + '">' +
          fmtYiWan(totalYi) + '</div></div>' +
      '<div class="kpi"><div class="kpi-k">主力流向</div>' +
        '<div class="kpi-v ' + mainDirCls + '">' + mainDirTxt + '</div></div>' +
      '<div class="kpi"><div class="kpi-k">明暗盘方向' + dirBadge + '</div>' + dirBody + '</div>' +
      '</div>' +
      /* 下：三柱图（主力暗盘 / 主力明盘 / 总量），0 轴居中、填满剩余高度（与主力动向同构） */
      '<div class="ffp-bars">' + barsBHtml + '</div></div>';

    /* 面板C · 主力透视（筹码分布 + 主力成本估算，服务端 /api/stock/chips 算好） */
    var chip = state.chip;
    var panelC = '<div class="ffpanel ffpanel-c"><div class="ffp-title"><i></i>主力透视' +
      '<span class="ffp-note">筹码分布 · 本地估算</span></div>';
    if (chip && chip.ok && chip.buckets && chip.buckets.length) {
      var bmax = 0;
      chip.buckets.forEach(function (b) { if (b.v > bmax) bmax = b.v; });
      var bs = chip.buckets;
      var stepI = Math.max(1, Math.ceil(bs.length / 24));   // 最多24根条，保持高→低
      var bars = "";
      for (var bi = bs.length - 1; bi >= 0; bi -= stepI) {
        var bb = bs[bi];
        var bw = bmax ? Math.max(4, Math.round(bb.v / bmax * 100)) : 4;
        bars += '<div class="chiprow"><div class="chb" title="' + bb.p.toFixed(2) + ' 元"><i style="width:' + bw + '%"></i></div></div>';
      }
      var span = chip.pmax - chip.pmin;
      var costTop = (span > 0 && chip.avgCost != null)
        ? Math.round((1 - (chip.avgCost - chip.pmin) / span) * 1000) / 10 : null;
      var pnl = chip.mainPnlPct;
      panelC += '<div class="chip-card">' +
        /* 上：四项统计文字（2×2） */
        '<div class="chip-stats">' +
        '<div class="chip-stat"><div class="cs-k">筹码平均成本</div>' +
          '<div class="cs-v">' + (chip.avgCost != null ? chip.avgCost.toFixed(2) : "--") + '<small> 元</small></div></div>' +
        '<div class="chip-stat"><div class="cs-k">主力持股成本 <em class="est">估算</em></div>' +
          '<div class="cs-v">' + (chip.mainCost != null ? chip.mainCost.toFixed(2) : "--") + '<small> 元</small></div></div>' +
        '<div class="chip-stat"><div class="cs-k">主力浮盈率 <em class="est">估算</em></div>' +
          '<div class="cs-v ' + (pnl != null ? (pnl > 0 ? "up" : (pnl < 0 ? "down" : "")) : "") + '">' +
          (pnl != null ? (pnl > 0 ? "+" : "") + pnl.toFixed(1) : "--") + '<small> %</small></div></div>' +
        '<div class="chip-stat"><div class="cs-k">近20日主力成本 <em class="est">估算</em></div>' +
          '<div class="cs-v">' + (chip.mainCost20 != null ? chip.mainCost20.toFixed(2) : "--") + '<small> 元</small></div></div>' +
        '</div>' +
        /* 下：整宽筹码分布图 */
        '<div class="chip-chart">' +
        '<span class="chp top">' + chip.pmax.toFixed(2) + '</span>' +
        '<div class="chip-rows">' + bars +
        (costTop != null ? '<div class="chip-cost" style="top:' + costTop + '%"><span>筹码成本 ' +
          chip.avgCost.toFixed(2) + '</span></div>' : '') +
        '</div><span class="chp bot">' + chip.pmin.toFixed(2) + '</span></div>' +
        '</div></div>';
    } else {
      panelC += '<div class="ffp-body"><div class="muted">筹码分布加载中…</div></div></div>';
    }

    box.innerHTML = panelA + panelB + panelC;
  }

  /* ---------- 搜索与选择 ---------- */
  var sugTimer = null, sugRows = [], sugIdx = -1;

  function hideSug() {
    var b = $("stockSug");
    if (b) { b.style.display = "none"; b.innerHTML = ""; }
    sugRows = []; sugIdx = -1;
  }

  function renderSug(rows) {
    var b = $("stockSug");
    if (!b) return;
    sugRows = rows; sugIdx = -1;
    if (!rows.length) { hideSug(); return; }
    var html = "";
    rows.forEach(function (r, i) {
      html += '<div class="sug-item" data-i="' + i + '">' +
        '<span class="code">' + r.code + '</span><span>' + r.name + '</span>' +
        '<span class="mkt">' + r.mkt + '</span></div>';
    });
    b.innerHTML = html;
    b.style.display = "block";
  }

  function pickRow(r) {
    hideSug();
    state.secid = r.secid; state.code = r.code; state.name = r.name;
    state.mxDark = null;      // 换股后旧暗盘历史作废
    state.chip = null;        // 换股后旧筹码分布作废
    state.auction = null;     // 换股后旧竞价数据作废
    state.rtAxis = null;      // 换股后旧分时轴带宽作废
    state.ffAxis = null;      // 换股后旧分钟图轴带宽作废
    state.queryDate = "";     // 换股后旧锚定日作废，回到最新日
    state.ffdaySina = false; state.ffdayStale = false;   // 换股后口径提示重置
    state.mxBudgetExhausted = false; state.mxMissing = 0;
    var sd = $("stockDate");
    if (sd) { sd.innerHTML = '<option value="">日期：最新·当日</option>'; sd.className = ""; }
    var mn = $("minNote");
    if (mn) mn.style.display = "none";
    var inp = $("stockInput");
    if (inp) inp.value = r.code + " " + r.name;
    var nt = $("stockNameTag");
    if (nt) { nt.style.display = ""; nt.textContent = r.name + "（" + r.code + "）"; }
    try { localStorage.setItem("stock_last", JSON.stringify({ secid: r.secid, code: r.code, name: r.name })); } catch (e) {}
    loadAll();
  }

  function parseSuggest(d) {
    var table = d && d.QuotationCodeTable && d.QuotationCodeTable.Data || [];
    var out = [];
    table.forEach(function (x) {
      var qid = x.QuoteID || "";
      if (!/^[01]\.[0-9]{6}$/.test(qid)) return;          // 只留沪深A股/基金口径
      var mkt = /^1\./.test(qid) ? "沪" : "深";
      out.push({ secid: qid, code: x.Code, name: x.Name, mkt: mkt });
    });
    return out.slice(0, 8);
  }

  on($("stockInput"), "input", function () {
    var q = this.value.trim();
    if (sugTimer) clearTimeout(sugTimer);
    if (!q) { hideSug(); return; }
    /* 直接输入6位代码：回车即可查，不强制等联想 */
    sugTimer = setTimeout(function () {
      fetchJsonRetry("/api/stock/search?q=" + encodeURIComponent(q), 2)
        .then(function (d) { renderSug(parseSuggest(d)); })
        .catch(function () { hideSug(); });
    }, 250);
  });

  on($("stockInput"), "keydown", function (e) {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      if (!sugRows.length) return;
      e.preventDefault();
      sugIdx = e.key === "ArrowDown"
        ? (sugIdx + 1) % sugRows.length
        : (sugIdx - 1 + sugRows.length) % sugRows.length;
      var items = $("stockSug").querySelectorAll(".sug-item");
      items.forEach(function (el, i) { el.className = "sug-item" + (i === sugIdx ? " on" : ""); });
      return;
    }
    if (e.key === "Enter") {
      e.preventDefault();
      if (sugIdx >= 0 && sugRows[sugIdx]) { pickRow(sugRows[sugIdx]); return; }
      var q = this.value.trim();
      if (/^[0-9]{6}$/.test(q)) { goCode(q); return; }
      if (sugRows.length) { pickRow(sugRows[0]); }
      else { setTag("未找到匹配个股，试试6位代码", "tag err"); }
    }
  });

  on(document, "click", function (e) {
    var box = $("stockSug");
    if (box && box.style.display === "block" && !box.contains(e.target) && e.target !== $("stockInput")) {
      hideSug();
    }
  });

  on($("stockSug"), "click", function (e) {
    var item = e.target && e.target.closest ? e.target.closest(".sug-item") : null;
    if (!item) return;
    var r = sugRows[Number(item.getAttribute("data-i"))];
    if (r) pickRow(r);
  });

  on($("stockGo"), "click", function () {
    var q = $("stockInput").value.trim();
    if (sugRows.length === 1) { pickRow(sugRows[0]); return; }
    if (/^[0-9]{6}$/.test(q)) { goCode(q); return; }
    if (state.secid) { loadAll(); return; }
    setTag("请先选择具体个股", "tag err");
  });

  function goCode(c) {
    fetchJsonRetry("/api/stock/search?q=" + c, 2)
      .then(function (d) {
        var rows = parseSuggest(d);
        var hit = null;
        rows.forEach(function (r) { if (r.code === c) hit = r; });
        if (!hit && rows.length) hit = rows[0];
        if (hit) pickRow(hit);
        else setTag("未找到代码 " + c, "tag err");
      })
      .catch(function (e) { setTag("搜索失败：" + e.message, "tag err"); });
  }

  function applyTab() {
    var t = state.tab;
    $("chartFfMin").parentNode.style.display = (t === "min") ? "" : "none";
    $("chartFfDay").parentNode.style.display = (t === "day") ? "" : "none";
    $("chartFfRt").parentNode.style.display = (t === "rt") ? "" : "none";
    $("chartFfDk").parentNode.style.display = (t === "dk") ? "" : "none";
    $("lhbWrap").style.display = (t === "lhb") ? "" : "none";
    var btns = $("stockTabs").querySelectorAll(".tab");
    btns.forEach(function (b) {
      b.className = "tab" + (b.getAttribute("data-tab") === t ? " on" : "");
    });
    /* 容器 display:none 时初始化的 ECharts 尺寸为 0，切回来要 resize */
    setTimeout(function () {
      if (charts.min && t === "min") charts.min.resize();
      if (charts.day && t === "day") charts.day.resize();
      if (charts.rt && t === "rt") charts.rt.resize();
      if (charts.dk && t === "dk") charts.dk.resize();
    }, 30);
  }

  on($("stockTabs"), "click", function (e) {
    var b = e.target && e.target.closest ? e.target.closest(".tab") : null;
    if (!b) return;
    state.tab = b.getAttribute("data-tab");
    applyTab();
  });

  /* ---------- 分钟资金流 ---------- */
  /* 整齐刻度步长（1/2/5×10^n），供固定轴带宽取整 */
  function cleanStep(v) {
    if (!(v > 0)) return 0;
    var p = Math.pow(10, Math.floor(Math.log10(v)));
    var m = v / p;
    var sg = m <= 1 ? 1 : (m <= 2 ? 2 : (m <= 5 ? 5 : 10));
    return sg * p;
  }

  /* 分钟资金图（固定轴版，盘中分钟观测模式）：
     x 轴固定全日 241 格，分钟柱/累计线/价格线从左往右逐格生长；
     y 轴三轴带宽当日只放大不缩小（与分时图同算法）。 */
  function drawFfMin(klines, priceRows) {
    var c = ensureMinChart();
    if (!c) return;
    /* 固定 09:30–15:00 全日 241 格时间轴（与分时图同网格），未走到的分钟留空，
       分钟柱/累计线/价格线从左往右逐格生长；东财分钟资金流值为「当日累计净流入」，
       每分钟净流入 = 本分钟累计 - 上一分钟累计。 */
    var dayStr = klines.length ? String(klines[0].split(",")[0]).slice(0, 10) : "";
    var pre = (state.snap && state.snap.preclose != null && isFinite(Number(state.snap.preclose)))
      ? Number(state.snap.preclose) : null;
    function hhmm(t) {
      var h = Math.floor(t / 60), m2 = t % 60;
      return (h < 10 ? "0" : "") + h + ":" + (m2 < 10 ? "0" : "") + m2;
    }
    var times = [], slotIdx = {}, gi;
    for (gi = 0; gi <= 120; gi++) { slotIdx[hhmm(570 + gi)] = times.length; times.push(hhmm(570 + gi)); }
    for (gi = 1; gi <= 120; gi++) { slotIdx[hhmm(780 + gi)] = times.length; times.push(hhmm(780 + gi)); }
    var N = times.length;
    var main = [], cum = [], price = [], rowOf = [];
    for (gi = 0; gi < N; gi++) { main.push(null); cum.push(null); price.push(null); rowOf.push(null); }
    var prev = null, lastCumYuan = 0;
    klines.forEach(function (k) {
      var p = k.split(",");
      /* f51时间, f52主力累计, f53小单, f54中单, f55大单, f56超大单（单位：元，均为当日累计） */
      var si = slotIdx[p[0].slice(11, 16)];
      if (si == null) return;
      var cumYuan = Number(p[1]) || 0;
      var delta = (prev == null) ? cumYuan : (cumYuan - prev);
      prev = cumYuan;
      lastCumYuan = cumYuan;
      main[si] = { value: +(delta / 1e4).toFixed(1), itemStyle: { color: delta >= 0 ? "#d93630" : "#0aa06e" } };
      cum[si] = +(cumYuan / 1e8).toFixed(2);            // 亿元
      rowOf[si] = p;
    });
    state.todayMainSum = +(lastCumYuan / 1e8).toFixed(2);
    renderCards();

    /* 当日分时价格：新浪分钟K按时间对号入座（资金流与分时轴同网格，缺的留空） */
    var priceMap = {};
    (priceRows || []).forEach(function (r) {
      if (!r || !r.day) return;
      if (String(r.day).slice(0, 10) !== dayStr) return;
      var t2 = String(r.day).slice(11, 16);
      if (slotIdx[t2] != null && isFinite(Number(r.close))) priceMap[t2] = Number(r.close);
    });
    var hasPrice = Object.keys(priceMap).length > 0;
    var gi2;
    for (gi2 = 0; gi2 < N; gi2++) {
      if (priceMap[times[gi2]] != null) price[gi2] = priceMap[times[gi2]];
    }

    /* 三轴带宽当日只放大不缩小（state.ffAxis）：每分钟 ±对称、累计含 0、价格围绕昨收对称 */
    if (state.ffAxis && (state.ffAxis.day !== dayStr || state.ffAxis.code !== state.code)) state.ffAxis = null;
    var mAbs = 0, cLo = 0, cHi = 0, pLo = 1e9, pHi = -1e9;
    var i;
    for (i = 0; i < N; i++) {
      if (main[i]) mAbs = Math.max(mAbs, Math.abs(main[i].value));
      if (cum[i] != null) { if (cum[i] < cLo) cLo = cum[i]; if (cum[i] > cHi) cHi = cum[i]; }
      if (price[i] != null) { if (price[i] < pLo) pLo = price[i]; if (price[i] > pHi) pHi = price[i]; }
    }
    if (pre == null && hasPrice) pre = pLo;
    var barMax = cleanStep(Math.max(state.ffAxis ? state.ffAxis.barMax : 0, mAbs * 1.15 || 1)) || 1;
    cLo = Math.min(state.ffAxis ? state.ffAxis.cumLo : 0, cLo);
    cHi = Math.max(state.ffAxis ? state.ffAxis.cumHi : 0, cHi);
    if (!cLo && !cHi) { cLo = -0.1; cHi = 0.1; }
    var dev = 0;
    if (hasPrice && pre != null) {
      dev = Math.max(state.ffAxis ? state.ffAxis.dev : 0, Math.abs(pre - pLo), Math.abs(pHi - pre), pre * 0.012);
      dev = Math.ceil(dev * 20) / 20;
    }
    state.ffAxis = { day: dayStr, code: state.code, barMax: barMax, cumLo: cLo, cumHi: cHi, dev: dev };


    /* 分钟图只画「真实」的 主力净流入(明盘)。含暗盘因拿不到分钟级暗盘、估算贴不全原版，
       已收敛到日度图（那里用真实当日暗盘总量）；分钟图不再画含暗盘分时线 */

    var legend = [rgLegendItem("每分钟主力净流入"), "主力净流入"];
    if (hasPrice) legend.push("分时价格");
    c.setOption({
      title: { text: state.name + "（" + state.code + "）分钟主力净流入、累计与分时", left: 8, top: 6, padding: 0, textStyle: { fontSize: 14 } },
      legend: { data: legend, left: 8, top: 26, type: "scroll", height: 24, itemWidth: 16, itemHeight: 10,
                /* 主力净流入(黄)、分时价格(蓝)均常驻常显；含暗盘已收敛到日度图，分钟图不再画 */
                selected: function () {
                  var s = {};
                  if (hasPrice) s["分时价格"] = true;
                  return s;
                }() },
      grid: { top: 76, left: 16, right: hasPrice ? 66 : 16, bottom: 54, containLabel: true },
      tooltip: { trigger: "axis", formatter: function (ps) {
        var i = ps[0].dataIndex;
        var k = rowOf[i] || [];
        if (!k.length) return ps[0].axisValue;      /* 未走到的分钟：只报时间 */
        var out = [ps[0].axisValue];
        out.push("主力净流入（本分钟）：" + fmt(main[i] && main[i].value, 1) + " 万");
        out.push("主力净流入：" + fmt(cum[i], 2) + " 亿");
        if (hasPrice && price[i] != null) out.push("分时价格：" + fmt(price[i], 2) + " 元");
        if (k.length >= 6) {
          /* f53~f56 同样是当日累计口径 */
          out.push("累计 超大单：" + fmt(Number(k[5]) / 1e4, 0) + " 万｜大单：" + fmt(Number(k[4]) / 1e4, 0) + " 万");
          out.push("　 　 中单：" + fmt(Number(k[3]) / 1e4, 0) + " 万｜小单：" + fmt(Number(k[2]) / 1e4, 0) + " 万");
        }
        return out.join("<br/>");
      }},
      xAxis: { type: "category", data: times,
        axisLabel: { fontSize: 11,
          interval: function (i, v) { return ["09:30", "10:30", "11:30", "14:00", "15:00"].indexOf(v) >= 0; } },
        axisTick: { show: false } },
      yAxis: [
        { type: "value", name: "万元", min: -barMax, max: barMax, nameTextStyle: { align: "left" } },
        { type: "value", name: hasPrice ? "" : "累计（亿元）", min: cLo, max: cHi, splitLine: { show: false },
          position: "right", nameTextStyle: { align: "right" } },
        { type: "value", name: hasPrice ? "价格（元）" : "",
          min: hasPrice ? pre - dev : 0, max: hasPrice ? pre + dev : 0, splitLine: { show: false },
          position: "right", offset: hasPrice ? 42 : 0,
          axisLine: { show: hasPrice }, axisTick: { show: hasPrice },
          axisLabel: { show: hasPrice,
            /* min/max=pre±dev 浮点运算带尾巴（17.310000000000002）→ 标签固定 2 位小数 */
            formatter: function (v) { return Number(v).toFixed(2); } },
          nameTextStyle: { align: "right" } }
      ],
      dataZoom: [{ type: "inside", xAxisIndex: 0 }, { type: "slider", xAxisIndex: 0, height: 14, bottom: 12 }],
      series: [
        { name: "每分钟主力净流入", type: "bar", data: main, barWidth: "55%" },
        { name: "主力净流入", type: "line", yAxisIndex: 1, data: cum, connectNulls: false,
          showSymbol: false, lineStyle: { width: 1.3, color: "#e8862e", opacity: 0.75 },
          itemStyle: { color: "#e8862e", opacity: 0.75 } }
      ].concat(hasPrice ? [
        { name: "分时价格", type: "line", yAxisIndex: 2, data: price, connectNulls: false,
          showSymbol: false, lineStyle: { width: 1.4, color: "#4c7bf3" }, itemStyle: { color: "#4c7bf3" } }
      ] : [])
    }, true);
  }

  /* ---------- 日度资金流 ---------- */
  function drawFfDay(rows) {
    var c = ensureDayChart();
    if (!c) return;
    var dates = [], bars = [], cum = [], closes = [], darks = [], darkTotal = [];
    var acc = 0, darkSum = 0;
    var hasMxDark = !!(state.mxDark && Object.keys(state.mxDark.byDate || {}).length);
    rows.forEach(function (r) {
      acc += r.main;
      dates.push(r.date);
      bars.push({ value: +(r.main / 1e8).toFixed(2), itemStyle: { color: r.main >= 0 ? "#d93630" : "#0aa06e" } });
      var cumVal = +(acc / 1e8).toFixed(1);
      cum.push(cumVal);
      closes.push(r.close);
      /* 妙想暗盘日度净额（亿）：未补采到的日期计 0 贡献，累计曲线跨空档保持连续 */
      var dv = hasMxDark ? state.mxDark.byDate[r.date] : null;
      var dvNum = (dv != null && !isNaN(Number(dv))) ? +Number(dv).toFixed(2) : null;
      if (dvNum != null) darkSum += dvNum;
      darks.push(dvNum);
      /* 含暗盘累计 = 明盘(主力)区间累计 + 暗盘累计：两条线同一窗口、同一累加逻辑，紫线=黄线+暗盘 */
      darkTotal.push(+(cumVal + darkSum).toFixed(2));
    });
    var hasDarkLine = hasMxDark && darks.some(function (v) { return v != null; });
    var spanTxt = (state.queryDate && rows.length)
      ? "截至 " + rows[rows.length - 1].date + " · " + rows.length + "个交易日"
      : "近" + rows.length + "个交易日";
    c.setOption({
      title: { text: state.name + "（" + state.code + "）日度主力净流入、区间累计、含暗盘累计与收盘价（" + spanTxt + "）", left: 8, top: 6, padding: 0, textStyle: { fontSize: 14 } },
      legend: { data: [rgLegendItem("日主力净流入"), "区间累计", "收盘价"].concat(hasDarkLine ? [{ name: "含暗盘累计", itemStyle: { color: "#8b5cf6" } }] : []), left: 8, top: 26, type: "scroll", height: 24, itemWidth: 16, itemHeight: 10 },
      grid: { top: 72, left: 46, right: hasDarkLine ? 112 : 46, bottom: 54, containLabel: false },
      tooltip: { trigger: "axis", formatter: function (ps) {
        var i = ps[0].dataIndex;
        var out = [ps[0].axisValue];
        ps.forEach(function (p) {
          if (p.seriesType === "bar") out.push("日主力净流入：" + sign(p.value, 2) + " 亿");
          else if (p.seriesName === "区间累计") out.push("区间累计净流入：" + sign(p.value, 1) + " 亿");
          else if (p.seriesName === "含暗盘累计") out.push("含暗盘累计净流入：" + sign(p.value, 2) + " 亿（明盘区间累计＋暗盘累计）");
          else out.push("收盘价：" + fmt(p.value, 2));
        });
        return out.join("<br/>");
      } },
      xAxis: { type: "category", data: dates, axisLabel: { hideOverlap: true } },
      yAxis: [
        { type: "value", name: "净流入（亿元）", scale: true,
          nameTextStyle: { align: "left", fontSize: 11 }, axisLabel: { fontSize: 11 } },
        { type: "value", scale: true, splitLine: { show: false }, position: "right",
          axisLabel: { show: false }, axisLine: { show: false }, axisTick: { show: false } },
        { type: "value", name: "区间累计", scale: true, splitLine: { show: false }, position: "right", offset: 8,
          nameLocation: "end", nameGap: 8, nameTextStyle: { fontSize: 11 },
          axisLabel: { fontSize: 11 }, axisLine: { show: false }, axisTick: { show: false } },
        { type: "value", name: "含暗盘累计", scale: true, splitLine: { show: false }, position: "right",
          offset: hasDarkLine ? 72 : 8, nameLocation: "end", nameGap: 8, nameTextStyle: { fontSize: 11 },
          axisLabel: { fontSize: 11 }, axisLine: { show: false }, axisTick: { show: false } }
      ],
      dataZoom: [{ type: "inside", xAxisIndex: 0, moveOnMouseMove: false, zoomOnMouseWheel: true },
                 { type: "slider", xAxisIndex: 0, height: 14, bottom: 12 }],
      series: [
        { name: "日主力净流入", type: "bar", data: bars },
        { name: "区间累计", type: "line", yAxisIndex: 2, data: cum, connectNulls: true, showSymbol: false,
          lineStyle: { width: 1.8, color: "#e8862e" }, itemStyle: { color: "#e8862e" } },
        { name: "收盘价", type: "line", yAxisIndex: 1, data: closes, connectNulls: true, showSymbol: false,
          lineStyle: { width: 1.2, color: "#8a93a3", type: "dashed" }, itemStyle: { color: "#8a93a3" } }
      ].concat(hasDarkLine ? [
        { name: "含暗盘累计", type: "line", yAxisIndex: 3, data: darkTotal, connectNulls: false, showSymbol: true,
          symbolSize: 5, z: 5,
          lineStyle: { width: 1.5, color: "#8b5cf6" }, itemStyle: { color: "#8b5cf6" } }
      ] : [])
    }, true);
  }

  function parseFfDay(klines) {
    var rows = [];
    (klines || []).forEach(function (k) {
      var p = k.split(",");
      /* 日期,主力,小单,中单,大单,超大单,主力占比,…,收盘价,涨跌幅,… */
      rows.push({
        date: p[0], main: Number(p[1]) || 0, huge: Number(p[5]) || 0,
        big: Number(p[4]) || 0, mid: Number(p[3]) || 0, small: Number(p[2]) || 0,
        close: Number(p[11]), pct: Number(p[12])
      });
    });
    return rows;
  }

  /* ---------- 分时图（当日价格·均价·分钟成交量，新浪分钟K） ---------- */
  function drawRt(rows) {
    var c = ensureRtChart();
    if (!c) return;
    var pre = (state.snap && state.snap.preclose != null && isFinite(Number(state.snap.preclose)))
      ? Number(state.snap.preclose) : null;
    /* 新浪分钟K带前一交易日尾盘残行，只保留最后一日 */
    var dr = rows || [];
    var day = dr.length ? String(dr[dr.length - 1].day || "").slice(0, 10) : "";
    if (day) {
      dr = dr.filter(function (r) {
        return r && String(r.day || "").slice(0, 10) === day;
      });
    }
    /* 盘中分钟观测模式：固定 09:30–15:00 全日 241 格时间轴（午休不留空档），
       分钟按 hh:mm 对号入座，未走到的分钟保持 null —— 分时线从左往右逐格生长；
       y 轴带宽围绕昨收上下对称，当日只放大不缩小（state.rtAxis），刷新时坐标轴不再跳动重定 */
    function hhmm(t) {
      var h = Math.floor(t / 60), m2 = t % 60;
      return (h < 10 ? "0" : "") + h + ":" + (m2 < 10 ? "0" : "") + m2;
    }
    var times = [], slotIdx = {}, m;
    for (m = 0; m <= 120; m++) { slotIdx[hhmm(570 + m)] = times.length; times.push(hhmm(570 + m)); }
    for (m = 1; m <= 120; m++) { slotIdx[hhmm(780 + m)] = times.length; times.push(hhmm(780 + m)); }
    var price = [], avg = [], vols = [], dr2 = [];
    for (m = 0; m < times.length; m++) { price.push(null); avg.push(null); vols.push(null); dr2.push(null); }
    var cumA = 0, cumV = 0, prevClose = null, nMapped = 0;
    dr.forEach(function (r) {
      if (!r || !r.day) return;
      var t = String(r.day).slice(11, 16);
      var p = Number(r.close);
      if (!t || !isFinite(p)) return;
      var si = slotIdx[t];
      if (si == null) return;                     /* 网格外分钟（如 09:25 竞价残行）丢弃 */
      var a = Number(r.amount) || 0, v = Number(r.volume) || 0;
      cumA += a; cumV += v;
      price[si] = p;
      avg[si] = cumV ? +(cumA / cumV).toFixed(3) : null;
      var base = (prevClose == null) ? (pre || p) : prevClose;
      vols[si] = { value: v, itemStyle: { color: p >= base ? "#d93630" : "#0aa06e", opacity: 0.9 } };
      dr2[si] = r;
      prevClose = p;
      nMapped++;
    });
    if (!nMapped) { c.clear(); return; }
    var seen = price.filter(function (x) { return x != null; });
    if (pre == null) pre = seen[0];
    if (state.rtAxis && (state.rtAxis.day !== day || state.rtAxis.code !== state.code)) state.rtAxis = null;
    var dev = Math.max(state.rtAxis ? state.rtAxis.dev : 0,
      Math.abs(pre - Math.min.apply(null, seen)), Math.abs(Math.max.apply(null, seen) - pre),
      pre * 0.012);
    dev = Math.ceil(dev * 20) / 20;               /* 0.05 粒度取整带宽，刻度整齐 */
    var vmax = 0;
    vols.forEach(function (x) { if (x && x.value > vmax) vmax = x.value; });
    vmax = Math.max(state.rtAxis ? state.rtAxis.vmax : 0, vmax * 1.15, 1);
    state.rtAxis = { day: day, code: state.code, dev: dev, vmax: vmax };
    var lo = pre - dev, hi = pre + dev;
    function pctY(p) { return +((p / pre - 1) * 100).toFixed(2); }
    c.setOption({
      title: { text: state.name + "（" + state.code + "）分时图（价格 · 均价 · 成交量）", left: 8, top: 6, padding: 0, textStyle: { fontSize: 14 } },
      legend: { data: ["分时价格", "均价线"], left: 8, top: 26, type: "scroll", height: 24, itemWidth: 16, itemHeight: 10 },
      axisPointer: { link: [{ xAxisIndex: "all" }] },
      grid: [
        /* ECharts6 grid.outerBounds 会按各格 y 轴标签宽度分别内缩绘图区，两格宽窄不一
           → 上下格 axisPointer 虚线错位（dataZoom 窗口越窄越明显）。
           显式关闭并给足标签空间，两格严格同宽；下格整体下移，避免与上格重叠 */
        { top: 64, left: 52, right: 58, height: "52%", outerBoundsMode: "none" },
        { top: "73.5%", left: 52, right: 58, bottom: 28, outerBoundsMode: "none" }
      ],
      tooltip: { trigger: "axis", axisPointer: { type: "cross",
          label: { formatter: function (p) { return typeof p.value === "number" ? p.value.toFixed(2) : p.value; } } },
        formatter: function (ps) {
        var i = ps[0].dataIndex;
        if (price[i] == null) return times[i];      /* 未走到的分钟：只报时间 */
        var out = [times[i]];
        out.push("价格：" + fmt(price[i], 2) + " 元（" + sign(pctY(price[i]), 2) + "%）");
        if (avg[i] != null) out.push("均价：" + fmt(avg[i], 3) + " 元");
        if (vols[i]) out.push("成交量：" + fmt(vols[i].value / 100, 0) + " 手");
        var a = dr2[i] && Number(dr2[i].amount);
        if (isFinite(a)) out.push("成交额：" + fmt(a / 1e4, 0) + " 万元");
        return out.join("<br/>");
      } },
      xAxis: [
        { type: "category", gridIndex: 0, data: times, axisLabel: { show: false }, axisTick: { show: false }, axisLine: { lineStyle: { color: "#c9cfd8" } } },
        { type: "category", gridIndex: 1, data: times, axisLabel: { fontSize: 11,
            interval: function (i, v) { return ["09:30", "10:30", "11:30", "14:00", "15:00"].indexOf(v) >= 0; } },
          axisTick: { show: false }, axisLine: { lineStyle: { color: "#c9cfd8" } } }
      ],
      yAxis: [
        { type: "value", gridIndex: 0, min: lo, max: hi, scale: false,
          axisLabel: { fontSize: 11, formatter: function (v) { return v.toFixed(2); } },
          splitLine: { lineStyle: { color: "rgba(28,35,48,.08)" } } },
        { type: "value", gridIndex: 0, min: pctY(lo), max: pctY(hi), position: "right",
          axisLabel: { fontSize: 11, formatter: function (v) { return v.toFixed(2) + "%"; },
            color: function (v) { return v > 0 ? "#d93630" : (v < 0 ? "#0aa06e" : "#5b6472"); } },
          splitLine: { show: false } },
        { type: "value", gridIndex: 1, min: 0, max: vmax, splitNumber: 2, axisLabel: { fontSize: 10,
            formatter: function (v) { return v >= 1e6 ? (v / 1e6).toFixed(0) + "万手" : (v / 100).toFixed(0) + "手"; } },
          splitLine: { show: false } }
      ],
      series: [
        { name: "分时价格", type: "line", xAxisIndex: 0, yAxisIndex: 0, data: price, showSymbol: false, connectNulls: false, z: 6,
          lineStyle: { width: 1.6, color: "#4c7bf3" }, itemStyle: { color: "#4c7bf3" },
          areaStyle: { color: { type: "linear", x: 0, y: 0, x2: 0, y2: 1,
            colorStops: [{ offset: 0, color: "rgba(76,123,243,.22)" }, { offset: 1, color: "rgba(76,123,243,.02)" }] } },
          markLine: { silent: true, symbol: "none", z: 5,
            lineStyle: { type: "dashed", color: "#8a93a3", width: 1 },
            label: { formatter: "昨收 " + pre.toFixed(2), fontSize: 10, color: "#8a93a3",
              position: "insideStartTop", distance: 4 },
            data: [{ yAxis: pre }] } },
        { name: "均价线", type: "line", xAxisIndex: 0, yAxisIndex: 0, data: avg, showSymbol: false, connectNulls: false, z: 5,
          lineStyle: { width: 1.2, color: "#e8a33d" }, itemStyle: { color: "#e8a33d" } },
        { name: "成交量", type: "bar", xAxisIndex: 1, yAxisIndex: 2, data: vols, barWidth: "62%" }
      ]
    }, true);
  }

  /* ---------- 日K图（蜡烛 + MA5/MA10 + 成交量，新浪日线） ---------- */
  function drawDk(rows, turnMap, showN) {
    var c = ensureDkChart();
    if (!c) return;
    var dates = [], kdata = [], vols = [], closes = [];
    var prevC = null;
    (rows || []).forEach(function (r) {
      if (!r || !r.day) return;
      var o = Number(r.open), h = Number(r.high), l = Number(r.low), cl = Number(r.close), v = Number(r.volume);
      if (![o, h, l, cl].every(function (x) { return isFinite(x); })) return;
      dates.push(String(r.day).slice(0, 10));
      kdata.push([o, cl, l, h]);                    /* ECharts candlestick 顺序：开,收,低,高 */
      closes.push(cl);
      var pct = (prevC != null && prevC) ? +((cl / prevC - 1) * 100).toFixed(2) : null;
      vols.push({ value: v, pct: pct, itemStyle: { color: cl >= o ? "#d93630" : "#0aa06e", opacity: 0.9 } });
      prevC = cl;
    });
    if (dates.length < 2) { c.clear(); return; }
    function ma(n) {
      var out = [], s = 0;
      for (var i = 0; i < closes.length; i++) {
        s += closes[i];
        if (i >= n) s -= closes[i - n];
        out.push(i >= n - 1 ? +(s / n).toFixed(2) : null);
      }
      return out;
    }
    var ma5 = ma(5), ma10 = ma(10);
    /* 只展示最近 showN 根（MA 已按全序列算好，截断后 MA5/MA10 依旧完整） */
    if (showN && dates.length > showN) {
      var cut = dates.length - showN;
      rows = (rows || []).slice(cut);
      dates = dates.slice(cut); kdata = kdata.slice(cut); vols = vols.slice(cut);
      ma5 = ma5.slice(cut); ma10 = ma10.slice(cut);
    }
    var zoomStart = Math.max(0, Math.round((1 - Math.min(showN || dates.length, dates.length) / dates.length) * 100));
    c.setOption({
      title: { text: state.name + "（" + state.code + "）日K图（近" + dates.length + "日 · MA5/MA10）", left: 8, top: 6, padding: 0, textStyle: { fontSize: 14 } },
      legend: { data: ["MA5", "MA10"], left: 8, top: 26, type: "scroll", height: 24, itemWidth: 16, itemHeight: 10 },
      axisPointer: { link: [{ xAxisIndex: "all" }] },
      grid: [
        /* 同分时图：关闭 outerBounds 保证两格同宽（dataZoom 拉长周期后虚线不再错位），
           下格下移拉开与上格的间隙 */
        { top: 64, left: 52, right: 20, height: "50%", outerBoundsMode: "none" },
        { top: "71%", left: 52, right: 20, bottom: 46, outerBoundsMode: "none" }
      ],
      tooltip: { trigger: "axis", axisPointer: { type: "cross" }, formatter: function (ps) {
        var i = ps[0].dataIndex;
        var k = kdata[i] || [];
        var out = [dates[i]];
        if (k.length === 4) {
          out.push("开：" + fmt(k[0], 2) + "　收：" + fmt(k[1], 2));
          out.push("低：" + fmt(k[2], 2) + "　高：" + fmt(k[3], 2));
          if (vols[i] && vols[i].pct != null) out.push("涨跌幅：" + sign(vols[i].pct, 2) + "%");
        }
        if (vols[i]) out.push("成交量：" + fmt(vols[i].value / 100, 0) + " 手");
        var a = rows && rows[i] && Number(rows[i].amount);
        if (isFinite(a)) out.push("成交额：" + fmt(a / 1e8, 2) + " 亿");
        /* 换手率：东财日K f61 按日期对齐（新浪日K无此字段），缺数不显示 */
        var tv = turnMap ? turnMap[dates[i]] : null;
        if (tv != null && isFinite(Number(tv))) out.push("换手率：" + fmt(Number(tv), 2) + "%");
        ps.forEach(function (p) {
          if (p.seriesName === "MA5" || p.seriesName === "MA10")
            out.push(p.seriesName + "：" + fmt(p.value, 2));
        });
        return out.join("<br/>");
      } },
      dataZoom: [
        { type: "inside", xAxisIndex: [0, 1], start: zoomStart, end: 100 },
        { type: "slider", xAxisIndex: [0, 1], height: 14, bottom: 12, start: zoomStart, end: 100 }
      ],
      xAxis: [
        { type: "category", gridIndex: 0, data: dates, axisLabel: { show: false }, axisTick: { show: false }, axisLine: { lineStyle: { color: "#c9cfd8" } } },
        { type: "category", gridIndex: 1, data: dates, axisLabel: { hideOverlap: true, fontSize: 11 }, axisTick: { show: false }, axisLine: { lineStyle: { color: "#c9cfd8" } } }
      ],
      yAxis: [
        { type: "value", gridIndex: 0, scale: true,
          axisLabel: { fontSize: 11 }, splitLine: { lineStyle: { color: "rgba(28,35,48,.08)" } } },
        { type: "value", gridIndex: 1, splitNumber: 2, axisLabel: { fontSize: 10,
            formatter: function (v) { return v >= 1e6 ? (v / 1e6).toFixed(0) + "M" : (v / 1e3).toFixed(0) + "K"; } },
          splitLine: { show: false } }
      ],
      series: [
        { name: "日K", type: "candlestick", xAxisIndex: 0, yAxisIndex: 0, data: kdata, z: 6,
          itemStyle: { color: "#d93630", color0: "#0aa06e", borderColor: "#d93630", borderColor0: "#0aa06e" } },
        { name: "MA5", type: "line", xAxisIndex: 0, yAxisIndex: 0, data: ma5, showSymbol: false, connectNulls: false, z: 5,
          lineStyle: { width: 1.2, color: "#8b5cf6" }, itemStyle: { color: "#8b5cf6" } },
        { name: "MA10", type: "line", xAxisIndex: 0, yAxisIndex: 0, data: ma10, showSymbol: false, connectNulls: false, z: 5,
          lineStyle: { width: 1.2, color: "#e6842a" }, itemStyle: { color: "#e6842a" } },
        { name: "成交量", type: "bar", xAxisIndex: 1, yAxisIndex: 1, data: vols, barWidth: "62%" }
      ]
    }, true);
  }

  /* ---------- 龙虎榜 ---------- */
  function renderLhb(rows) {
    var tb = $("lhbTable");
    var title = $("lhbTitle");
    if (!rows.length) {
      if (title) title.textContent = "龙虎榜记录（近一年）";
      tb.innerHTML = "<tbody><tr><td class='empty-row'>近一年无龙虎榜上榜记录</td></tr></tbody>";
      return;
    }
    if (title) title.textContent = "龙虎榜记录（近一年 · 显示最近" + rows.length + "次）";
    var html = "<thead><tr><th>日期</th><th>上榜原因</th><th class='num'>当日涨跌幅</th>" +
      "<th class='num'>龙虎榜买入(亿)</th><th class='num'>龙虎榜卖出(亿)</th><th class='num'>净买入(亿)</th>" +
      "<th>解读</th></tr></thead><tbody>";
    rows.forEach(function (r) {
      var cls = r.net > 0 ? "up" : (r.net < 0 ? "down" : "");
      html += "<tr><td>" + r.date + "</td><td>" + (r.reason || "--") + "</td>" +
        "<td class='num " + (r.chg > 0 ? "up" : (r.chg < 0 ? "down" : "")) + "'>" + sign(r.chg, 2) + "%</td>" +
        "<td class='num'>" + fmt(r.buy, 2) + "</td>" +
        "<td class='num'>" + fmt(r.sell, 2) + "</td>" +
        "<td class='num " + cls + "'>" + sign(r.net, 2) + "</td>" +
        "<td title=\"" + (r.explain || "").replace(/"/g, "&quot;") + "\">" + (r.explain || "--") + "</td></tr>";
    });
    html += "</tbody>";
    tb.innerHTML = html;
  }

  function goStock(code, name) {
    if (!/^[0-9]{6}$/.test(String(code))) return;
    var first = String(code).charAt(0);
    pickRow({
      secid: (first === "6" || first === "9" ? "1." : "0.") + code,
      code: String(code), name: name || String(code),
      mkt: (first === "6" || first === "9") ? "沪" : "深"
    });
  }

  /* ---------- 今日异动时间线（东财异动池按股过滤，随全市场 feed 更新） ---------- */
  function loadStockChanges() {
    if (!state.secid) return Promise.resolve();
    var sid = state.secid;
    return fetchJsonRetry("/api/stock/changes?secid=" + sid)
      .then(function (d) {
        if (state.secid !== sid) return;          /* 换股后丢弃过期响应，不覆盖新渲染 */
        var rows = (d && d.changes) || [];
        var tb = $("stockChgTable");
        if (!tb) return;
        var tag = $("stockChgTag");
        if (!rows.length) {
          tb.innerHTML = "<tbody><tr><td class='empty-row'>今日暂无异动记录（监控窗口为全市场最近约 300 条异动）</td></tr></tbody>";
          if (tag) { tag.textContent = "今日 0 条"; tag.className = "tag"; }
          return;
        }
        var html = "<thead><tr><th>时间</th><th>类型</th><th class='num'>相关信息</th><th class='num'>当时价格</th></tr></thead><tbody>";
        rows.forEach(function (r) {
          var cls = r.dir > 0 ? "up" : (r.dir < 0 ? "down" : "");
          html += "<tr><td>" + r.tm + "</td><td class='" + cls + "'>" + r.tn +
            "</td><td class='num " + cls + "'>" + r.txt + "</td><td class='num'>" +
            (r.px != null ? Number(r.px).toFixed(2) : "--") + "</td></tr>";
        });
        tb.innerHTML = html + "</tbody>";
        if (tag) {
          tag.textContent = "今日 " + rows.length + " 条 · 最近 " + rows[0].tm;
          tag.className = "tag ok";
        }
      })
      .catch(function () {
        var tag = $("stockChgTag");
        if (tag && state.secid === sid) {
          tag.textContent = "异动加载失败（随刷新自动重试）";
          tag.className = "tag err";
        }
      });
  }

  /* ---------- 妙想暗盘资金历史（东财APP专有口径，双问法见 server 端注释） ----------
     取数窗口＝锚定日往回 20 个交易日：最新日即尾部 20 日，历史日则覆盖该日及其前 19 日 */
  function loadMxDark() {
    var rows = viewRows();
    if (!state.secid || !rows || rows.length < 3) return;
    /* 最新模式：取数窗口右端移到今天（服务端才补采/盘中重采当日暗盘）；锚定日/周末维持 ffday 窗 */
    var ref = darkRefDate();
    var dates = rows.slice(-20).map(function (r) { return r.date; });
    if (ref && dates[dates.length - 1] !== ref) {
      dates = rows.map(function (r) { return r.date; }).slice(-19).concat([ref]);
    }
    var sid = state.secid;
    var base = "/api/stock/mxdarkhist?code=" + state.code +
               "&name=" + encodeURIComponent(state.name) + "&dates=" + dates.join(",") +
               "&u=" + encodeURIComponent(window.MXUID || "");
    function applyDark(d) {
      if (state.secid !== sid) return;        /* 换股竞态守卫 */
      if (!(d && d.ok && d.byDate)) return;
      state.mxDark = { byDate: d.byDate };
      state.mxNokey = !!d.nokey;               /* 只读模式：共享库缺日且无 key 可采 */
      state.mxBudget = d.budget || null;
      state.mxBudgetExhausted = !!d.budgetExhausted;
      state.mxMissing = (d.missing || []).length;
      renderDataHint();
      renderCards();
      drawFfDay(viewRows().slice(-20));    /* 日度图恒为近20交易日（锚日则=锚日往前20日）；分钟图不再画含暗盘 */
    }
    /* 提速：先读本地缓存（秒回）立刻渲染已采到的暗盘；再后台补采缺失日，完成后补渲染 */
    fetchJsonRetry(base + "&cacheonly=1", 1).then(applyDark).catch(function () {});
    fetchJsonRetry(base, 2).then(applyDark).catch(function () {});
  }

  /* ---------- 主力透视：筹码分布 + 主力成本估算（服务端算好，前端只渲染） ---------- */
  function loadChips() {
    if (!state.secid) return;
    var sid = state.secid;
    fetchJsonRetry("/api/stock/chips?secid=" + state.secid, 2)
      .then(function (d) {
        if (state.secid !== sid) return;    /* 换股竞态守卫 */
        if (d && d.ok) {
          state.chip = d;
          renderFlowPanels();
        }
      })
      .catch(function () {});
  }

  /* ---------- 查询日期（历史日锚定） ----------
     ffday 载入后在 #stockDate 生成候选日；选中后 state.queryDate 生效，
     卡片 / 明暗双盘 / 日度图 / 妙想暗盘取数窗 均以该日为右端；分钟级仅最新交易日可看。 */
  function buildDateOptions() {
    var sel = $("stockDate");
    if (!sel || !state.ffday || !state.ffday.length) return;
    var dates = state.ffday.map(function (r) { return r.date; });
    var html = '<option value="">日期：最新·当日</option>';
    for (var i = dates.length - 1; i >= 0; i--) {
      html += '<option value="' + dates[i] + '">' + dates[i] +
        (i === dates.length - 1 ? "（最新）" : "") + "</option>";
    }
    /* 旧锚日不在新窗口内（如换股）则回退最新 */
    if (state.queryDate && dates.indexOf(state.queryDate) < 0) state.queryDate = "";
    sel.innerHTML = html;
    sel.value = state.queryDate || "";
    sel.className = state.queryDate ? "has-date" : "";
  }

  function applyQueryEffects() {
    var hist = isHistorical();
    var note = $("minNote");
    if (note) note.style.display = hist ? "" : "none";
    if (hist && state.tab !== "day") { state.tab = "day"; applyTab(); }
    renderCards();                                   /* 卡片+双盘按锚日重算（内部调 renderFlowPanels） */
    if (state.ffday && viewRows().length) drawFfDay(viewRows().slice(-20));   /* 恒近20交易日 */
    if (hist) loadMxDark();                          /* 按锚日重取妙想暗盘窗口（缺日补采，失败静默） */
    if ($("stockTag")) {
      setTag(hist ? "截至 " + state.queryDate + "（分钟级仅最新交易日）" : "已载入最新数据",
             hist ? "tag" : "tag ok");
    }
  }

  on($("stockDate"), "change", function () {
    state.queryDate = this.value || "";
    this.className = state.queryDate ? "has-date" : "";
    applyQueryEffects();
  });

  /* 视图切换钩子：进入「市场暗盘资金流」视图时按需加载排行 */
  window.__onViewShown = function (id) {
  };
  /* 供其他模块（自选股·连板全景）跳转个股查询用 */
  window.__goStock = goStock;

  /* ---------- 数据加载 ---------- */
  function loadSnapshot() {
    var sid = state.secid;
    return fetchJsonRetry("/api/stock/snapshot?secid=" + state.secid)
      .then(function (d) {
        if (state.secid !== sid) return;    /* 换股竞态守卫：丢弃旧股在途响应 */
        var x = d && d.data;
        if (!x) throw new Error("快照为空");
        /* qt/stock/get 字段：f43现价 f169涨跌额 f170涨跌幅 f48成交额 f168换手 f50量比
           f60昨收 f116总市值；资金分档 f135主力流入 f136主力流出 f137主力净
           f140超大净 f143大单净 f146中单净 f149小单净（单位均为元） */
        state.snap = {
          price: x.f43, pct: x.f170,
          amountYi: Number(x.f48) / 1e8,
          turnover: x.f168, qtyRatio: x.f50, preclose: x.f60,
          mktcapYi: (x.f116 != null) ? Number(x.f116) / 1e8 : null,
          mainNetYi: null,
          mainInYuan: x.f135, mainOutYuan: x.f136, mainNetYuan: x.f137,
          hugeNetYuan: x.f140, bigNetYuan: x.f143,
          midNetYuan: x.f146, smallNetYuan: x.f149
        };
        renderCards();
      });
  }

  function loadFfMin() {
    var sid = state.secid;
    var sym = secidToSymbol(state.secid);
    return Promise.all([
      fetchJsonRetry("/api/stock/ffmin?secid=" + state.secid),
      fetchJsonRetry("/api/kline?symbol=" + sym + "&scale=1&datalen=260").catch(function () { return null; })
    ]).then(function (rs) {
      if (state.secid !== sid) return;       /* 换股竞态守卫 */
      var klines = (rs[0] && rs[0].data && rs[0].data.klines) || [];
      if (!klines.length) throw new Error("无分钟资金流");
      /* 过滤脏行：上游偶发返回累计值非数值的分钟（差分会因此断裂），直接剔除，
         剔除后差分在相邻有效行间仍正确跨行相抵 */
      klines = klines.filter(function (row) {
        return isFinite(Number(row.split(",")[1]));
      });
      if (!klines.length) throw new Error("无分钟资金流");
      lastMinData = { klines: klines, priceRows: Array.isArray(rs[1]) ? rs[1] : null };
      drawFfMin(klines, lastMinData.priceRows);
      if (state.tab === "rt" && lastMinData.priceRows) drawRt(lastMinData.priceRows);   /* 分时图跟随盘中刷新 */
    });
  }

  /* ---------- 数据口径提示条：东财限流降级 / 妙想额度与补采排队（2026-11-16） ---------- */
  function renderDataHint() {
    var el = $("stockDataHint");
    if (!el) return;
    var parts = [];
    if (state.ffdaySina) parts.push("东财限流：资金构成暂缺（新浪兜底仅主力口径）");
    else if (state.ffdayStale) parts.push("资金流为延时数据（上游限流，已回退缓存）");
    if (state.mxNokey) parts.push("未配置妙想 Key：暗盘仅共享库已有数据");
    else if (state.mxBudgetExhausted) {
      parts.push("妙想连续无返回（疑似额度用完）· 已暂停补采，稍后自动重试；缺失 " +
        (state.mxMissing || 0) + " 天已排队");
    } else if (state.mxMissing > 0) {
      parts.push("暗盘补采中：缺失 " + state.mxMissing + " 天（近期日已采，更早日排队自动补齐）");
    }
    if (parts.length) {
      el.textContent = parts.join(" ｜ ");
      el.className = "tag warn";
      el.style.display = "";
    } else {
      el.textContent = "";
      el.className = "tag";
      el.style.display = "none";
    }
  }

  function loadFfDay() {
    var sid = state.secid;
    return fetchJsonRetry("/api/stock/ffday?secid=" + state.secid + "&lmt=250")
      .then(function (d) {
        if (state.secid !== sid) return;    /* 换股竞态守卫 */
        var rows = parseFfDay((d && d.data && d.data.klines) || []);
        state.ffday = rows;
        state.ffdaySina = !!(d && d.src === "sina");
        state.ffdayStale = !!(d && d.stale) && !state.ffdaySina;
        renderDataHint();
        buildDateOptions();
        renderCards();
        if (rows.length) drawFfDay(viewRows().slice(-20));   /* 恒近20交易日（250日仅作锚日候选池） */
        applyQueryEffects();
      });
  }

  /* ---------- 分时图 / 日K 数据加载 ---------- */
  function loadRt() {
    /* 分钟K已随资金流拉过（含成交量/成交额），直接复用；缺失则自行补拉 */
    if (lastMinData && lastMinData.priceRows && lastMinData.priceRows.length) {
      drawRt(lastMinData.priceRows);
      return Promise.resolve();
    }
    return fetchJsonRetry("/api/kline?symbol=" + secidToSymbol(state.secid) + "&scale=1&datalen=260")
      .then(function (rows) { drawRt(Array.isArray(rows) ? rows : []); });
  }

  function loadDk() {
    /* 主图用新浪日K；换手率新浪没有，并行拉东财日K f61 按日期对齐补进 tooltip（失败静默）。
       多拉 10 根做 MA10 预热，只展示近 20 个交易日（MA5/MA10 在前段仍完整） */
    var sid = state.secid;
    return Promise.all([
      fetchJsonRetry("/api/kline?symbol=" + secidToSymbol(state.secid) + "&scale=240&datalen=40"),
      fetchJsonRetry("/api/stock/klineturnover?secid=" + state.secid + "&lmt=40")
        .catch(function () { return null; })
    ]).then(function (rs) {
      if (state.secid !== sid) return;       /* 换股竞态守卫 */
      var rows = Array.isArray(rs[0]) ? rs[0] : [];
      var turn = null;
      if (rs[1] && rs[1].ok && Array.isArray(rs[1].data)) {
        turn = {};
        rs[1].data.forEach(function (r) {
          if (r && r.date) turn[r.date] = r.turnover;
        });
      }
      drawDk(rows, turn, 20);
    });
  }

  function loadLhb() {
    var sid = state.secid;
    return fetchJsonRetry("/api/stock/lhb?code=" + state.code + "&lmt=60")
      .then(function (d) {
        if (state.secid !== sid) return;      /* 换股竞态守卫 */
        var list = (d && d.result && d.result.data) || [];
        /* 只保留近一年：标题与内容口径一致 */
        var since = new Date();
        since.setDate(since.getDate() - 365);
        var sinceStr = since.getFullYear() + "-" + ("0" + (since.getMonth() + 1)).slice(-2) +
                       "-" + ("0" + since.getDate()).slice(-2);
        var rows = list.filter(function (r) {
          return String(r.TRADE_DATE || "").slice(0, 10) >= sinceStr;
        }).map(function (r) {
          return {
            date: String(r.TRADE_DATE || "").slice(0, 10),
            reason: r.EXPLANATION, chg: Number(r.CHANGE_RATE),
            buy: Number(r.BILLBOARD_BUY_AMT) / 1e8,
            sell: Number(r.BILLBOARD_SELL_AMT) / 1e8,
            net: Number(r.BILLBOARD_NET_AMT) / 1e8,
            explain: r.EXPLAIN
          };
        });
        renderLhb(rows);
      });
  }

  /* ---------- 竞价额：服务端 9:20–9:25 自采（终值+历史+过程拍），本地文件直读 ---------- */
  function amtCn(v) {
    if (v == null || isNaN(Number(v))) return "--";
    return Number(v) >= 1e8 ? (Number(v) / 1e8).toFixed(2) + " 亿"
                            : Math.round(Number(v) / 1e4) + " 万";
  }

  /* 竞价预览图：9:20–9:25 匹配额爬升曲线（SVG 手绘，无依赖；无真实数据时渲染示例形态占位） */
  function auctionPreviewHtml() {
    var ticks = (state.auction && state.auction.ok && state.auction.todayTicks) || [];
    var pts = [];
    ticks.forEach(function (t) {
      if (t && t.length >= 2 && isFinite(Number(t[1]))) pts.push(Number(t[1]));
    });
    var demo = false;
    if (!pts.length) {                       // 无真实数据：确定性伪随机示例形态
      demo = true;
      var n = 26, seed = 7.13;
      for (var i = 0; i < n; i++) {
        seed = (seed * 9301 + 49297) % 233280;
        pts.push(Math.pow(i / (n - 1), 1.25) * (1 + (seed / 233280 - 0.5) * 0.16) + 0.02);
      }
    }
    var mx = Math.max.apply(null, pts), mn = Math.min.apply(null, pts);
    var W = 300, H = 56, pad = 2, n2 = pts.length;
    var xy = pts.map(function (v, i) {
      var x = n2 > 1 ? pad + i * (W - 2 * pad) / (n2 - 1) : W / 2;
      var y = H - 6 - (v - mn) / ((mx - mn) || 1) * (H - 15);
      return x.toFixed(1) + "," + y.toFixed(1);
    }).join(" ");
    var svg = '<svg class="ap-svg" viewBox="0 0 ' + W + ' ' + H +
      '" preserveAspectRatio="none" aria-hidden="true">' +
      '<polygon class="ap-area" points="' + pad + "," + (H - 2) + " " + xy + " " + (W - pad) + "," + (H - 2) + '"></polygon>' +
      '<polyline class="ap-line" points="' + xy + '"></polyline>' +
      '<text class="ap-lab" x="' + pad + '" y="10">9:20</text>' +
      '<text class="ap-lab" x="' + (W - pad) + '" y="10" text-anchor="end">9:25</text>' +
      '</svg>';
    return '<div class="card auction-preview"><div class="k">竞价预览 · 匹配额爬升' +
      (demo ? '<em class="ap-demo">示例数据</em>' : "") + '</div>' + svg + '</div>';
  }

  function loadAuction() {
    if (!state.secid) return Promise.resolve();
    var sid = state.secid;
    return fetchJsonRetry("/api/stock/auction?secid=" + state.secid, 2)
      .then(function (d) {
        if (state.secid !== sid) return;    /* 换股竞态守卫 */
        state.auction = d;
        renderCards();
      })
      .catch(function () { /* 失败静默 */ });
  }

  function loadAll() {
    /* 同股重入才吞；异股（换股）放行，旧在途响应由各 load* 的 secid 守卫丢弃 */
    if (!state.secid || (state.loading && state.loadSecid === state.secid)) return;
    state.loading = true;
    state.loadSecid = state.secid;
    setTag("加载中…", "tag");
    var sid = state.secid;
    var fails = [];
    function wrap(label, p) {
      return p.catch(function (e) { fails.push(label + "：" + e.message); });
    }
    Promise.all([
      wrap("快照", loadSnapshot()),
      wrap("分钟资金流", loadFfMin()),
      wrap("日度资金流", loadFfDay()),
      wrap("分时图", loadRt()),
      wrap("日K图", loadDk()),
      wrap("龙虎榜", loadLhb())
    ]).then(function () {
      state.loading = false;
      if (state.secid !== sid) return;        /* 换股竞态守卫：旧股收尾不刷 UI */
      if (fails.length) {
        setTag("已载入，" + fails.length + "项失败：" + fails.join("；").slice(0, 90) + "（可点「查询」重试）", "tag err");
      } else if (isTradingTime()) {
        setTag("更新于 " + new Date().toTimeString().slice(0, 8) + "（盘中自动刷新）", "tag ok");
      } else {
        setTag("已载入最新数据", "tag ok");
      }
      /* 历史锚定模式下 applyQueryEffects 已写好「截至 X」提示，避免被上面覆盖 */
      if (isHistorical()) setTag("截至 " + state.queryDate + "（分钟级仅最新交易日）", "tag");
      if (state.tab === "min" && charts.min) charts.min.resize();
      if (state.tab === "day" && charts.day) charts.day.resize();
      loadMxDark();       /* 妙想暗盘：异步补卡，失败静默（服务端 60s 缓存，盘中到期即重采当日） */
      loadChips();        /* 主力透视：筹码分布/成本估算，失败静默（服务端缓存300s） */
      loadAuction();      /* 竞价额：9:25 自采终值+历史，失败静默（本地文件直读） */
      loadStockChanges(); /* 今日异动：按股过滤全市场 feed，失败静默 */
      fetch("/api/auction/watch?secid=" + state.secid).catch(function () {});   /* 查询即纳入每日竞价采集 */
    });
  }

  /* 盘中 20 秒刷新快照与分钟资金流（贴近实时，服务端缓存10s）；竞价/暗盘随拍跟随，筹码 300s。
     连续失败在状态条明示——服务重启/断网时页面不再无声冻结。 */
  var lastChipTick = 0, rtFails = 0;
  setInterval(function () {
    if (document.visibilityState === "hidden") return;   /* 后台标签停轮询（与其他模块约定一致） */
    if (!state.secid || state.loading || !isTradingTime()) return;
    var jobs = [loadSnapshot(), loadFfMin()];
    loadAuction();    /* 竞价：盘中跟随（9:20–9:26 过程拍流式入库，9:26 终值后自动填充卡片） */
    loadStockChanges(); /* 今日异动：跟随全市场 feed 刷新（服务端 20s 缓存） */
    if (!isHistorical()) loadMxDark();   /* 暗盘：未锚历史日时跟随刷新（服务端盘中分钟级重采） */
    var now = Date.now();
    if (now - lastChipTick > 300000) { lastChipTick = now; loadChips(); }
    Promise.all(jobs.map(function (p) {
      return p.then(function () { return 1; }).catch(function () { return 0; });
    })).then(function (rs) {
      if (isHistorical()) return;
      var bad = rs.filter(function (x) { return !x; }).length;
      if (bad) {
        rtFails++;
        if (rtFails >= 2) setTag("自动刷新失败 ×" + rtFails + "（服务/网络异常，重试中）", "tag err");
      } else {
        rtFails = 0;
        setTag("更新于 " + new Date().toTimeString().slice(0, 8) + "（盘中自动刷新）", "tag ok");
      }
    });
  }, 20000);

  on(window, "resize", function () {
    if (charts.min) charts.min.resize();
    if (charts.day) charts.day.resize();
    if (charts.rt) charts.rt.resize();
    if (charts.dk) charts.dk.resize();
  });

  /* ---------- 初始化 ---------- */
  applyTab();
  try {
    var last = JSON.parse(localStorage.getItem("stock_last") || "null");
    if (last && last.secid && /^[01]\.[0-9]{6}$/.test(last.secid)) {
      state.secid = last.secid; state.code = last.code; state.name = last.name || last.code;
      var inp = $("stockInput");
      if (inp) inp.value = state.code + " " + state.name;
      var nt = $("stockNameTag");
      if (nt) { nt.style.display = ""; nt.textContent = state.name + "（" + state.code + "）"; }
      loadAll();
    }
  } catch (e) {}
})();
