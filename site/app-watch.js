/* 自选股（part7） · 涨停信息池（part8）
   - 自选股：本机 localStorage（stock_watch_v1），行情走 /api/stock/quotes 批量快照（服务端缓存 20s）；
   - 涨停信息池：东财涨停池 /api/stock/ztpool（连板梯队 + 明细表；非交易日自动回退最近交易日）；
   - 梯队芯片/表格行可「＋自选」「查询」；查询跳转个股暗盘资金（part4）。 */
(function () {
  "use strict";
  var LS_KEY = "stock_watch_v1";
  var REFRESH_MS = 60000;
  var VIEW_WATCH = "part7";
  var VIEW_ZT = "part8";

  function $(id) { return document.getElementById(id); }
  function fmt(v, n) { return (v == null || isNaN(Number(v))) ? "--" : Number(v).toFixed(n == null ? 2 : n); }
  function sign(v, n) { return (v == null || isNaN(Number(v))) ? "--" : (v > 0 ? "+" : "") + Number(v).toFixed(n == null ? 2 : n); }
  function updn(v) { return v > 0 ? "up" : (v < 0 ? "down" : ""); }
  function secidOf(code) { var f = String(code).charAt(0); return (f === "6" || f === "9") ? "1." + code : "0." + code; }
  function hhmm(x) { var s = String(x == null ? "" : x); while (s.length > 0 && s.length < 6) s = "0" + s; return s.length >= 5 ? s.slice(0, 2) + ":" + s.slice(2, 4) : "--"; }
  function esc(s) { return String(s == null ? "" : s).replace(/"/g, "&quot;").replace(/</g, "&lt;"); }

  /* ---------- 自选股存储（localStorage） ---------- */
  function loadWatch() {
    try { var a = JSON.parse(localStorage.getItem(LS_KEY)); return Array.isArray(a) ? a : null; }
    catch (e) { return null; }
  }
  var watch = loadWatch();
  if (!watch) watch = [{ code: "002242", name: "九阳股份" }, { code: "300413", name: "" }, { code: "600825", name: "" }];   // 首次默认：暗盘已跟踪的三只
  function saveWatch() { try { localStorage.setItem(LS_KEY, JSON.stringify(watch)); } catch (e) {} }
  function hasWatch(code) { return watch.some(function (w) { return w.code === String(code); }); }
  function addWatch(code, name) {
    code = String(code);
    if (!/^[0-9]{6}$/.test(code) || hasWatch(code)) return false;
    watch.push({ code: code, name: name || "" });
    saveWatch();
    return true;
  }
  function delWatch(code) {
    watch = watch.filter(function (w) { return w.code !== String(code); });
    saveWatch();
  }

  /* ---------- 跳转个股查询（复用 app-stock 的 goStock + 切到 part4 视图） ---------- */
  function jumpStock(code, name) {
    if (window.__goStock) window.__goStock(code, name);
    var a = document.querySelector('.side-item[data-view="part4"]');
    if (a) a.click();
  }

  function setWatchTag(txt, cls) { var t = $("watchTag"); if (t) { t.textContent = txt; t.className = "tag " + (cls || ""); } }
  function setZtTag(txt, cls) { var t = $("ztTag"); if (t) { t.textContent = txt; t.className = "tag " + (cls || ""); } }

  /* ---------- 自选股表 ---------- */
  function renderWatch(rows) {
    var tb = $("watchTable");
    if (!tb) return;
    var byCode = {};
    (rows || []).forEach(function (r) { byCode[r.c] = r; });
    var html = "<thead><tr><th>代码</th><th>名称</th><th class='num'>现价</th><th class='num'>涨跌幅</th>" +
      "<th class='num'>主力(亿)</th><th class='num'>主力占比</th><th>操作</th></tr></thead><tbody>";
    if (!watch.length) html += "<tr><td colspan='7' class='empty-row'>自选股为空：在下方案「＋自选」添加，或输入代码添加</td></tr>";
    watch.forEach(function (w) {
      var q = byCode[w.code] || {};
      if (q.n && !w.name) { w.name = q.n; saveWatch(); }
      var nm = w.name || "--";
      html += "<tr data-code='" + w.code + "' data-n='" + esc(nm) + "'>" +
        "<td class='code'>" + w.code + "</td><td>" + nm + "</td>" +
        "<td class='num'>" + fmt(q.p, 2) + "</td>" +
        "<td class='num " + updn(q.pct) + "'>" + sign(q.pct, 2) + "%</td>" +
        "<td class='num " + updn(q.mainYi) + "'>" + sign(q.mainYi, 2) + "</td>" +
        "<td class='num'>" + fmt(q.mainPct, 2) + "%</td>" +
        "<td><a class='w-act' data-act='go' data-code='" + w.code + "' data-n='" + esc(nm) + "'>查询</a>" +
        " · <a class='w-act' data-act='del' data-code='" + w.code + "'>移除</a></td></tr>";
    });
    tb.innerHTML = html + "</tbody>";
  }

  function refreshQuotes() {
    if (!watch.length) { renderWatch([]); setWatchTag("自选股为空", "ok"); return; }
    var secids = watch.map(function (w) { return secidOf(w.code); }).join(",");
    setWatchTag("加载中…", "");
    fetch("/api/stock/quotes?secids=" + secids, { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        renderWatch((d && d.rows) || []);
        var drows = (d && d.rows) || [];
        var noMain = drows.length && drows.every(function (r) { return r.mainYi == null; });
        if (d && d.src === "empty") {
          setWatchTag("行情源暂不可用（东财/新浪/腾讯均限流），稍后自动重试", "err");
        } else if (d && d.src === "stale") {
          setWatchTag("行情源暂不可用 · 显示 " + (d.asOf || "--") + " 缓存快照", "warn");
        } else if ((d && d.src === "sina") || noMain) {
          setWatchTag("更新于 " + new Date().toTimeString().slice(0, 5) + " · 行情新浪兜底，主力资金流暂不可用", "warn");
        } else {
          setWatchTag("更新于 " + new Date().toTimeString().slice(0, 5), "ok");
        }
      })
      .catch(function () { setWatchTag("行情加载失败", "err"); });
  }

  /* ---------- 连板天梯 + 涨停池明细（筛选 / 晋级对比 / 板块·题材统计） ---------- */
  function typeCls(t) {
    return t === "一字板" ? "t-yz" : t === "T字板" ? "t-tz" :
           t === "回封板" ? "t-hf" : t === "烂板" ? "t-lb" :
           t === "厂字板" ? "t-cz" : t === "尾盘板" ? "t-wb" : "";
  }
  var ZT_TYPES = ["一字板", "T字板", "回封板", "烂板", "厂字板", "尾盘板", "早盘板", "换手板"];
  var ztAll = [];            // 当前日全池（筛选/统计的数据源）
  var ztData = null;        // 最近一次 ztpool 响应
  var ztFilters = { lbc: 0, type: "", hy: "", region: "", conc: "" };
  var ztGroupMode = "hy";   // 分组统计：hy=板块 conc=题材概念
  var ztSbFold = true;      // 首板组折叠：默认只显示晋级2板，未晋级收起
  var ztConcRefetch = 0;    // 题材后台补齐后的自动重取计时器
  var ztLeadRefetch = 0;    // 板块龙头标签后台补齐后的自动重取计时器

  function ztFiltered() {
    return ztAll.filter(function (r) {
      var lv = r.lbc || 1;
      if (ztFilters.lbc && (ztFilters.lbc === 1 ? lv !== 1 : lv < ztFilters.lbc)) return false;  // 首板(1)=只留 1 板；≥N 板=下界
      if (ztFilters.type && r.ztType !== ztFilters.type) return false;
      if (ztFilters.hy && (r.hy || "") !== ztFilters.hy) return false;
      if (ztFilters.region && (r.region || "") !== ztFilters.region) return false;
      if (ztFilters.conc && !(r.conc || []).some(function (c) { return c === ztFilters.conc; })) return false;
      return true;
    });
  }

  function renderZt(d) {
    ztData = d;
    ztAll = (d && d.zt) || [];
    setZtTag((d && d.date || "") + " · 涨停 " + ztAll.length +
      (d && d.dt != null ? " · 跌停 " + d.dt : "") +
      (d && d.zb != null ? " · 炸板 " + d.zb : "") +
      (d && d.fallback ? " · 回退最近交易日" : "") +
      (d && d.histDone === false ? " · 90天统计后台补齐中" : "") +
      (d && d.concPending ? " · 题材补齐中" : ""), "ok");
    renderZtLadder();
    renderZtGroup();
    renderZtFilters();
    renderZtTable();
    sfxBuild();
    if (sfxOn) sfxRender();
    if (d && d.concPending && !ztConcRefetch) {           // 题材后台补齐后自动重取一次
      ztConcRefetch = setTimeout(function () {
        ztConcRefetch = 0;
        if (secOn(VIEW_ZT)) refreshZt();
      }, 15000);
    }
    if (d && d.leadPending && !ztLeadRefetch) {           // 板块龙头标签后台补齐后自动重取一次
      ztLeadRefetch = setTimeout(function () {
        ztLeadRefetch = 0;
        if (secOn(VIEW_ZT)) refreshZt();
      }, 20000);
    }
  }

  function pctCell(pct) {
    if (pct == null) return "<em class='flat'>停牌</em>";
    var cls = pct > 0 ? "up" : pct < 0 ? "down" : "flat";
    return "<em class='" + cls + "'>" + (pct > 0 ? "+" : "") + pct.toFixed(2) + "%</em>";
  }
  function leadTags(m) {
    var tip = m.hy ? " title='" + esc(m.hy) + " 板块内" : " title='";
    return (m.lead ? "<i class='zt-cmp-lead'" + tip + "领涨第" + m.lead + "'>领涨龙" + m.lead + "</i>" : "") +
           (m.pop ? "<i class='zt-cmp-pop'" + tip + "人气第" + m.pop + "'>人气龙" + m.pop + "</i>" : "");
  }
  function cmpRows(members) {
    return members.map(function (m) {
      var subParts = [];
      if (m.hy) subParts.push(m.hy);
      var cc = m.conc || [];
      if (cc.length) subParts.push(cc.slice(0, 2).join("、") + (cc.length > 2 ? " +" + (cc.length - 2) : ""));
      var sub = subParts.length ? "<span class='zt-cmp-sub'>" + esc(subParts.join(" · ")) + "</span>" : "";
      var tag = m.adv ? "" : (m.tag === "炸板" ? "<i class='zt-cmp-tag zb'>炸板</i>" : "");
      return "<div class='zt-cmp-row'>" +
        "<span class='c-prev'>" + leadTags(m) + "<b data-act='go' data-code='" + m.c + "' data-n='" + esc(m.n) + "'>" + esc(m.n) + "</b>" +
        tag + sub + pctCell(m.pct) + "</span>" +
        "<span class='c-next" + (m.adv ? " on" : "") + "'>" +
        (m.adv ? leadTags(m) + "<b data-act='go' data-code='" + m.c + "' data-n='" + esc(m.n) + "'>" + esc(m.n) + "</b>" + sub + pctCell(m.pct) : "") +
        "</span></div>";
    }).join("");
  }

  function renderZtLadder() {
    var ladder = $("ztLadder");
    if (!ladder) return;
    var lad = ztData && ztData.ladder;
    if (lad && lad.length) {                 // 今昨对比（对齐站内表格风格）：昨日N板 → 今日N+1板
      var h = "";
      lad.forEach(function (g) {
        h += "<div class='zt-cmp-group'><div class='zt-cmp-head'>" +
          "<span class='h-prev'>昨日" + (g.n >= 2 ? g.n + "板" : "首板") + "(" + g.prevCount + ")</span>" +
          "<span class='h-next" + (g.promCount ? " has" : "") + "'>今日" + (g.n + 1) + "板(" + g.promCount + ")</span></div>";
        if (g.n === 1) {                     // 首板家数多：默认只显示晋级2板，未晋级折叠
          var adv = g.members.filter(function (m) { return m.adv; });
          var rest = g.members.filter(function (m) { return !m.adv; });
          h += cmpRows(adv);
          h += "<div class='zt-cmp-folded'" + (ztSbFold ? " hidden" : "") + ">" + cmpRows(rest) + "</div>";
          h += "<div class='zt-cmp-toggle' data-sbfold='1'>" +
            (ztSbFold ? "展开未晋级 " + rest.length + " 家 ▸" : "收起 ▴") + "</div>";
        } else {
          h += cmpRows(g.members);
        }
        h += "</div>";
      });
      ladder.innerHTML = "<div class='zt-cmp'>" + h + "</div>";
      return;
    }
    var lv = {};
    ztAll.forEach(function (r) { var k = r.lbc || 1; (lv[k] = lv[k] || []).push(r); });
    var keys = Object.keys(lv).map(Number).sort(function (a, b) { return b - a; });
    var html = "";
    keys.forEach(function (k) {
      var arr = lv[k];
      html += "<div class='zt-lv'><span class='zt-lv-tag'>" + (k >= 2 ? k + " 板" : "首板") + " · " + arr.length + "家</span>";
      arr.forEach(function (r) {
        html += "<span class='zt-chip" + (k >= 2 ? " hot" : "") + "'" + (r.prevIn ? " data-prom='1'" : "") +
          " data-act='go' data-code='" + r.c + "' data-n='" + esc(r.n) +
          "' title='" + esc(r.hy || "") + " · " + r.c + " " + fmt(r.p, 2) +
          (r.prevIn ? " · 较前日晋级" : "") + "'>" + esc(r.n) + (r.prevIn ? "↑" : "") + "</span>";
      });
      html += "</div>";
    });
    if (ladder) ladder.innerHTML = html || "<span class='muted'>暂无涨停数据</span>";
  }

  function renderZtGroup() {
    var el = $("ztGroup");
    if (!el) return;
    if (!ztAll.length) { el.innerHTML = ""; return; }
    var map = {};
    if (ztGroupMode === "hy") {
      ztAll.forEach(function (r) { if (r.hy) (map[r.hy] = map[r.hy] || []).push(r); });
    } else {
      ztAll.forEach(function (r) {
        (r.conc || []).forEach(function (cn) { (map[cn] = map[cn] || []).push(r); });
      });
    }
    var keys = Object.keys(map)
      .map(function (k) { return [k, map[k].length]; })
      .sort(function (a, b) { return b[1] - a[1]; })
      .slice(0, ztGroupMode === "hy" ? 12 : 14);
    var h = "<div class='zt-group-tabs'><a data-gmode='hy'" + (ztGroupMode === "hy" ? " class='on'" : "") + ">按板块</a>" +
      "<a data-gmode='conc'" + (ztGroupMode === "conc" ? " class='on'" : "") + ">按题材概念</a>" +
      (ztGroupMode === "conc" && ztData && ztData.concPending ? "<span class='tag warn'>题材数据后台补齐中，稍后自动刷新</span>" : "") +
      "</div>";
    if (!keys.length) {
      h += "<div class='muted'>" + (ztGroupMode === "hy" ? "暂无板块数据" : "题材数据后台补齐中（首次加载需逐票抓取，稍后自动刷新）") + "</div>";
    }
    var max = keys.length ? keys[0][1] : 1;
    keys.forEach(function (pair) {
      var name = pair[0], arr = map[pair[0]];
      var tops = arr.slice().sort(function (a, b) { return (b.lbc || 1) - (a.lbc || 1); }).slice(0, 8);
      h += "<div class='zt-group-row' data-gname='" + esc(name) + "' title='点击按" + (ztGroupMode === "hy" ? "板块" : "题材") + "筛选明细表'>" +
        "<span class='zt-gname'>" + esc(name) + "</span><span class='zt-gcnt'>" + arr.length + " 家</span>" +
        "<span class='zt-gbar'><i style='width:" + Math.max(6, Math.round(pair[1] / max * 100)) + "%'></i></span>" +
        "<span class='zt-gchips'>" + tops.map(function (r) {
          return "<b class='zt-gchip' data-code='" + r.c + "' data-n='" + esc(r.n) + "'>" + esc(r.n) +
            (r.lbc >= 2 ? "<i>" + r.lbc + "板</i>" : "") + "</b>";
        }).join("") + (arr.length > 8 ? "<s>+" + (arr.length - 8) + "</s>" : "") + "</span></div>";
    });
    el.innerHTML = h;
  }

  function uniqVals(arr) { var s = {}; arr.forEach(function (x) { if (x) s[x] = 1; }); return Object.keys(s).sort(); }

  function renderZtFilters() {
    var el = $("ztFilters");
    if (!el) return;
    var hy = uniqVals(ztAll.map(function (r) { return r.hy; }));
    var regions = uniqVals(ztAll.map(function (r) { return r.region; }));
    var concSet = {};
    ztAll.forEach(function (r) { (r.conc || []).forEach(function (c) { concSet[c] = 1; }); });
    var concs = Object.keys(concSet).sort();
    var sel = { hy: ztFilters.hy, region: ztFilters.region, conc: ztFilters.conc };
    /* 新数据里已不存在的筛选值直接失效，避免空表困惑 */
    if (sel.hy && hy.indexOf(sel.hy) < 0) ztFilters.hy = "";
    if (sel.region && regions.indexOf(sel.region) < 0) ztFilters.region = "";
    if (sel.conc && concs.indexOf(sel.conc) < 0) ztFilters.conc = "";
    var opt = function (v, label, cur) {
      return "<option value='" + esc(String(v)) + "'" + (String(cur) === String(v) ? " selected" : "") + ">" + esc(label) + "</option>";
    };
    var h = "<label class='zt-fl'>连板" +
      "<select data-f='lbc'>" +
      opt(0, "全部", ztFilters.lbc) + opt(1, "首板", ztFilters.lbc) + opt(2, "≥2板", ztFilters.lbc) +
      opt(3, "≥3板", ztFilters.lbc) + opt(4, "≥4板", ztFilters.lbc) + "</select></label>" +
      "<label class='zt-fl'>类型" +
      "<select data-f='type'>" + opt("", "全部", ztFilters.type) +
      ZT_TYPES.map(function (t) { return opt(t, t, ztFilters.type); }).join("") + "</select></label>" +
      "<label class='zt-fl'>板块" +
      "<select data-f='hy'>" + opt("", "全部", ztFilters.hy) +
      hy.map(function (v) { return opt(v, v, ztFilters.hy); }).join("") + "</select></label>" +
      "<label class='zt-fl'>地区" +
      "<select data-f='region'>" + opt("", "全部", ztFilters.region) +
      (regions.length ? regions.map(function (v) { return opt(v, v, ztFilters.region); }).join("") :
        "<option value=''>暂无地区数据</option>") + "</select></label>" +
      "<label class='zt-fl'>题材" +
      "<select data-f='conc'>" + opt("", "全部", ztFilters.conc) +
      (concs.length ? concs.map(function (v) { return opt(v, v, ztFilters.conc); }).join("") :
        "<option value=''>后台补齐中</option>") + "</select></label>" +
      "<a class='zt-freset' data-freset='1'>重置</a>";
    el.innerHTML = h;
  }

  function renderZtTable() {
    var tb = $("ztTable");
    if (!tb) return;
    var filtered = ztFiltered();
    var sorted = filtered.slice().sort(function (a, b) { return ((b.lbc || 1) - (a.lbc || 1)) || ((b.fund || 0) - (a.fund || 0)); });
    var h = "<thead><tr><th class='num'>板</th><th>几天几板</th><th>涨停类型</th><th>名称</th><th>代码</th><th class='num'>现价</th>" +
      "<th class='num'>涨跌幅</th><th class='num'>换手率</th><th class='num'>明盘(亿)</th><th class='num'>暗盘(亿)</th>" +
      "<th class='num'>封单(亿)</th><th class='num'>首封</th><th class='num'>末封</th><th class='num'>炸板</th><th class='num'>90天板</th>" +
      "<th>板块</th><th>地区</th><th>操作</th></tr></thead><tbody>";
    if (!sorted.length) h += "<tr><td colspan='18' class='empty-row'>无符合条件的涨停记录</td></tr>";
    sorted.slice(0, 150).forEach(function (r) {
      h += "<tr>" +
        "<td class='num'><b>" + (r.lbc >= 2 ? r.lbc : 1) + (r.prevIn ? " <i class='zt-prom'>晋级</i>" : "") + "</b></td>" +
        "<td>" + (r.days && r.ct ? r.days + "天" + r.ct + "板" : "--") + "</td>" +
        "<td><span class='zt-type " + typeCls(r.ztType) + "'>" + esc(r.ztType || "--") + "</span></td>" +
        "<td>" + esc(r.n) + "</td><td class='code'>" + r.c + "</td>" +
        "<td class='num'>" + fmt(r.p, 2) + "</td>" +
        "<td class='num " + updn(r.pct) + "'>" + sign(r.pct, 2) + "%</td>" +
        "<td class='num'>" + fmt(r.hs, 2) + "%</td>" +
        "<td class='num " + updn(r.main) + "'>" + sign(r.main, 2) + "</td>" +
        "<td class='num " + updn(r.dark) + "'>" + sign(r.dark, 3) + "</td>" +
        "<td class='num'>" + fmt(r.fund != null ? r.fund / 1e8 : null, 2) + "</td>" +
        "<td class='num'>" + hhmm(r.fbt) + "</td>" +
        "<td class='num'>" + hhmm(r.lbt) + "</td>" +
        "<td class='num'>" + (r.zbc || 0) + "</td>" +
        "<td class='num'>" + (r.cnt90 != null ? (r.cnt90 > 1 ? "<b>" + r.cnt90 + "</b>" : r.cnt90) : "--") + "</td>" +
        "<td>" + esc(r.hy || "--") + "</td>" +
        "<td>" + esc(r.region || "--") + "</td>" +
        "<td><a class='w-act' data-act='add' data-code='" + r.c + "' data-n='" + esc(r.n) + "'>" + (hasWatch(r.c) ? "已自选" : "＋自选") + "</a>" +
        " · <a class='w-act' data-act='go' data-code='" + r.c + "' data-n='" + esc(r.n) + "'>查询</a></td></tr>";
    });
    if (tb) tb.innerHTML = h + "</tbody>";
  }

  /* ---------- 盯盘题材浮层卡（右下角弹窗 · 6s 自动轮换 · 参考 VIBE TRADING 异动卡） ---------- */
  var sfxIdx = 0, sfxTimer = 0, sfxThemes = [], sfxOn = false;
  var sfxMkt = {}, sfxLinkQ = "", sfxLinkRows = null;   // 题材全市场数据缓存 / 联动速查状态
  try { sfxOn = localStorage.getItem("zt_sfx_on") === "1"; } catch (e) {}
  function sfxSave() { try { localStorage.setItem("zt_sfx_on", sfxOn ? "1" : "0"); } catch (e) {} }
  function sfxBoard(code) {                             // 弹性标的涨跌幅档位标签
    var c = String(code), f = c.charAt(0);
    if (f === "8" || f === "4" || c.indexOf("92") === 0) return "30cm";
    if (c.indexOf("688") === 0 || c.indexOf("301") === 0) return "20cm";
    return "10cm";
  }
  function sfxTemp() {                                     // 市场温度计：交投分（0-150）+ 温度带
    if (!ztData || !ztAll.length) return "";
    var dtN = ztData.dt == null ? 0 : ztData.dt;
    var zbN = ztData.zb == null ? 0 : ztData.zb;
    var totPrev = 0, totProm = 0, lad = ztData.ladder || [];
    lad.forEach(function (g) { totPrev += g.prevCount || 0; totProm += g.promCount || 0; });
    var rate = totPrev ? totProm / totPrev : 0.28;
    var score = Math.round(Math.max(0, Math.min(150,
      52 + ztAll.length * 0.75 - dtN * 1.3 - zbN * 0.35 + rate * 60)));
    var lab = score < 40 ? "冰点" : score < 70 ? "偏冷" : score < 100 ? "中性" : score < 120 ? "偏热" : "过热";
    var cls = score < 70 ? "down" : score < 100 ? "" : "up";
    return "<div class='sfx-temp'><span class='sfx-tlab'>市场温度</span><b class='" + cls + "'>" + score +
      "</b>分 · <span class='" + cls + "'>" + lab + "</span><span class='sfx-tsep'>|</span>" +
      "涨停 <b>" + ztAll.length + "</b> / 跌停 <b>" + dtN + "</b> / 炸板 <b>" + zbN +
      "</b> · 晋级 <b>" + Math.round(rate * 100) + "%</b></div>";
  }
  function sfxMktChips(rows) {                              // 联动票 chips 行
    if (!rows.length) return "<span class='sfx-dim'>未找到匹配</span>";
    return "<div class='sfx-lab2'>联动票 · 全市场 " + rows.length + " 只 · 按涨幅排序</div>" +
      "<div class='sfx-chips'>" + rows.map(function (x) {
        return "<span class='sfx-chip' data-code='" + x.c + "' data-n='" + esc(x.n) + "'>" + esc(x.n) +
          "<i class='" + (x.pct == null ? "" : x.pct > 0 ? "up" : x.pct < 0 ? "down" : "") + "'>" +
          (x.pct == null ? "--" : sign(x.pct, 2) + "%") + "</i></span>";
      }).join("") + "</div>";
  }
  function sfxMktRow(name) {                                 // 全市场口径行：命中缓存直接渲染，未命中显加载中
    var rec = sfxMkt[name];
    if (!rec || !rec.total) return "<i class='sfx-dim'>全市场口径加载中…</i>";
    var l = rec.leader;
    return "全市场 <b>" + rec.total + "</b> 只 · 上涨 <b class='up'>" + rec.up + "</b> 只 · 平均 <b class='" +
      (rec.avg > 0 ? "up" : rec.avg < 0 ? "down" : "") + "'>" + sign(rec.avg, 2) + "%</b> · 成交 <b>" + rec.amount +
      " 亿</b>" +
      (l ? "<span class='sfx-tsep'>|</span> 领涨 <b class='sfx-stock' data-code='" + l.c + "' data-n='" + esc(l.n) +
        "'>" + esc(l.n) + "</b><b class='" + (l.pct > 0 ? "up" : "down") + "'>" + sign(l.pct, 2) + "%</b>" : "");
  }
  function sfxFetchMkt(name) {                               // 切换题材时懒取全市场数据（90s 缓存），到达后原地更新
    var rec = sfxMkt[name];
    if (rec && Date.now() - rec.t < 90000) return;
    fetch("/api/market/theme?names=" + encodeURIComponent(name), { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        var base = (d && d.ok && d.themes && d.themes[0]) || null;
        if (!base || !base.total) return;
        sfxMkt[name] = { t: Date.now(), total: base.total, up: base.up, avg: base.avg,
                         amount: base.amount, leader: base.leader };
        var el = $("ztSfx"), cur = el && el.querySelector(".sfx-name");
        var row = cur && cur.textContent === name ? el.querySelector("#sfxMktRow") : null;
        if (row) row.innerHTML = sfxMktRow(name);
      }).catch(function () {});
  }
  function sfxLink(q) {                                      // 联动票速查：关键词 → 全市场匹配 + 实时涨幅
    q = String(q || "").trim();
    if (!q) { sfxLinkQ = ""; sfxLinkRows = null; var b0 = $("sfxLkRes"); if (b0) b0.innerHTML = ""; return; }
    sfxLinkQ = q; sfxLinkRows = null;
    var box = $("sfxLkRes");
    if (box) box.innerHTML = "<span class='sfx-dim'>查询中…</span>";
    fetch("/api/market/linkage?q=" + encodeURIComponent(q), { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        var rows = (d && d.ok && d.rows) ? d.rows : [];
        sfxLinkRows = rows;
        var el = $("ztSfx");
        if (!el || el.style.display === "none") return;
        var cur = el.querySelector("#sfxLkRes");
        if (cur) cur.innerHTML = sfxMktChips(rows);
      })
      .catch(function () { sfxLinkRows = null; var b = $("sfxLkRes"); if (b) b.innerHTML = "<span class='sfx-dim'>查询失败</span>"; });
  }
  function sfxLinkHtml() {                                  // 联动速查输入行 + 结果行（轮换重渲染后恢复已提交的查询）
    var h = "<div class='sfx-lk'><input id='sfxLk' maxlength='12' placeholder='联动速查：输入名称/关键词，回车查询' value='" +
      esc(sfxLinkQ) + "' /></div><div class='sfx-lkres' id='sfxLkRes'>" +
      (sfxLinkRows ? sfxMktChips(sfxLinkRows) : "") + "</div>";
    return h;
  }
  function sfxBuild() {                                 // 由当前涨停池聚合题材榜单
    var map = {};
    ztAll.forEach(function (r) {
      var ks = (r.conc && r.conc.length) ? r.conc : (r.hy ? [r.hy] : []);
      ks.forEach(function (k) { (map[k] = map[k] || []).push(r); });
    });
    sfxThemes = Object.keys(map).map(function (k) {
      var arr = map[k];
      var avg = arr.reduce(function (s, r) { return s + (r.pct || 0); }, 0) / arr.length;
      var maxLbc = arr.reduce(function (m, r) { return Math.max(m, r.lbc || 1); }, 1);
      var mainSum = arr.reduce(function (s, r) { return s + (r.main || 0); }, 0);
      var lead = arr.slice().sort(function (a, b) { return (b.pct || 0) - (a.pct || 0); })[0];
      return { name: k, n: arr.length, avg: avg, maxLbc: maxLbc, main: mainSum, lead: lead };
    }).filter(function (t) { return t.n >= 2 && t.lead; })
      .sort(function (a, b) { return b.n - a.n || b.avg - a.avg; }).slice(0, 12);
    if (sfxIdx >= sfxThemes.length) sfxIdx = 0;
  }
  function sfxRender() {
    var el = $("ztSfx");
    if (!el) return;
    if (!sfxOn || !sfxThemes.length) { el.style.display = "none"; return; }
    var t = sfxThemes[sfxIdx];
    var flex = ((ztData && ztData.failed) || []).filter(function (f) {
      var ks = (f.conc && f.conc.length) ? f.conc : (f.hy ? [f.hy] : []);
      return ks.indexOf(t.name) >= 0;
    }).slice(0, 6);
    var h = "<div class='sfx-hd'><span class='sfx-kicker'>题材异动 · 弹性套利机会</span>" +
      "<a class='sfx-close' data-sfx='close'>关闭</a></div>" +
      sfxTemp() +
      "<div class='sfx-name'>" + esc(t.name) + "</div>" +
      "<div class='sfx-sum'>板内涨停 <b>" + t.n + "</b> 家 · 平均 <b class='" + (t.avg > 0 ? "up" : "down") + "'>" +
      (t.avg > 0 ? "+" : "") + t.avg.toFixed(2) + "%</b> · 最高 <b>" + t.maxLbc + "</b> 板 · 主力合计 <b class='" +
      (t.main > 0 ? "up" : "down") + "'>" + (t.main > 0 ? "+" : "") + t.main.toFixed(2) + " 亿</b></div>" +
      "<div class='sfx-mkt' id='sfxMktRow'>" + sfxMktRow(t.name) + "</div>" +
      "<div class='sfx-lead'><span class='sfx-lab'>领涨股</span><b class='sfx-stock' data-code='" + t.lead.c +
      "' data-n='" + esc(t.lead.n) + "'>" + esc(t.lead.n) + "</b><b class='up'>" + sign(t.lead.pct, 2) +
      "%</b><span class='sfx-px'>现价 " + fmt(t.lead.p, 2) + "</span></div>" +
      "<div class='sfx-lab2'>弹性标的（昨日涨停 · 今日未封板）</div><div class='sfx-chips'>" +
      (flex.length ? flex.map(function (f) {
        // 弹性标的展示「今日实时涨幅」(pctNow)，取不到才回退昨收 pct；颜色按今日涨跌
        var pv = f.pctNow != null ? f.pctNow : f.pct;
        var cls = pv == null ? "" : (pv > 0 ? "up" : pv < 0 ? "down" : "");
        var tag = f.pctNow != null ? "今" : "昨";
        return "<span class='sfx-chip' data-code='" + f.c + "' data-n='" + esc(f.n) + "' title='" + f.tag +
          " · 前日 " + (f.lbc >= 2 ? f.lbc + " 板" : "首板") + "'>" + esc(f.n) +
          "<i class='" + cls + "'>" + tag + sfxBoard(f.c) + " " +
          (pv != null ? (pv > 0 ? "+" : "") + pv.toFixed(1) + "%" : "--") + "</i></span>";
      }).join("") : "<span class='sfx-none'>该题材暂无未封板弹性标的</span>") + "</div>" +
      sfxLinkHtml() +
      "<div class='sfx-cycle'><span>" + (sfxIdx + 1) + " / " + sfxThemes.length + "</span>" +
      "<a data-sfx='prev' title='上一个题材'>‹</a><a data-sfx='next' title='下一个题材'>›</a></div>";
    el.style.display = "block";
    el.innerHTML = h;
    sfxFetchMkt(t.name);
  }
  function sfxStart() {
    if (sfxTimer) clearInterval(sfxTimer);
    sfxTimer = setInterval(function () {
      if (!sfxOn || !sfxThemes.length || !secOn(VIEW_ZT) || document.visibilityState === "hidden") return;
      sfxIdx = (sfxIdx + 1) % sfxThemes.length;
      sfxRender();
    }, 6000);
  }

  function refreshZt() {
    setZtTag("加载中…", "");
    /* u=用户ID（暗盘补采记账）+ w=自选码（服务端只给自选∩缺失补采，额度治理） */
    var wq = watch.filter(function (w) { return w.code; }).map(function (w) { return w.code; }).join(",");
    fetch("/api/stock/ztpool?u=" + encodeURIComponent(window.MXUID || "") +
          "&w=" + encodeURIComponent(wq), { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) { if (d && d.ok) renderZt(d); else setZtTag("涨停池暂无数据", "warn"); })
      .catch(function () { setZtTag("涨停池加载失败", "err"); });
  }

  /* ---------- 事件（自选股与涨停信息池两个板块共用一套委托） ---------- */
  function bind(id) {
    var wrap = $(id);
    if (!wrap) return;
    wrap.addEventListener("click", function (e) {
      var t = e.target;
      if (!t || !t.closest) return;
      var act = t.closest("[data-act]");
      if (act) {
        var a = act.getAttribute("data-act"), code = act.getAttribute("data-code"), n = act.getAttribute("data-n");
        if (a === "go") { jumpStock(code, n); return; }
        if (a === "add") { if (addWatch(code, n)) { refreshQuotes(); refreshZt(); } return; }
        if (a === "del") { delWatch(code); refreshQuotes(); return; }
        return;
      }
      /* 涨停池：题材芯片点击 → 跳个股；首板组折叠切换；分组行点击 → 按组筛选明细表 */
      if (id === VIEW_ZT) {
        var sfxBtn = t.closest("[data-sfx]");
        if (sfxBtn) {
          var sa = sfxBtn.getAttribute("data-sfx");
          if (sa === "close") { sfxOn = false; sfxSave(); sfxRender(); }
          else if (sa === "prev") { sfxIdx = (sfxIdx - 1 + sfxThemes.length) % Math.max(1, sfxThemes.length); sfxRender(); }
          else { sfxIdx = (sfxIdx + 1) % Math.max(1, sfxThemes.length); sfxRender(); }
          return;
        }
        var sfxSt = t.closest(".sfx-stock,.sfx-chip");
        if (sfxSt) { jumpStock(sfxSt.getAttribute("data-code"), sfxSt.getAttribute("data-n")); return; }
        var tg = t.closest(".zt-cmp-toggle");
        if (tg) { ztSbFold = !ztSbFold; renderZtLadder(); return; }
        var gc = t.closest(".zt-gchip");
        if (gc) { jumpStock(gc.getAttribute("data-code"), gc.getAttribute("data-n")); return; }
        var gt = t.closest("[data-gmode]");
        if (gt) {
          ztGroupMode = gt.getAttribute("data-gmode");
          ztFilters.hy = ""; ztFilters.conc = "";          // 切换口径时清空组筛选
          renderZtGroup(); renderZtFilters(); renderZtTable();
          return;
        }
        var fr = t.closest("[data-freset]");
        if (fr) {
          ztFilters = { lbc: 0, type: "", hy: "", region: "", conc: "" };
          renderZtFilters(); renderZtTable();
          return;
        }
        var gr = t.closest(".zt-group-row");
        if (gr) {
          ztFilters[ztGroupMode] = gr.getAttribute("data-gname");
          renderZtFilters(); renderZtTable();
          return;
        }
      }
      /* 自选股行点击 → 查询 */
      var tr = t.closest("#watchTable tr[data-code]");
      if (tr) { jumpStock(tr.getAttribute("data-code"), tr.getAttribute("data-n")); return; }
    });
    /* 涨停池筛选器：select 变更即过滤明细表；联动速查输入框：回车查询 */
    if (id === VIEW_ZT) {
      wrap.addEventListener("change", function (e) {
        var s = e.target && e.target.closest ? e.target.closest("select[data-f]") : null;
        if (!s) return;
        var k = s.getAttribute("data-f");
        ztFilters[k] = s.value === "" ? (k === "lbc" ? 0 : "") : (k === "lbc" ? Number(s.value) : s.value);
        renderZtTable();
      });
      wrap.addEventListener("keydown", function (e) {
        if (e.target && e.target.id === "sfxLk" && e.key === "Enter") {
          sfxLink(e.target.value);
          e.target.blur();
        }
      });
    }
  }
  /* ---------- 联想下拉（与个股页搜索框同款交互：代码/名称均可搜，点选即加） ---------- */
  var sugTimer = null, sugRows = [], sugIdx = -1;

  function parseSuggestW(d) {
    var table = d && d.QuotationCodeTable && d.QuotationCodeTable.Data || [];
    var out = [];
    table.forEach(function (x) {
      var qid = x.QuoteID || "";
      if (!/^[01]\.[0-9]{6}$/.test(qid)) return;          // 只留沪深A股/基金口径
      out.push({ code: x.Code, name: x.Name, mkt: /^1\./.test(qid) ? "沪" : "深" });
    });
    return out.slice(0, 8);
  }

  function hideSug() {
    var b = $("watchSug");
    if (b) { b.style.display = "none"; b.innerHTML = ""; }
    sugRows = []; sugIdx = -1;
  }

  function renderSug(rows) {
    sugRows = rows; sugIdx = -1;
    var b = $("watchSug");
    if (!b) return;
    if (!rows.length) { hideSug(); return; }
    var html = "";
    rows.forEach(function (r, i) {
      var inW = hasWatch(r.code);
      html += '<div class="sug-item' + (inW ? " dis" : "") + '" data-i="' + i + '">' +
        '<span class="code">' + r.code + '</span><span>' + esc(r.name) + '</span>' +
        '<span class="mkt">' + r.mkt + (inW ? " · 已在自选" : "") + '</span></div>';
    });
    b.innerHTML = html;
    b.style.display = "block";
  }

  function markSug() {
    var b = $("watchSug");
    if (!b) return;
    b.querySelectorAll(".sug-item").forEach(function (el, i) {
      el.className = "sug-item" + (i === sugIdx ? " on" : "");
    });
  }

  function sugPick(i) {
    var r = sugRows[Number(i)];
    if (r) addFromRow(r);
  }

  function addFromRow(r) {
    var inp = $("watchInput");
    if (hasWatch(r.code)) { setWatchTag(r.name + "（" + r.code + "）已在自选", "warn"); hideSug(); return; }
    if (addWatch(r.code, r.name)) {
      if (inp) inp.value = "";
      hideSug();
      refreshQuotes();
    } else setWatchTag("该股已在自选", "warn");
  }

  function addFromInput() {
    var inp = $("watchInput");
    if (!inp) return;
    var code = (inp.value || "").trim();
    if (!/^[0-9]{6}$/.test(code)) { setWatchTag("输入6位代码，或从联想中点选", "err"); return; }
    if (hasWatch(code)) { setWatchTag("该股已在自选", "warn"); return; }
    fetch("/api/stock/search?q=" + encodeURIComponent(code), { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        var name = "";
        parseSuggestW(d).forEach(function (x) { if (x.code === code) name = x.name; });
        if (addWatch(code, name)) { inp.value = ""; hideSug(); refreshQuotes(); }
        else setWatchTag("该股已在自选", "warn");
      })
      .catch(function () {
        /* 搜索失败也允许加，名称由行情快照回填 */
        if (addWatch(code, "")) { inp.value = ""; refreshQuotes(); }
        else setWatchTag("该股已在自选", "warn");
      });
  }

  /* ---------- 加载时机：两个板块各自按需刷新 ---------- */
  function secOn(id) { var s = $(id); return !!(s && s.classList.contains("on")); }
  var prevHook = window.__onViewShown;
  window.__onViewShown = function (id) {
    if (typeof prevHook === "function") prevHook(id);
    if (id === VIEW_WATCH) refreshQuotes();
    if (id === VIEW_ZT) refreshZt();
  };
  bind(VIEW_WATCH);
  bind(VIEW_ZT);
  var addBtn = $("watchAdd");
  if (addBtn) addBtn.addEventListener("click", addFromInput);
  var inp = $("watchInput");
  if (inp) {
    inp.addEventListener("input", function () {
      var q = this.value.trim();
      if (sugTimer) clearTimeout(sugTimer);
      if (!q) { hideSug(); return; }
      sugTimer = setTimeout(function () {
        fetch("/api/stock/search?q=" + encodeURIComponent(q), { cache: "no-store" })
          .then(function (r) { return r.json(); })
          .then(function (d) { renderSug(parseSuggestW(d)); })
          .catch(function () { hideSug(); });
      }, 250);
    });
    inp.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        if (!sugRows.length) return;
        e.preventDefault();
        sugIdx = e.key === "ArrowDown"
          ? (sugIdx + 1) % sugRows.length
          : (sugIdx - 1 + sugRows.length) % sugRows.length;
        markSug();
        return;
      }
      if (e.key === "Enter") {
        e.preventDefault();
        if (sugIdx >= 0 && sugRows[sugIdx]) { addFromRow(sugRows[sugIdx]); return; }
        var q = this.value.trim();
        if (/^[0-9]{6}$/.test(q)) { addFromInput(); return; }
        if (sugRows.length) { addFromRow(sugRows[0]); }
        else { setWatchTag("未找到匹配个股，试试6位代码", "err"); }
      }
      if (e.key === "Escape") hideSug();
    });
  }
  document.addEventListener("click", function (e) {
    var b = $("watchSug");
    if (b && b.style.display === "block" && !b.contains(e.target) && e.target !== inp) hideSug();
  });
  var sugBoxEl = $("watchSug");
  if (sugBoxEl) sugBoxEl.addEventListener("click", function (e) {
    var item = e.target && e.target.closest ? e.target.closest(".sug-item") : null;
    if (!item) return;
    sugPick(item.getAttribute("data-i"));
  });
  setInterval(function () {
    if (document.visibilityState === "hidden") return;
    if (secOn(VIEW_WATCH)) refreshQuotes();
    if (secOn(VIEW_ZT)) refreshZt();
  }, REFRESH_MS);

  /* ---------- 盯盘题材浮层：开关 + 轮询启动 ---------- */
  var sfxTog = $("ztSfxToggle");
  if (sfxTog) {
    sfxTog.textContent = "题材浮层 " + (sfxOn ? "开" : "关");
    sfxTog.addEventListener("click", function () {
      sfxOn = !sfxOn;
      sfxSave();
      sfxTog.textContent = "题材浮层 " + (sfxOn ? "开" : "关");
      if (sfxOn) { sfxBuild(); sfxIdx = 0; sfxRender(); } else sfxRender();
    });
  }
  sfxStart();

  /* ---------- 妙想 Key 设置弹层（众包额度） ---------- */
  var mxModal = $("mxKeyModal");
  function mxStateRefresh() {
    fetch("/api/user/mxstate?u=" + encodeURIComponent(window.MXUID || ""), { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!(d && d.ok)) return;
        var st = $("mxKeyState");
        if (st) st.textContent = (d.hasKey ? "✓ 已填写个人 Key" : "未填写 · 只读模式") +
          "｜今日全站调用 " + d.todayCalls + " 次（每 key 日限 " + d.budget + "）" +
          "｜共享库 " + d.storeStocks + " 只 · 贡献者 " + d.users + " 位" + (d.adminKey ? " + 站点Key" : "");
        var b = $("mxBudgetTxt");
        if (b) b.textContent = d.budget;
      }).catch(function () {});
  }
  var mxBtn = $("mxKeyBtn");
  if (mxBtn) mxBtn.addEventListener("click", function () {
    mxModal.style.display = "block";
    mxStateRefresh();
  });
  var mxClose = $("mxKeyClose");
  if (mxClose) mxClose.addEventListener("click", function () { mxModal.style.display = "none"; });
  if (mxModal) mxModal.addEventListener("click", function (e) {
    if (e.target === mxModal) mxModal.style.display = "none";
  });
  var mxSave = $("mxKeySave");
  if (mxSave) mxSave.addEventListener("click", function () {
    var k = ($("mxKeyInput").value || "").trim();
    var st = $("mxKeyState");
    if (!/^em_[A-Za-z0-9_-]{16,90}$/.test(k)) { st.textContent = "key 格式不合法（应为 em_ 开头）"; return; }
    mxSave.disabled = true;
    st.textContent = "保存中…";
    fetch("/api/user/mxkey", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ uid: window.MXUID || "", key: k, name: ($("mxKeyName").value || "").trim() }) })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        mxSave.disabled = false;
        st.textContent = d.ok ? (d.hint || "已保存") : (d.error || "保存失败");
        if (d.ok) { $("mxKeyInput").value = ""; mxStateRefresh(); }
      })
      .catch(function () { mxSave.disabled = false; st.textContent = "网络错误，稍后再试"; });
  });
})();
