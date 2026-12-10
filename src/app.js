/* 无限画布 —— 前端（原生 JS，无依赖）
   功能：图片/视频/音频/便签/生成节点、连线、@ 引用、框选、缩放、撤销、自动存盘 */
(() => {
  'use strict';

  const $ = (s, r = document) => r.querySelector(s);
  /* Agent 面板里的 WorkBuddy 智能体虚拟模型 id。放最前面定义：
     面板初始化（paintChatModel）会比下方 agentModels 定义更早跑到，
     常量放下面会触发 TDZ，整段脚本从那一行起全崩。 */
  const WB_CHAT_ID = '__workbuddy__';
  /* WorkBuddy 虚拟项实际走的文本线路 id（即时聊天，不进队列）。 */
  const WB_CHAT_MODEL_ID = 'a_wb_chat';
  /* 点在这些外壳上时，画布不要开始框选 / 平移 */
  const inChrome = t => !!(t && t.closest &&
    t.closest('.bar,.zoomer,.statusbar,.rail,.dock,.topbar,.foot,.tipcard,.lib,.drawer,.chat,.pipnote,.agentball'));
  const canvas = $('#canvas');
  const world = $('#world');
  const marqueeEl = $('#marquee');
  const emptyEl = $('#empty');
  const dropEl = $('#drop');
  const picker = $('#picker');

  const view = { x: 80, y: 90, k: 1 };
  const state = { nodes: [], edges: [], sel: new Set(), selEdge: null, tool: 'select', space: false,
                  loaded: false, cut: false };
  /* loaded：画板成功载入过没有。没载入成功就不许回写，
     否则一次「载入失败 + 切走页面」就能把整块画板写成空白。
     cut：用户主动把节点全删了（这时候允许存空画板）。*/
  const dom = new Map();
  const edgeEls = new Map();

  /* ============================================================ 当前画板
     一块画板一个文件，服务端放在 data/boards/<id>.json。
     地址栏 ?b=<id> 优先，其次记住上次用的那块。 */
  const BOARD_KEY = 'canvas.board';
  let boardId = new URLSearchParams(location.search).get('b') || '';
  if (!boardId) { try { boardId = localStorage.getItem(BOARD_KEY) || ''; } catch (_) {} }
  const boardQuery = () => (boardId ? '?b=' + encodeURIComponent(boardId) : '');
  function setBoardId(id) {
    boardId = id || '';
    try { if (boardId) localStorage.setItem(BOARD_KEY, boardId); } catch (_) {}
  }

  const NS = 'http://www.w3.org/2000/svg';
  const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
  const fmtSize = b => !b ? '' : b >= 1048576 ? (b / 1048576).toFixed(1) + ' MB' : Math.round(b / 1024) + ' KB';
  const uid = (p = 'n') => p + Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
  const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  /* 视频模型：跟图片一样，从「模型 → 视频生成」里已启用的线路自动生成。
     以前这里写死成 H3 Fast / H3 2K / H3 高速 三条，用户自己在设置里加的线路
     （明明显示「已接通」）在节点下拉里根本选不到 —— 这就是「视频节点不能自主选模型」的根因。
     option 的 value 是「线路id|模型名」，两条线路挂同名模型也不会互相盖掉。
     空值 = 跟随「模型」里设成默认的那一条。 */
  const vidKey = (prov, model) => (prov ? prov + '|' : '') + (model || '');
  const vidSplit = k => {
    const i = String(k || '').indexOf('|');
    return i < 0 ? { prov: '', model: String(k || '') }
                 : { prov: k.slice(0, i), model: k.slice(i + 1) };
  };
  let VID_MODELS = [{ key: '', prov: '', model: '', label: '模型默认',
                      title: '用「模型 → 视频生成」里设成默认的那一条' }];
  const vidOptHtml = () => VID_MODELS.map(m =>
    `<option value="${esc(m.key)}" data-prov="${esc(m.prov)}" data-model="${esc(m.model)}"` +
    ` title="${esc(m.title || m.label)}">${esc(m.label)}</option>`).join('');
  /* 图片模型：跟着「模型 → 图片生成」里已启用的那条自动生成，空值 = 跟随模型默认。
     以前写死过一份列表，新加的接口不会出现在节点下拉里（只显示 4 个），
     现在改成从 /api/providers 同步，加接口不用改代码。见 syncImgModels()。 */
  const IMG_LABEL = {
    'Qwen/Qwen-Image-2.1': 'Qwen-Image-2.1 · 魔搭免费',
    'cogview-3-flash': 'CogView-3-Flash · 免费',
    'cogview-4': 'CogView-4'
  };
  /* 免费版：不提供 WorkBuddy 派单，图片模型下拉里也不出现这一项。
     代码块本身留着（后端接口已封），只是不再暴露给用户。 */
  const KL_FREE = true;
  /* WorkBuddy 不是一条接口线路，是「把活派给对话里的智能体」；
     单独占一项，节点派单后下拉就显示它，而不是含糊的「模型默认」。 */
  const IMG_WB = KL_FREE ? null : { id: 'workbuddy', label: 'WorkBuddy · 画布派单',
                   title: '派给对话里的 WorkBuddy 取单出图（按积分计费）' };
  let IMG_MODELS = [{ id: '', label: '模型默认' }].concat(KL_FREE ? [] : [IMG_WB]);
  const imgOptHtml = () => IMG_MODELS.map(m =>
    `<option value="${esc(m.id)}" title="${esc(m.title || m.label)}">${esc(m.label)}</option>`).join('');

  function syncImgModels(items) {
    const list = [{ id: '', label: '模型默认', title: '用「模型」里设成默认的那一条' }]
      .concat(KL_FREE ? [] : [IMG_WB]);
    (items || []).forEach(it => {
      if (it.kind !== 'image' || it.enabled === false) return;
      const ms = (it.models && it.models.length ? it.models : (it.model ? [it.model] : []));
      ms.forEach(m => {
        m = String(m || '').trim();
        if (!m || list.some(x => x.id === m)) return;
        const label = IMG_LABEL[m] || (ms.length === 1 ? (it.name || m) : m);
        list.push({ id: m, label: label, title: (it.name || '') + ' · ' + m });
      });
    });
    IMG_MODELS = list;
    /* 已经画在画布上的图片节点：就地换掉选项，并保留节点上真正的选择
       （接口被停用/删除时，那个模型名已经不存在，退回「模型默认」） */
    (state.nodes || []).forEach(n => {
      if (n.type !== 'genimg') return;
      const sel = n.el && n.el.querySelector('select[data-f="imgModel"]');
      if (!sel) return;
      sel.innerHTML = imgOptHtml();
      if (n.imgModel && !Array.prototype.some.call(sel.options, o => o.value === n.imgModel)) n.imgModel = '';
      sel.value = n.imgModel || '';
    });
  }
  function syncVideoModels(items, defaults) {
    const list = [{ key: '', prov: '', model: '', label: '模型默认',
                    title: '用「模型 → 视频生成」里设成默认的那一条' }];
    (items || []).forEach(it => {
      if (it.kind !== 'video' || it.enabled === false) return;
      const ms = (it.models && it.models.length ? it.models : (it.model ? [it.model] : []));
      const name = it.name || it.vendor || '视频线路';
      const host = String(it.base || '').replace(/^https?:\/\//i, '').split('/')[0];
      ms.forEach(m => {
        m = String(m || '').trim();
        if (!m) return;
        const key = vidKey(it.id, m);
        if (list.some(x => x.key === key)) return;
        list.push({ key: key, prov: it.id, model: m, name: name, host: host,
                    modes: ((it.cfg && it.cfg.modes) || null),
                    onlyText: !!(it.cfg && it.cfg.modes && it.cfg.modes.indexOf('ref') < 0
                                 && it.cfg.modes.indexOf('first') < 0),
                    bad: it.needs_key !== false && it.has_key === false });
      });
    });
    /* 名字和模型都一样的两条（常见于 .env 里那套老配置 + 设置里又加了一遍）：
       对用户来说就是同一个东西，只留默认那条，别在下拉里出现两个一模一样的。 */
    const defProv = (defaults && defaults.video) || '';
    const seenNM = new Map();
    const drop = new Set();
    for (let i = 1; i < list.length; i++) {
      const m = list[i];
      const k2 = m.name + '\u0000' + m.model;
      if (!seenNM.has(k2)) { seenNM.set(k2, i); continue; }
      const j = seenNM.get(k2);
      if (m.prov === defProv) { drop.add(j); seenNM.set(k2, i); }   /* 留默认那条 */
      else drop.add(i);
    }
    if (drop.size) {
      const kept = [];
      for (let i = 0; i < list.length; i++) if (!drop.has(i)) kept.push(list[i]);
      list.length = 0;
      kept.forEach(x => list.push(x));
    }
    /* 同名模型挂在多条不同名线路上：带上线路名区分（名字跟模型一样就退用域名） */
    const cnt = {};
    list.forEach(m => { if (m.model) cnt[m.model] = (cnt[m.model] || 0) + 1; });
    const taken = new Set();
    list.forEach(m => {
      if (!m.model) return;
      let lb = m.model;
      if (cnt[m.model] > 1) {
        const tail = (m.name && m.name !== m.model) ? m.name : m.host;
        if (tail) lb += ' · ' + tail;
      }
      let uniq = lb, i = 2;
      while (taken.has(uniq)) uniq = lb + ' #' + (i++);
      taken.add(uniq);
      m.label = uniq + (m.bad ? ' · 未填 Key' : '') + (m.onlyText ? ' · 仅文生' : '');
      m.title = (m.name || '') + ' · ' + m.model + (m.host ? '（' + m.host + '）' : '') +
        (m.onlyText ? ' · 这条分组只支持文生视频，参考图/首帧发不过去' : '');
    });
    VID_MODELS = list;

    /* 已经画在画布上的视频节点：就地换选项，并保留节点上真正的选择
       （线路被删掉/改名时那个值已经不存在，退回「模型默认」，别显示错的东西） */
    let dirty = false;
    (state.nodes || []).forEach(n => {
      if (n.type !== 'gen') return;
      const sel = n.el && n.el.querySelector('select[data-f="model"]');
      if (!sel) return;
      sel.innerHTML = vidOptHtml();
      let k = vidKey(n.prov || '', n.model || '');
      let hit = Array.prototype.some.call(sel.options, o => o.value === k);
      /* 老画板只存了模型名、没记是哪个线路：认回来，别静悄悄退回默认把选择冲掉。
         同名模型挂在多条线路上时优先认默认那条，跟以前「都走默认线路」的行为一致。 */
      if (!hit && n.model) {
        const cands = VID_MODELS.filter(m => m.model === n.model);
        const pick = cands.find(m => m.prov === defProv) || cands[0];
        if (pick) { n.prov = pick.prov; k = pick.key; hit = true; dirty = true; }
      }
      if (!hit && (n.prov || n.model)) {
        /* 一条视频线路都没读到（providers 拉失败 / 全被停用）时先不要清：
           拿空列表去冲节点上已经存好的值，比显示不准更糟。 */
        if (VID_MODELS.some(m => m.model)) { n.prov = ''; n.model = ''; dirty = true; }
      }
      sel.value = hit ? k : '';
      sel.title = sel.selectedOptions[0] ? sel.selectedOptions[0].textContent : '';
      /* 线路能力可能刚被探测/学习更新：模式条也要跟着锁/解锁 */
      try { syncFrame(n); } catch (_) {}
    });
    /* 归位结果要落盘：只在内存里改，用户下次打开还是老样子 */
    if (dirty) scheduleSave();
  }

  /* 视频模型下拉的绑定：值是「线路id|模型名」，一处改同时落到 n.prov 和 n.model。
     开局那次 providers 还没拉回来，选项只有「模型默认」——
     这时候只把下拉摆到能对上的那一项，绝不去动节点上存的值，
     否则一刷新页面就把用户选的模型冲掉了。 */
  function bindVidModel(cbar, n) {
    const s = cbar.querySelector('select[data-f="model"][data-pair]');
    if (!s) return;
    const k = vidKey(n.prov || '', n.model || '');
    s.value = Array.prototype.some.call(s.options, o => o.value === k) ? k : '';
    s.title = s.selectedOptions[0] ? s.selectedOptions[0].textContent : '';
    s.addEventListener('change', () => {
      const o = s.selectedOptions[0];
      n.prov = o ? (o.dataset.prov || '') : '';
      n.model = o ? (o.dataset.model || '') : '';
      s.title = o ? o.textContent : '';
      syncResOptions(n);      /* H3 只有 768P：换成 H3 就把 1080P 收掉 */
      syncCost(n);
      /* 换到「仅文生」的线路时，参考图/首帧按钮要当场锁掉；换回来再解锁 */
      syncFrame(n);
      commit(); scheduleSave();
    });
  }

  /* 图片模型单价：只做展示，真正花多少钱由接口那边的模型决定。
     字符串 = 固定说明；对象 = 按画质档计价 + 参考图加价（豆比特 token01）。 */
  const IMG_PRICE = {
    'Qwen/Qwen-Image-2.1': '免费·每天约 250 张',
    'cogview-3-flash': '免费',
    'cogview-4': '¥0.06/张',
    /* 豆比特分组 5.1 折：1k/1.5k ¥0.153，2k ¥0.306；输入图 ¥0.0102/张 */
    'Doubao-Seedream-5.0-pro': { '1K': 0.153, '1.5K': 0.153, '2K': 0.306, ref: 0.0102 },
    'doubao-seedream-4-0-250828': { '1K': 0.153, '1.5K': 0.153, '2K': 0.306, ref: 0.0102 }
  };
  /* 返回 {text,title}；text 直接塞底栏，title 是悬停明细。 */
  function imgPriceOf(mid, n) {
    const p = IMG_PRICE[mid];
    if (p == null) return null;
    if (typeof p === 'string') {
      return { text: p, title: mid + '：' + p + '（模型里改可以换）' };
    }
    const q = String((n && n.quality) || '1K').toUpperCase();
    const unit = p[q] != null ? p[q] : p['1K'];
    if (unit == null) return null;
    const refs = (n && n.refs) ? n.refs.length : 0;
    const add = p.ref ? (p.ref * refs) : 0;
    const total = unit + add;
    const detail = mid + ' · ' + q + ' ¥' + unit.toFixed(3) + '/张' +
      (refs ? (' + ' + refs + ' 张参考图 × ¥' + p.ref.toFixed(4) + ' = ¥' + total.toFixed(3)) : '') +
      '（渠道报价，实际以接口账单为准）';
    return { text: '¥' + total.toFixed(3) + '/张', title: detail };
  }
  /* 视频单价（元/秒）：照抄豆比特（token01.net）页面上各分组的实际报价，
     别再从 api/pricing 里自己换算 —— 那里的数是「倍率前」的底价，乘完分组倍率才是钱。
       MiniMax-H3       分组 tk01-qy     倍率 ×0.18 → 768p ¥0.09 ｜ 2k 该分组不支持
       MiniMax-H3-Fast  分组 default_we  倍率 ×0.1  → 768p ¥0.04 ｜ 1080p ¥0.06 ｜ 480p/1440p 不支持
     两家可用画质不一样，所以画质下拉必须跟着模型走（见 resListOf）。 */
  const VID_RATE = {
    'MiniMax-H3':      { '768P': 0.09 },
    'MiniMax-H3-Fast': { '768P': 0.04, '1080P': 0.06 },
    /* MiniMax-H3-30s：豆比特 tk01-ax 分组（倍率 ×1），页面「按分组定价」的每秒实付价。
       480p ¥0.0597、768p ¥0.0887、1080p ¥0.222、4k ¥0.297。别再乘倍率。 */
    'MiniMax-H3-30s': { '480P': 0.0597, '768P': 0.0887, '1080P': 0.222, '4K': 0.297 },
    /* Seedance 2.0 fast：用户换到 tk01-ax（×0.22），该分组仅支持 720p，480p 显示不支持。
       文生/图生/视频生同价 ¥8.14/百万 token → 720p ≈0.176 元/秒（480p 仅作参考换算）。 */
    'Doubao-Seedance-2.0-fast': { '480P': 0.088, '720P': 0.176 },
    /* Seedance 2.0 完整版：分组 tk01-ax（×0.36）。文生/图生 ¥16.56/百万（480p、720p）、
       1080p ¥18.36、4K ¥9.36 → 0.18 / 0.36 / 0.90 / 1.80 元/秒。带参考视频另算。 */
    'Doubao-Seedance-2.0': { '480P': 0.18, '720P': 0.36, '1080P': 0.90, '4K': 1.80 },
    /* HappyWan（阿里万相）：token01 tk01-ax 分组（×0.33），页面「每秒」实付价
       480p ¥0.099、720p ¥0.198、1080p ¥0.396；2–45 秒、24fps。 */
    'HappyWan': { '480P': 0.099, '720P': 0.198, '1080P': 0.396 }
  };
  /* 每个模型在该分组里真正支持的画质；表里没有的就是平台不支持，别放出来让人白选 */
  const VID_RES = {
    'MiniMax-H3':      ['768P'],
    'MiniMax-H3-Fast': ['768P', '1080P'],
    /* 30s 线路四档全支持，没有 720P；时长可到 30 秒 */
    'MiniMax-H3-30s': ['480P', '768P', '1080P', '4K'],
    /* 当前 fast 线路（tk01-ax）只放 720p，480p 该分组不支持，别放出来让人白选 */
    'Doubao-Seedance-2.0-fast': ['720P'],
    /* 完整版四档全支持（4–15 秒） */
    'Doubao-Seedance-2.0': ['480P', '720P', '1080P', '4K'],
    /* HappyWan 三档（上游只认 480P/720P/1080P，768P/4K 会被拒） */
    'HappyWan': ['480P', '720P', '1080P']
  };
  /* fast/mini 判据：只认模型名里的 fast / mini，完整版 Doubao-Seedance-2.0 不在此列 */
  const seedLiteOf = m => m.indexOf('fast') >= 0 || m.indexOf('mini') >= 0;
  /* Seedance 系列按 token 计费：按秒价只是官方按标准时长折算的参考值，不是实付 */
  const seedanceOf = m => /seedance/i.test(String(m || ''));
  /* 没选模型、或者是不认识的模型时按 Fast 两档兜底（Fast 是默认线路） */
  const RATE = { '768P': 0.04, '1080P': 0.06 };

  /* 节点上没选模型 = 跟随「模型 → 视频生成」里设成默认的那条，估价要按那条算 */
  function vidModelOf(n) {
    if (n && n.model) return n.model;
    try {
      const d = PROV && PROV.data;
      const it = d && ((d.items || []).find(x => x.id === ((d.defaults || {}).video)));
      if (it) return it.model || (it.models && it.models[0]) || '';
    } catch (e) { /* PROV 还没初始化就先按兜底价 */ }
    return '';
  }
  function vidRateTable(name) {
    const s = String(name || '').trim();
    if (!s) return null;
    if (VID_RATE[s]) return VID_RATE[s];
    const m = s.toLowerCase();
    for (const k in VID_RATE) if (k.toLowerCase() === m) return VID_RATE[k];
    if (m.indexOf('h3-30s') >= 0 || m.indexOf('h330s') >= 0) return VID_RATE['MiniMax-H3-30s'];
    if (m.indexOf('happywan') >= 0) return VID_RATE['HappyWan'];
    if (m.indexOf('h3-fast') >= 0 || m.indexOf('h3fast') >= 0) return VID_RATE['MiniMax-H3-Fast'];
    if (m.indexOf('seedance') >= 0) return seedLiteOf(m)
      ? VID_RATE['Doubao-Seedance-2.0-fast'] : VID_RATE['Doubao-Seedance-2.0'];
    if (m.indexOf('h3') >= 0) return VID_RATE['MiniMax-H3'];
    return null;
  }
  /* 按画质取价：表里没有这一档就取数字最接近的那档（768P → 720P）。
     Seedance 只有 480P/720P，节点上残留的 768P 若不就近回落，
     价格会显示成 undefined，再 toFixed 就直接抛错。 */
  function ratePick(tbl, res) {
    if (!tbl) return null;
    if (tbl[res] != null) return tbl[res];
    const cur = parseInt(String(res || '').replace(/[^\d]/g, ''), 10) || 0;
    let best = null, bd = Infinity;
    for (const k in tbl) {
      const v = parseInt(String(k).replace(/[^\d]/g, ''), 10) || 0;
      const dd = Math.abs(v - cur);
      if (dd < bd) { bd = dd; best = tbl[k]; }
    }
    return best;
  }
  const rateOf = n => {
    const res = (n && n.resolution) || '768P';
    const v = ratePick(vidRateTable(vidModelOf(n)), res);
    if (v != null) return v;
    const w = ratePick(RATE, res);
    return w != null ? w : RATE['768P'];
  };
  /* 这个模型能选哪些画质。认不出来就按 Fast 的两档 */
  function resListOf(n) {
    const s = String((n && n.model) || vidModelOf(n) || '').trim();
    if (s) {
      if (VID_RES[s]) return VID_RES[s];
      const m = s.toLowerCase();
      for (const k in VID_RES) if (k.toLowerCase() === m) return VID_RES[k];
      if (m.indexOf('h3-30s') >= 0 || m.indexOf('h330s') >= 0) return VID_RES['MiniMax-H3-30s'];
      if (m.indexOf('happywan') >= 0) return VID_RES['HappyWan'];
      if (m.indexOf('h3-fast') >= 0 || m.indexOf('h3fast') >= 0) return VID_RES['MiniMax-H3-Fast'];
      if (m.indexOf('seedance') >= 0) return seedLiteOf(m)
        ? VID_RES['Doubao-Seedance-2.0-fast'] : VID_RES['Doubao-Seedance-2.0'];
      if (m.indexOf('h3') >= 0) return VID_RES['MiniMax-H3'];
    }
    return ['768P', '1080P'];
  }
  /* 换模型后重建画质下拉，并把已经存着的非法画质收回来（老节点上的 1080P + H3 会退成 768P） */
  function syncResOptions(n) {
    const sel = n && n.el && $('.cbar select[data-f="resolution"]', n.el);
    if (!sel) return;
    const list = resListOf(n);
    if (sel.options.length !== list.length ||
        Array.prototype.some.call(sel.options, (o, i) => o.value !== list[i])) {
      sel.innerHTML = list.map(v => `<option value="${v}">${v}</option>`).join('');
    }
    if (list.indexOf(n.resolution) < 0) {
      /* 就近回落，不是硬取第一档：Seedance 只有 480P/720P，节点上留着的 768P
         要落到 720P，而不是一路掉到 480P。 */
      const cur = parseInt(String(n.resolution || '').replace(/[^\d]/g, ''), 10) || 0;
      let best = list[0], bd = Infinity;
      for (const r of list) {
        const v = parseInt(String(r).replace(/[^\d]/g, ''), 10) || 0;
        const dd = Math.abs(v - cur);
        if (dd < bd) { bd = dd; best = r; }
      }
      n.resolution = best;
    }
    sel.value = n.resolution;
    sel.title = sel.value + '：' +
      rateOf({ model: n.model, resolution: sel.value }).toFixed(2) + ' 元/秒';
  }
  const RATIOS = ['16:9', '9:16', '1:1', '4:3', '3:4', '21:9'];
  const DUR_MIN = 4, DUR_MAX = 15;
  /* 时长下限按模型走：HappyWan 官方最短 2 秒，其余线路仍 4 秒 */
  const durMinOf = n => {
    const m = String((n && n.model) || vidModelOf(n) || '').toLowerCase().replace(/_/g, '-');
    return m.indexOf('happywan') >= 0 ? 2 : DUR_MIN;
  };
  /* 参考图上限按模型走：HappyWan 官方支持 50 张，其余线路沿用 9 张 */
  const refCapOf = n => {
    const m = String((n && n.model) || vidModelOf(n) || '').toLowerCase().replace(/_/g, '-');
    return m.indexOf('happywan') >= 0 ? 50 : 9;
  };
  /* 参考视频上限：HappyWan 全模态参考支持 10 段，Seedance 2.0 / H3-30s 是 3 段 */
  const vidCapOf = n => {
    const m = String((n && n.model) || vidModelOf(n) || '').toLowerCase().replace(/_/g, '-');
    return m.indexOf('happywan') >= 0 ? 10 : 3;
  };
  /* 这条线路被确认支持哪些模式（providers.json 里的 cfg.modes；没标过 = 全支持）。
     中转站同一个模型换个令牌分组，能力可以完全不同（有的分组只上架了文生视频）：
     后端探测或失败后会把结果写进 cfg.modes，这里据此约束 UI，别等点了生成才报错。 */
  function lineModesOf(n) {
    const ALL = ['text', 'ref', 'first'];
    try {
      const d = PROV && PROV.data;
      if (!d) return ALL;
      const items = d.items || [];
      let it = (n && n.prov) ? items.find(x => x.id === n.prov && x.kind === 'video') : null;
      if (!it) {
        const did = (d.defaults || {}).video;
        it = items.find(x => x.id === did && x.kind === 'video') || null;
      }
      const ms = it && it.cfg && it.cfg.modes;
      return (Array.isArray(ms) && ms.length) ? ms : ALL;
    } catch (e) { return ALL; }
  }
  const canModeOf = (n, k) => lineModesOf(n).indexOf(k) >= 0;
  const onlyTextOf = n => !canModeOf(n, 'ref') && !canModeOf(n, 'first');
  /* 时长上限按模型走：MiniMax-H3-30s 能跑满 30 秒，HappyWan 45 秒，其余线路仍 15 秒。
     节点没指定模型时跟随默认视频线路，跟估价用同一套判据。 */
  const durMaxOf = n => {
    const m = String((n && n.model) || vidModelOf(n) || '').toLowerCase().replace(/_/g, '-');
    if (m.indexOf('minimax-h3-30s') >= 0) return 30;
    if (m.indexOf('happywan') >= 0) return 45;
    return DUR_MAX;
  };
  const TYPENAME = { image: '图片', video: '视频', audio: '音频' };
  /* 生成节点：视频 / 图片 两种，内部类型沿用 gen / genimg */
  const GEN_LABEL = { gen: '视频', genimg: '图片' };
  const isGen = t => t === 'gen' || t === 'genimg';
  /* 拖拽刚结束时不要把它当成一次点击（否则拖完视频会自己播放） */
  let lastDragEnd = 0;
  /* 重连拖拽的临时状态（见「连线右键：重连」） */
  let relink = null;

  /* ============================================================ 界面偏好
     字号 / 连线特效 / 颜色存在 localStorage；接口配置存在服务端 data/settings.json */
  const PREF_KEY = 'canvas.prefs';
  const FX_LIST = [
    { k: 'e', name: '电流', desc: '短线快跑，像通了电' },
    { k: 'c', name: '光带', desc: '长拖尾缓缓划过' },
    { k: 'h', name: '缠绕', desc: '两层反向绕线，最像电流' },
    { k: 's', name: '星火', desc: '细碎光点流过去' },
    { k: 'p', name: '呼吸', desc: '整条线明暗起伏' },
    { k: 'u', name: '涌流', desc: '一股股光被推着走' },
    { k: 'x', name: '双流', desc: '正反两股对冲' },
    { k: 'b', name: '心跳', desc: '两下急闪再歇一歇' },
    { k: 'g', name: '扫描', desc: '宽光带慢慢掠过' },
    { k: 'l', name: '闪电', desc: '电弧绕着线爬，会自己抖', c: '#0284c7' },
    { k: 'v', name: '藤蔓', desc: '绿藤缠线，叶随身动', c: '#3ecf6a' },
    { k: 'n', name: '纯实线', desc: '不流动，只要实线' }
  ];
  const FX_COLORS = ['#5b6bd6', '#22c55e', '#38bdf8', '#f59e0b',
    '#f43f5e', '#a855f7', '#14b8a6', '#94a3b8'];
  /* 界面字号：五档预设 + 无级微调，真实值就是 --fs 的倍率（1.0–2.0） */
  const FS_LEVELS = [
    { k: 's', v: 1.00 }, { k: 'm', v: 1.15 }, { k: 'l', v: 1.30 },
    { k: 'xl', v: 1.50 }, { k: 'xxl', v: 1.80 }
  ];
  const FS_MIN = 1, FS_MAX = 2;
  function normFs(v) {
    const n = typeof v === 'number' ? v : parseFloat(v);
    if (isFinite(n) && n > 0.5) return Math.min(FS_MAX, Math.max(FS_MIN, Math.round(n * 100) / 100));
    const hit = FS_LEVELS.find(x => x.k === v);      /* 兼容旧版存的 's'/'m'/'l'/'xl' */
    return hit ? hit.v : 1.15;
  }

  const PREF = Object.assign({ fs: 1.15, fx: 'e', color: '#5b6bd6', speed: 1, motion: 1, qual: 'auto', grid: 1, labels: 1, mini: 1 }, (() => {
    try { return JSON.parse(localStorage.getItem(PREF_KEY) || '{}') || {}; } catch (_) { return {}; }
  })());
  PREF.fs = normFs(PREF.fs);

  function savePref() {
    try {
      localStorage.setItem(PREF_KEY, JSON.stringify(PREF));
      localStorage.setItem('canvas.fs', String(PREF.fs));   /* 首屏脚本读这个，避免闪一下 */
    } catch (_) {}
  }
  function applyPref() {
    const fs = normFs(PREF.fs);
    document.documentElement.style.setProperty('--fs', String(fs));
    const key = (FS_LEVELS.find(x => Math.abs(x.v - fs) < 0.005) || {}).k;
    if (key) document.documentElement.dataset.fs = key;
    document.documentElement.style.setProperty('--fxc', PREF.color || '#5b6bd6');
    document.documentElement.style.setProperty('--fxsp', String(PREF.speed || 1));
    document.documentElement.classList.toggle('noanim', PREF.motion === 0);
    document.documentElement.classList.toggle('q-low', qualLow());
    document.documentElement.classList.toggle('no-grid', PREF.grid === 0);
    document.documentElement.classList.toggle('no-labels', PREF.labels === 0);
    const mm = document.getElementById('minimap');
    if (mm) mm.classList.toggle('hidden', PREF.mini === 0);
    state.edges.forEach(e => { try { updateEdge(e); } catch (_) {} });
  }

  /* 线条图标（12–14px，跟文字同色，深浅色都能用） */
  const sv = (p, s = 13) => `<svg viewBox="0 0 16 16" width="${s}" height="${s}" fill="none"
    stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">${p}</svg>`;
  const ICO = {
    upload: sv('<path d="M8 10.2V3.2M5.3 5.9 8 3.2l2.7 2.7"/><path d="M3.2 10.6v1.6a1.8 1.8 0 0 0 1.8 1.8h6a1.8 1.8 0 0 0 1.8-1.8v-1.6"/>'),
    image: sv('<rect x="2.5" y="3" width="11" height="10" rx="2"/><circle cx="6" cy="6.4" r="1.1"/><path d="M3.4 11.6 6.6 8.6l2 1.9 1.7-1.5 2.3 2.2"/>'),
    video: sv('<rect x="2.5" y="3.5" width="11" height="9" rx="2"/><path d="M7 6.2v3.6l3-1.8z"/>'),
    audio: sv('<path d="M3 6.5v3M5.6 4.6v6.8M8 3.2v9.6M10.4 5.4v5.2M13 7v2"/>'),
    text: sv('<path d="M3 4h10M3 8h10M3 12h6"/>'),
    script: sv('<path d="M3.6 2.6h6.2L12.6 5.4v8H3.6z"/><path d="M5.6 7.2h5M5.6 9.6h3.4"/>'),
    gen: sv('<path d="M2.8 4.4h10.4v2.6H2.8z"/><path d="M3.8 7v6.4h8.4V7"/><path d="M6.4 9.6h3.2"/>'),
    frame: sv('<path d="M2.8 5.4V3.2h2.4M10.8 3.2h2.4v2.2M13.2 10.6v2.2h-2.4M5.2 12.8H2.8v-2.2"/>'),
    spark: sv('<path d="M8 2.6l1.2 3.2 3.2 1.2-3.2 1.2L8 11.4 6.8 8.2 3.6 7l3.2-1.2z"/><path d="M12.4 11.2l.5 1.3 1.3.5-1.3.5-.5 1.3-.5-1.3-1.3-.5 1.3-.5z"/>'),
    more: sv('<circle cx="3.4" cy="8" r=".9" fill="currentColor" stroke="none"/><circle cx="8" cy="8" r=".9" fill="currentColor" stroke="none"/><circle cx="12.6" cy="8" r=".9" fill="currentColor" stroke="none"/>'),
    search: sv('<circle cx="7.2" cy="7.2" r="3.6"/><path d="M10.2 10.2 13 13"/>', 12),
    copy: sv('<rect x="5.4" y="5.4" width="7.6" height="7.6" rx="1.6"/><path d="M10.6 5.4V4a1.6 1.6 0 0 0-1.6-1.6H4A1.6 1.6 0 0 0 2.4 4v4.9A1.6 1.6 0 0 0 4 10.6h1.4"/>'),
    trash: sv('<path d="M3.6 5h8.8M6.4 5V3.6h3.2V5M5 5l.6 8h4.8l.6-8"/>'),
    open: sv('<path d="M9.4 3.2h3.4v3.4M12.8 3.2 7.4 8.6"/><path d="M12.4 9.8v2.4a1.6 1.6 0 0 1-1.6 1.6H4a1.6 1.6 0 0 1-1.6-1.6V5a1.6 1.6 0 0 1 1.6-1.6h2.4"/>'),
    arrow: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M8 12.4V3.8M4.6 7.2 8 3.8l3.4 3.4"/></svg>',
    sun: sv('<circle cx="8" cy="8" r="2.8"/><path d="M8 1.6v1.6M8 12.8v1.6M2.2 8h1.6M12.2 8h1.6M3.9 3.9l1.1 1.1M11 11l1.1 1.1M12.1 3.9 11 5M5 11l-1.1 1.1"/>'),
    moon: sv('<path d="M12.6 9.6A5 5 0 0 1 6.4 3.4a5 5 0 1 0 6.2 6.2z"/>'),
    save: sv('<path d="M8 2.8v7.4M5 7.4 8 10.4l3-3"/><path d="M2.8 11.4v.6a1.6 1.6 0 0 0 1.6 1.6h7.2a1.6 1.6 0 0 0 1.6-1.6v-.6"/>'),
    folder: sv('<path d="M2.6 4.6a1.4 1.4 0 0 1 1.4-1.4h2l1.4 1.6h4.6a1.4 1.4 0 0 1 1.4 1.4v5.8a1.4 1.4 0 0 1-1.4 1.4H4a1.4 1.4 0 0 1-1.4-1.4z"/>'),
    clock: sv('<circle cx="8" cy="8" r="5.6"/><path d="M8 4.6V8l2.3 1.5"/>'),
    undo: sv('<path d="M4.6 6.4H9a3.1 3.1 0 0 1 0 6.2H6.4"/><path d="M6.6 4.2 4.2 6.4l2.4 2.2"/>'),
    grid: sv('<rect x="2.6" y="2.6" width="4.6" height="4.6" rx="1"/><rect x="8.8" y="2.6" width="4.6" height="4.6" rx="1"/><rect x="2.6" y="8.8" width="4.6" height="4.6" rx="1"/><rect x="8.8" y="8.8" width="4.6" height="4.6" rx="1"/>')
  };

  /* ============================================================ 连线层 */
  const svg = document.createElementNS(NS, 'svg');
  svg.setAttribute('class', 'edges');
  svg.innerHTML = `<defs>
    <marker id="arw" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7"
            orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="#a5b0fb"/></marker>
    <marker id="arwFlow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7"
            orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="#22c55e"/></marker>
    <!-- 柔光：给电弧芯和藤身补一层真实的光晕溢出 -->
    <filter id="fbloom" x="-45%" y="-45%" width="190%" height="190%">
      <feGaussianBlur stdDeviation="2.1" result="b"/>
      <feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge>
    </filter>
    <linearGradient id="gArc" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" style="stop-color:#fff;stop-opacity:.98"/>
      <stop offset=".38" style="stop-color:var(--fxc,#7dd3fc);stop-opacity:1"/>
      <stop offset=".72" style="stop-color:#fff;stop-opacity:.95"/>
      <stop offset="1" style="stop-color:var(--fxc,#7dd3fc);stop-opacity:.9"/>
    </linearGradient>
    <linearGradient id="gVine" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" style="stop-color:var(--fxc,#4ade80);stop-opacity:.55"/>
      <stop offset=".42" style="stop-color:var(--fxc,#4ade80);stop-opacity:1"/>
      <stop offset=".75" style="stop-color:var(--fxc,#4ade80);stop-opacity:.82"/>
      <stop offset="1" style="stop-color:var(--fxc,#4ade80);stop-opacity:.5"/>
    </linearGradient>
    <linearGradient id="gLeaf" x1=".15" y1="0" x2=".7" y2="1">
      <stop offset="0" style="stop-color:var(--fxc,#4ade80);stop-opacity:1"/>
      <stop offset=".55" style="stop-color:var(--fxc,#4ade80);stop-opacity:.74"/>
      <stop offset="1" style="stop-color:var(--fxc,#4ade80);stop-opacity:.95"/>
    </linearGradient>
  </defs>`;
  world.appendChild(svg);

  /* 分组框标题单独一层：挂在 body 上、固定定位，永远不被顶栏或卡片压住 */
  const tagLayer = document.createElement('div');
  tagLayer.className = 'tags';
  document.body.appendChild(tagLayer);

  /* ============================================================ 小地图
     把节点分布和当前视口画进一张缩略图，点一下或拖一下就能定位镜头。
     只画矩形，不复制节点 DOM；节点/视口一变就节流重绘。 */
  const miniCv = $('#miniCv'), miniBox = $('#minimap');
  let miniMap = null, miniTimer = 0, miniDrag = false;

  function miniColor(n) {
    if (n.type === 'frame') return 'rgba(154,154,154,.32)';
    if (n.type === 'gen' || n.type === 'video') return '#B4EC51';
    if (n.type === 'genimg' || n.type === 'image' || n.type === 'audio') return '#15D3EC';
    if (n.type === 'note') return '#F3B31D';
    return 'rgba(242,242,242,.55)';
  }
  function drawMini() {
    if (!miniCv || !miniCv.getContext || !miniBox || miniBox.classList.contains('folded')) return;
    const ctx = miniCv.getContext('2d');
    const W = miniCv.width, H = miniCv.height, pad = 10;
    ctx.clearRect(0, 0, W, H);
    const tl = toWorld(0, 0), br = toWorld(innerWidth, innerHeight);
    let minX = tl.x, minY = tl.y, maxX = br.x, maxY = br.y;
    state.nodes.forEach(n => {
      minX = Math.min(minX, n.x); minY = Math.min(minY, n.y);
      maxX = Math.max(maxX, n.x + n.w); maxY = Math.max(maxY, n.y + n.h);
    });
    const spanX = Math.max(1, maxX - minX), spanY = Math.max(1, maxY - minY);
    const s = Math.min((W - 2 * pad) / spanX, (H - 2 * pad) / spanY);
    const ox = (W - spanX * s) / 2 - minX * s;
    const oy = (H - spanY * s) / 2 - minY * s;
    miniMap = { s, ox, oy };
    const ink = document.documentElement.dataset.theme === 'light' ? '#0B0B0B' : '#F2F2F2';
    state.nodes.slice().sort((a, b) => (a.type === 'frame' ? 0 : 1) - (b.type === 'frame' ? 0 : 1))
      .forEach(n => {
        const x = n.x * s + ox, y = n.y * s + oy;
        const w = Math.max(2, n.w * s), h = Math.max(2, n.h * s);
        ctx.fillStyle = miniColor(n);
        ctx.fillRect(x, y, w, h);
        if (state.sel.has(n.id)) {
          ctx.strokeStyle = ink; ctx.lineWidth = 1;
          ctx.strokeRect(x - .5, y - .5, w + 1, h + 1);
        }
      });
    const vx = tl.x * s + ox, vy = tl.y * s + oy;
    const vw = (br.x - tl.x) * s, vh = (br.y - tl.y) * s;
    ctx.fillStyle = 'rgba(180,236,81,.07)';
    ctx.fillRect(vx, vy, vw, vh);
    ctx.strokeStyle = '#B4EC51'; ctx.lineWidth = 1.4;
    ctx.strokeRect(vx, vy, vw, vh);
  }
  function scheduleMini() {
    if (miniTimer) return;
    miniTimer = setTimeout(() => { miniTimer = 0; drawMini(); }, 160);
  }
  function miniJump(e) {
    if (!miniMap || !miniCv) return;
    const r = miniCv.getBoundingClientRect();
    const wx = (e.clientX - r.left - miniMap.ox) / miniMap.s;
    const wy = (e.clientY - r.top - miniMap.oy) / miniMap.s;
    view.x = innerWidth / 2 - wx * view.k;
    view.y = innerHeight / 2 - wy * view.k;
    applyView(); scheduleSave();
  }
  if (miniCv) {
    miniCv.addEventListener('mousedown', e => {
      e.preventDefault(); e.stopPropagation(); miniDrag = true; miniJump(e);
    });
    window.addEventListener('mousemove', e => { if (miniDrag) miniJump(e); });
    window.addEventListener('mouseup', () => { miniDrag = false; });
  }
  if (miniBox) {
    const mt = $('#mmToggle');
    if (mt) mt.onclick = () => {
      miniBox.classList.toggle('folded');
      mt.textContent = miniBox.classList.contains('folded') ? '▸' : '▾';
      drawMini();
    };
  }

  /* ============================================================ 视图 */
  function applyView() {
    world.style.transform = `translate(${view.x}px,${view.y}px) scale(${view.k})`;
    if (state.nodes.length) state.nodes.forEach(syncTag);
    canvas.style.backgroundSize = `${24 * view.k}px ${24 * view.k}px`;
    canvas.style.backgroundPosition = `${view.x}px ${view.y}px`;
    $('#zVal').textContent = Math.round(view.k * 100) + '%';
    scheduleMini();
    applyLod();
  }
  const toWorld = (sx, sy) => ({ x: (sx - view.x) / view.k, y: (sy - view.y) / view.k });
  function zoomAt(sx, sy, f) {
    const k2 = clamp(view.k * f, 0.08, 4);
    if (k2 === view.k) return;
    const w = toWorld(sx, sy);
    view.k = k2;
    view.x = sx - w.x * k2;
    view.y = sy - w.y * k2;
    applyView(); scheduleSave();
  }
  function centerWorld() {
    const w = toWorld(innerWidth / 2, innerHeight / 2);
    return { x: w.x - 160, y: w.y - 100 };
  }

  /* ============================================================ 历史 */
  let hist = [], hi = -1;
  const serEdge = e => ({ id: e.id, from: e.from, to: e.to, kind: e.kind || 'link' });
  const ser = n => {
    const o = {};
    ['id', 'type', 'x', 'y', 'w', 'h', 'src', 'name', 'size', 'text', 'prompt', 'ph',
      'duration', 'resolution', 'ratio', 'model', 'prov', 'imgModel', 'quality',
      'taskId', 'status', 'error', 'frameRef', 'prio', 'srcAt', 'candPick',
      'genMode', 'startedAt', 'elapsed', 'qa', 'segments', 'slots',
      'core', 'style', 'scene_time', 'dialogue_type', 'dialogueType',
      'lint', 'needs_review', 'dur_cap', 'extras', 'rebuild_err', 'postprocess_err',
      'beat', 'axis', 'screen_direction', 'transition',
      'assetType', 'assetLabel', 'wbJob'].forEach(k => {
      if (n[k] !== undefined && n[k] !== null && n[k] !== '') o[k] = n[k];
    });
    if (n.refs && n.refs.length) o.refs = n.refs.map(r => ({ id: r.id, name: r.name, type: r.type }));
    // 分镜结构要跟着节点一起存，否则刷新后「一键生成」就接不上了
    if (n.shot && typeof n.shot === 'object') o.shot = n.shot;
    if (n.splitIds && n.splitIds.length) o.splitIds = n.splitIds.slice();
    // 多候选版本（关键镜出好几版）也要存，不然刷新后版本条就没了
    if (n.cands && n.cands.length) o.cands = n.cands;
    return o;
  };
  const snapshot = () => JSON.stringify({
    nodes: state.nodes.map(ser),
    edges: state.edges.map(serEdge)
  });

  function commit() {
    const s = snapshot();
    if (hist[hi] === s) return;
    hist = hist.slice(0, hi + 1);
    hist.push(s);
    if (hist.length > 80) hist.shift();
    hi = hist.length - 1;
    undoBtns();
    scheduleMini();
  }
  function undoBtns() {
    $('#btnUndo').disabled = hi <= 0;
    $('#btnRedo').disabled = hi >= hist.length - 1;
  }
  function applySnapshot(s) {
    let data;
    try { data = JSON.parse(s); } catch { return; }
    const d = Array.isArray(data) ? { nodes: data, edges: [] } : data;
    closeMention();
    state.nodes.forEach(n => { n.el.remove(); if (n.tag) n.tag.remove(); });
    state.nodes = []; dom.clear(); state.sel.clear(); state.selEdge = null;
    edgeEls.forEach(g => g.remove()); edgeEls.clear();
    state.edges = [];
    (d.nodes || []).forEach(x => { try { addNode(x, { silent: true }); } catch (e) { console.error(e); } });
    (d.edges || []).forEach(e => state.edges.push(e));
    renderEdges(); syncAll(); scheduleSave();
  }
  function undo() { if (hi > 0) { hi--; applySnapshot(hist[hi]); undoBtns(); } }
  function redo() { if (hi < hist.length - 1) { hi++; applySnapshot(hist[hi]); undoBtns(); } }

  /* ============================================================ 存盘 */
  let saveTimer = null, saveState = 'saved';
  function setSave(s) {
    saveState = s;
    $('#saveDot').classList.toggle('saving', s === 'saving');
    $('#saveTxt').textContent = s === 'saving' ? '保存中…'
      : s === 'err' ? '保存失败'
      : s === 'held' ? '已保护'
      : s === 'off' ? '未存盘'
      : '已保存';
  }
  function scheduleSave() {
    setSave('saving');
    clearTimeout(saveTimer);
    saveTimer = setTimeout(saveNow, 700);
  }
  async function saveNow() {
    /* 从历史恢复的中途不许回写：那时服务端已经是旧版本，
       任何延迟存盘 / 切标签触发的存盘都会把 30 个旧节点盖回去。 */
    if (histRestoring) return;
    /* 画板没载入成功前绝不回写。以前就是页面载入失败后浏览器又偷偷存一次，
       把一整块画报写成空白的。 */
    if (!state.loaded) { setSave('off'); return; }
    try {
      const r = await fetch('/api/board' + boardQuery(), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ nodes: state.nodes.map(ser), edges: state.edges.map(serEdge), view,
                               allow_empty: !!state.cut })
      });
      if (r.ok) { setSave('saved'); state.cut = false; return; }
      /* 409：服务端拦下了「空画报盖有内容的画报」，别显示成已保存 */
      if (r.status === 409) { setSave('held'); return; }
      setSave('err');
    } catch { setSave('err'); }
  }

  /* ============================================================ 节点 */
  function addNode(data, opt = {}) {
    const n = Object.assign({
      id: uid(), type: 'note', x: 0, y: 0, w: 300, h: 160,
      name: '', src: '', text: '', prompt: '', ph: '',
      duration: 8, resolution: '768P', ratio: '16:9', model: '', prov: '',
      imgModel: '', quality: '1K',
      taskId: '', status: '', error: '', refs: [], frameRef: '', genMode: '',
      startedAt: 0, elapsed: 0, shot: null, splitIds: []
    }, data);
    /* 生成节点尺寸固定：宽 560 才放得下右侧资源栏，高固定为 430 / 400。
       以后不管出图、换模型、放大字号，这个尺寸都不再变。 */
    if (isGen(n.type)) {
      n.w = 560;
      n.h = n.type === 'genimg' ? 400 : 430;
    }
    if (!Array.isArray(n.refs)) n.refs = [];
    n.el = buildEl(n);
    if (n.type === 'frame') {
      world.insertBefore(n.el, svg.nextSibling);   // 边框在最底层
      if (n.tag) tagLayer.appendChild(n.tag);
    } else {
      world.appendChild(n.el);
    }
    state.nodes.push(n);
    dom.set(n.id, n.el);
    if (!opt.silent) {
      n.el.classList.add('pop');
      setTimeout(() => { try { n.el.classList.remove('pop'); } catch (_) {} }, 340);
      if (!opt.noSelect) selectOnly(n);
      commit();
      scheduleSave();
    }
    updateStatus();
    return n;
  }

  const nodeById = id => state.nodes.find(n => n.id === id);

  /* ---------------- 镜头分级 ----------------
     P0 关键剧情镜：走高配线路、出多版候选、优先跑、失败多试几次
     P1 常规叙事镜：默认线路、出一版
     P2 过场空镜：走省成本线路、出一版、默认不质检
     分级决定「这一镜值多少资源」，不是画面好不好看。 */
  const PRIOS = ['P0', 'P1', 'P2'];
  const PRIO_HINT = {
    P0: '关键剧情镜：优先跑，走高配线路，多出几版候选，失败多试几次',
    P1: '常规叙事镜：默认线路，出一版',
    P2: '过场空镜：走省成本线路，出一版，默认不质检'
  };
  function prioOf(n) {
    if (!n) return 'P1';
    const p = String(n.prio || (n.shot && n.shot.prio) || 'P1').toUpperCase();
    return PRIOS.indexOf(p) >= 0 ? p : 'P1';
  }
  function setPrio(n, p) {
    if (!n) return;
    n.prio = p;
    if (n.shot) n.shot.prio = p;
    syncPrioUI(n);
    commit(); scheduleSave();
    toast(p + '：' + (PRIO_HINT[p] || ''));
  }
  function cyclePrio(n) {
    const cur = prioOf(n);
    const i = PRIOS.indexOf(cur);
    setPrio(n, PRIOS[(i + 1) % PRIOS.length]);
  }
  function syncPrioUI(n) {
    if (!n || !n.el) return;
    const p = prioOf(n);
    const b = n.el.querySelector('.gh-prio');
    if (b) {
      b.className = 'gh-prio ' + p.toLowerCase();
      b.textContent = p;
      b.title = PRIO_HINT[p] + '（点一下换级别）';
    }
    n.el.classList.remove('p0shot', 'p1shot', 'p2shot');
    n.el.classList.add(p.toLowerCase() + 'shot');
  }
  /* 关键镜出好几版 → 卡片上给一条版本条，挑最顺滑的那版 */
  function syncCands(n) {
    if (!n || !n.el) return;
    let bar = n.el.querySelector('.candbar');
    const list = Array.isArray(n.cands) ? n.cands : [];
    if (list.length < 2) { if (bar) bar.remove(); return; }
    if (!bar) {
      bar = document.createElement('div');
      bar.className = 'candbar';
      const genbody = n.el.querySelector('.genbody');
      if (genbody) genbody.appendChild(bar);
      else n.el.querySelector('.box').appendChild(bar);
    }
    bar.innerHTML = '';
    list.forEach((c, i) => {
      const d = document.createElement('div');
      d.className = 'cb' + (c.src === n.src ? ' on' : '');
      d.title = '第 ' + (i + 1) + ' 版（点一下换成这版）';
      const im = document.createElement('img');
      im.src = c.src; im.alt = ''; im.draggable = false;
      im.loading = 'lazy';
      d.appendChild(im);
      const b = document.createElement('b');
      b.textContent = String(i + 1);
      d.appendChild(b);
      d.addEventListener('mousedown', e => e.stopPropagation());
      d.addEventListener('click', e => {
        e.stopPropagation();
        if (!c.src || n.src === c.src) return;
        n.src = c.src;
        n.candPick = c.cand;          /* 记住挑的是第几版，别被下一轮回填改掉 */
        n.srcAt = Date.now();
        n.status = 'ok';
        n.error = ''; n.warn = '';
        fillContent(n, $('.box', n.el));
        syncCands(n);
        commit(); scheduleSave();
      });
      bar.appendChild(d);
    });
  }

  function buildEl(n) {
    const el = document.createElement('div');
    el.className = 'node t-' + n.type;
    // 图片节点和视频节点共用同一套外观，只差内容区渲染，别再复制一遍 CSS
    if (n.type === 'genimg') el.classList.add('t-gen');
    el.dataset.id = n.id;
    // 刷新后节点是重建的，镜号标签得按存下来的 shot 重新挂回去
    if (n.shot) {
      el.classList.add('shot');
      el.dataset.shot = String(n.shot.no || '');
      if (n.shot.dialogue) el.dataset.dlg = n.shot.dialogue;
    }
    // 旧版场次标题条（文本以 ▍ 开头）不再上画布：数据留着不误删，重排时统一清掉
    if (n.type === 'note' && String(n.text || '').trim().startsWith('▍')) {
      el.classList.add('scene-band');
    }
    el.style.cssText = `left:${n.x}px;top:${n.y}px;width:${n.w}px;height:${n.h}px`;
    n.el = el;

    const box = document.createElement('div');
    box.className = 'box';
    el.appendChild(box);

    const label = document.createElement('div');
    label.className = 'label';
    el.appendChild(label);

    const handle = document.createElement('div');
    handle.className = 'handle';
    handle.dataset.role = 'resize';
    el.appendChild(handle);

    /* 连线端口（分组框不参与连线） */
    if (n.type !== 'frame') {
      const pin = document.createElement('div');
      pin.className = 'port in';
      pin.dataset.role = 'port-in';
      pin.title = '输入';
      const pout = document.createElement('div');
      pout.className = 'port out';
      pout.dataset.role = 'port-out';
      pout.title = '拖到另一个节点建立连线';
      el.append(pin, pout);
      pout.addEventListener('mousedown', e => { if (e.button === 0) startLink(e, n); });
    }

    const tools = document.createElement('div');
    tools.className = 'tools';
    tools.innerHTML =
      (n.src ? `<button data-act="save" class="save" title="下载到本地">${ICO.save}</button>` : '') +
      `<button data-act="open" title="在新标签打开">↗</button>` +
      `<button data-act="dup" title="复制（Ctrl+D）">⧉</button>` +
      `<button class="del" data-act="del" title="删除（Delete）">✕</button>`;
    box.appendChild(tools);

    tools.addEventListener('mousedown', e => e.stopPropagation());
    tools.addEventListener('click', e => {
      const act = e.target.closest('button') && e.target.closest('button').dataset.act;
      if (!act) return;
      e.stopPropagation();
      if (act === 'del') removeNodes([n.id]);
      else if (act === 'dup') duplicate([n.id]);
      else if (act === 'open') openOriginal(n);
      else if (act === 'save') saveMedia(n);
    });

    fillContent(n, box);

    /* --- 拖拽 --- */
    el.addEventListener('mousedown', e => {
      if (e.button !== 0) return;
      /* 正在重连连线：这一次点击用来选新端点 */
      if (relink) { e.stopPropagation(); e.preventDefault(); finishRelink(n); return; }
      if (e.target.closest('.tools') || e.target.closest('.strip') ||
        e.target.closest('.cbar') || e.target.closest('.durrow') || e.target.closest('.ctools') ||
        e.target.closest('.genhead') || e.target.closest('.genprev') ||
        e.target.closest('.vhead') || e.target.closest('.vstage') ||
        e.target.dataset.role === 'resize' || e.target.dataset.role === 'port-out') return;
      if (e.target.closest('.port')) return;
      if (e.target.tagName === 'AUDIO' || e.target.tagName === 'TEXTAREA' ||
        e.target.tagName === 'SELECT' || e.target.closest('.pedit')) {
        selectOnly(n, e.shiftKey);
        return;
      }
      e.stopPropagation();
      startDrag(e, n);
    });

    el.addEventListener('dblclick', e => {
      e.stopPropagation();
      if (n.type === 'video') togglePlay(n);
      else if (n.type === 'note') { const t = $('textarea', el); t && t.focus(); }
      else if (isGen(n.type)) { const ed = $('.pedit', el); ed && ed.focus(); }
    });

    return el;
  }

  function fillContent(n, box) {
    const old = box.querySelectorAll(':scope > *:not(.tools)');
    old.forEach(x => x.remove());

    if (n.type === 'image') {
      if (n.src) {
        const img = document.createElement('img');
        img.src = n.src;
        img.alt = n.name || '';
        img.draggable = false;
        img.addEventListener('load', () => { if (!n._fitted) { n._fitted = true; fitImage(n, img); } });
        box.insertBefore(img, box.firstChild);
      } else {
        box.insertBefore(ph('上传中…'), box.firstChild);
      }
      $('.label', n.el).textContent = n.name || '';
    }

    if (n.type === 'video') {
      /* 标题条：拖它就拖动整个节点（画面区域留给播放，不抢事件） */
      const head = document.createElement('div');
      head.className = 'vhead';
      head.innerHTML = ICO.video + '<span class="vname"></span><span class="vtime"></span>';
      head.querySelector('.vname').textContent = n.name || '视频';
      head.addEventListener('mousedown', e => {
        if (e.button !== 0) return;
        e.stopPropagation(); startDrag(e, n);
      });

      const stage = document.createElement('div');
      stage.className = 'vstage';

      const v = document.createElement('video');
      v.src = n.src || '';
      v.loop = false; v.playsInline = true; v.preload = 'auto';
      v.draggable = false;
      v.setAttribute('playsinline', '');
      /* 一定要 muted 之外的坑：有些浏览器要求先有用户手势；这里点击就是手势 */
      v.addEventListener('loadedmetadata', () => {
        if (!n._fitted) { n._fitted = true; fitVideo(n, v); }
        const tm = head.querySelector('.vtime');
        if (tm && isFinite(v.duration)) tm.textContent = fmtTime(v.duration);
      });
      v.addEventListener('play', () => n.el.classList.add('playing'));
      v.addEventListener('pause', () => n.el.classList.remove('playing'));
      v.addEventListener('ended', () => n.el.classList.remove('playing'));

      const play = document.createElement('button');
      play.type = 'button';
      play.className = 'vplay';
      play.innerHTML = '<svg viewBox="0 0 24 24" width="22" height="22" fill="currentColor"><path d="M8 5.5v13l11-6.5z"/></svg>';
      play.title = '播放 / 暂停';
      play.addEventListener('mousedown', e => e.stopPropagation());
      play.addEventListener('click', e => {
        e.stopPropagation();
        togglePlay(n);
      });
      v.addEventListener('click', e => {
        e.stopPropagation();
        if (Date.now() - lastDragEnd < 350) return;   // 刚拖动过，不算点击
        togglePlay(n);
      });

      stage.append(v, play);
      box.append(head, stage);
      $('.label', n.el).textContent = '';
    }

    if (n.type === 'audio') {
      const nm = document.createElement('div');
      nm.className = 'aname';
      nm.textContent = n.name || '音频';
      const a = document.createElement('audio');
      a.src = n.src || ''; a.controls = true; a.preload = 'metadata';
      box.insertBefore(nm, box.firstChild);
      nm.after(a);
      $('.label', n.el).textContent = n.size ? fmtSize(n.size) : '';
    }

    if (n.type === 'frame') {
      const t = document.createElement('div');
      t.className = 'ftitle';
      t.textContent = n.text || '分组';
      t.addEventListener('mousedown', e => {
        if (e.button !== 0) return;
        e.stopPropagation();
        startDrag(e, n);
      });
      t.addEventListener('dblclick', e => { e.stopPropagation(); renameFrame(n, t); });
      n.tag = t;
      $('.label', n.el).textContent = '';
    }

    if (n.type === 'note') {
      const grip = document.createElement('div');
      grip.className = 'grip';
      const ta = document.createElement('textarea');
      ta.placeholder = n.ph || '写点什么…';
      ta.value = n.text || '';
      ta.addEventListener('input', () => { n.text = ta.value; setSave('saving'); scheduleSave(); });
      ta.addEventListener('blur', () => commit());
      ta.addEventListener('mousedown', e => e.stopPropagation());
      box.insertBefore(grip, box.firstChild);
      grip.after(ta);
      $('.label', n.el).textContent = '';
      grip.addEventListener('mousedown', e => { if (e.button === 0) { e.stopPropagation(); startDrag(e, n); } });

      /* 悬停/选中时冒出来的「拆成镜头」：整块是 textarea，右键点不进来，
         所以必须有个点得到的入口 */
      const run = document.createElement('button');
      run.type = 'button';
      run.className = 'node-split';
      run.textContent = '拆成镜头';
      run.title = '把这段剧本拆成镜头卡片';
      run.addEventListener('mousedown', e => e.stopPropagation());
      run.addEventListener('click', e => { e.stopPropagation(); doSplit(n); });
      n.el.appendChild(run);
    }

    if (isGen(n.type)) {
      const isImg = n.type === 'genimg';

      /* ---- 标题条：拖这里移动节点（新建的节点也能拖），右边是计时 ---- */
      const head = document.createElement('div');
      head.className = 'genhead';
      head.innerHTML =
        `<span class="gh-ico">${isImg ? ICO.image : ICO.video}</span>` +
        `<span class="gh-name">${esc(n.name || (n.shot ? ('#' + (n.shot.no || '') + ' ' + (n.shot.size || '')) : (isImg ? '图片' : '视频')))}</span>` +
        `<span class="gh-timer"></span>` +
        `<button type="button" class="gh-more" title="更多">${ICO.more}</button>`;
      /* 镜头分级徽标：点一下在 P0/P1/P2 之间切。分的是「这一镜重不重要」，
         决定它走哪条线路、出几版候选、派发时谁先跑。 */
      if (!isImg) {
        const pb = document.createElement('span');
        pb.className = 'gh-prio';
        head.insertBefore(pb, head.querySelector('.gh-timer'));
        pb.addEventListener('mousedown', e => e.stopPropagation());
        pb.addEventListener('click', e => {
          e.stopPropagation();
          cyclePrio(n);
        });
      }
      head.addEventListener('mousedown', e => {
        if (e.button !== 0) return;
        if (e.target.closest('.gh-more')) return;
        e.stopPropagation();
        startDrag(e, n);
      });
      head.querySelector('.gh-more').addEventListener('mousedown', e => e.stopPropagation());
      head.querySelector('.gh-more').addEventListener('click', e => {
        e.stopPropagation();
        openNodeMore(n, e.currentTarget);
      });
      box.appendChild(head);

      /* ---- 右侧资源栏：预览 / 历史 / 放大；没有结果时也占位，
         这样节点尺寸恒定，出图不会把文字挤跑 ---- */
      const genbody = document.createElement('div');
      genbody.className = 'genbody';
      const genmain = document.createElement('div');
      genmain.className = 'genmain';
      const prev = document.createElement('div');
      prev.className = 'genprev';
      genbody.append(genmain, prev);
      box.appendChild(genbody);
      n._prev = prev;
      n._main = genmain;

      /* ---- 顶部工具栏：只留「提示词优化」。
         上传 / 画布参考 两个入口并进参考图条末尾的「＋」（见 renderStrip），
         一个入口管一件事，工具栏不再堆一排同权重的小字按钮 ---- */
      const ctools = document.createElement('div');
      ctools.className = 'ctools';
      const THREE_VIEW_ICO = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="10" cy="5" r="2.4"/><path d="M5.5 17c0-3.2 2-5 4.5-5s4.5 1.8 4.5 5"/><path d="M2.5 6.5v10M17.5 6.5v10"/></svg>';
      ctools.innerHTML =
        (isImg ? `<button type="button" class="tvbtn" data-a="charsheet" title="人物三视图：一键填入去脸锁脸四视图提示词，自动设 16:9 / 2K（本地规则，不联网不扣积分）">${THREE_VIEW_ICO}<span>人物三视图</span></button>` : '') +
        `<button type="button" data-a="opt" title="提示词优化：按规则重写（本地运行，不联网不扣积分）">${ICO.spark}<span>提示词优化</span><span class="ctools-caret">▾</span></button>`;

      /* 没看过新手引导的，在按钮上挂一个小红点 */
      try {
        if (!localStorage.getItem('canvas.optGuide')) {
          const dot = document.createElement('i');
          dot.className = 'newdot';
          const ob = ctools.querySelector('[data-a="opt"]');
          if (ob) ob.appendChild(dot);
        }
      } catch (_) {}

      /* ---- 素材缩略图条：编号和正文里的引用一一对应 ---- */
      const strip = document.createElement('div');
      strip.className = 'strip';

      /* ---- 首帧提示：真正发给模型的就是这一张 ---- */
      const fhint = document.createElement('div');
      fhint.className = 'fhint';

      /* ---- 描述框：引用标签直接长在文字里（带名称） ---- */
      const ed = document.createElement('div');
      ed.className = 'pedit';
      ed.contentEditable = 'true';
      ed.spellcheck = false;
      ed.dataset.ph = '描述画面、镜头、光线与风格…  输入 @ 引用素材';

      ed.addEventListener('input', () => {
        n.prompt = readEditor(ed, n);
        syncEditorPh(n);
        scheduleSave();
        if (!ed._ime) detectMention(n);
      });
      ed.addEventListener('compositionstart', () => { ed._ime = true; });
      ed.addEventListener('compositionend', () => {
        ed._ime = false;
        setTimeout(() => detectMention(n), 0);
      });
      ed.addEventListener('paste', e => {
        e.preventDefault();
        const t = (e.clipboardData || window.clipboardData).getData('text/plain') || '';
        if (t) document.execCommand('insertText', false, t);
      });
      ed.addEventListener('keydown', e => {
        if (!mention || mention.node !== n) return;
        if (e.key === 'ArrowDown') { e.preventDefault(); mentionMove(1); }
        else if (e.key === 'ArrowUp') { e.preventDefault(); mentionMove(-1); }
        else if (e.key === 'Enter') { e.preventDefault(); mentionPick(); }
        else if (e.key === 'Tab') { e.preventDefault(); mentionPick(); }
        else if (e.key === 'Escape') { e.preventDefault(); closeMention(); }
      });
      ed.addEventListener('mousedown', e => e.stopPropagation());
      ed.addEventListener('blur', () => {
        setTimeout(() => { if (mention && mention.mode === 'caret') closeMention(); }, 160);
      });

      /* ---- 时长：4–15 秒（30s 模型放宽到 30、HappyWan 2–45）。v24 起收进底部那一排 ---- */
      const drow = document.createElement('div');
      drow.className = 'durcell';
      drow.title = '时长 ' + durMinOf(n) + '–' + durMaxOf(n) + ' 秒：拖动调整';
      const sl = document.createElement('input');
      sl.type = 'range'; sl.className = 'gen-slider';
      sl.min = durMinOf(n); sl.max = durMaxOf(n); sl.step = 1; sl.value = n.duration;
      sl.title = '拖动选择时长（' + durMinOf(n) + '–' + durMaxOf(n) + ' 秒）';
      sl.addEventListener('input', () => {
        n.duration = clamp(+sl.value || durMinOf(n), durMinOf(n), durMaxOf(n));
        syncCost(n);
        setSave('saving'); scheduleSave();
      });
      sl.addEventListener('change', () => commit());
      sl.addEventListener('mousedown', e => e.stopPropagation());
      /* 秒数直接可改：点一下就能输入（数字键盘也行），回车 / 失焦生效，超出范围自动夹住 */
      const dv = document.createElement('input');
      dv.type = 'text';
      dv.className = 'dval';
      dv.value = n.duration + 's';
      dv.setAttribute('inputmode', 'numeric');
      dv.title = '点一下可直接输入秒数（' + durMinOf(n) + '–' + durMaxOf(n) + ' 秒）';
      dv.addEventListener('mousedown', e => e.stopPropagation());
      dv.addEventListener('focus', () => dv.select());
      dv.addEventListener('keydown', e => {
        e.stopPropagation();                       /* 别让空格/字母触发画布快捷键 */
        if (e.key === 'Enter') { e.preventDefault(); dv.blur(); }
        else if (e.key === 'Escape') {
          dv.value = n.duration + 's';
          dv.blur();
        }
      });
      dv.addEventListener('blur', () => {
        const raw = String(dv.value || '').replace(/[^\d.]/g, '');
        const num = parseFloat(raw);
        if (!isFinite(num)) { dv.value = n.duration + 's'; return; }
        const lo = durMinOf(n), cap = durMaxOf(n);
        const d = clamp(Math.round(num), lo, cap);
        n.duration = d;
        dv.value = d + 's';
        syncCost(n);
        setSave('saving'); scheduleSave(); commit();
        if (Math.round(num) !== d) {
          toast('时长限定 ' + lo + '–' + cap + ' 秒，已改成 ' + d + 's');
        }
      });
      drow.append(sl, dv);

      /* ---- 底栏：模型 / 画幅 / 画质 …… 费用 + 生成 ---- */
      const cbar = document.createElement('div');
      cbar.className = 'cbar';
      if (isImg) {
        cbar.innerHTML =
          `<select data-f="imgModel" title="图片模型（空值 = 跟随模型默认）">${imgOptHtml()}</select>` +
          `<select data-f="ratio" title="画幅">${RATIOS.map(v => `<option value="${v}">${v}</option>`).join('')}</select>` +
          `<select data-f="quality" title="尺寸档位（2K 受模型上限约束）"><option value="1K">1K</option><option value="2K">2K</option></select>` +
          `<span class="cost">按张计费</span>` +
          `<button type="button" class="send" title="生成图片">${ICO.arrow}</button>`;
      } else {
        cbar.innerHTML =
          `<select data-f="model" data-pair="prov" title="视频模型（空值 = 跟随模型默认）">${vidOptHtml()}</select>` +
          `<select data-f="ratio" title="画幅">${RATIOS.map(v => `<option value="${v}">${v}</option>`).join('')}</select>` +
          `<select data-f="resolution" title="画质（单价随模型和画质不同）">` +
          resListOf(n).map(v => `<option value="${v}">${v}</option>`).join('') + `</select>` +
          `<span class="cost"></span>` +
          `<button type="button" class="send" title="生成视频">${ICO.arrow}</button>`;
      }

      const prog = document.createElement('div');
      prog.className = 'prog';
      prog.innerHTML = '<i></i>';

      const msg = document.createElement('div');
      msg.className = 'msg';

      /* 放大编辑按钮：贴在描述框右上角 */
      const pexpand = document.createElement('button');
      pexpand.type = 'button';
      pexpand.className = 'pexpand';
      pexpand.title = '放大编辑（也可以按 Ctrl + 滚轮 调字号）';
      pexpand.innerHTML = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M11.6 3.6h4.8v4.8"/><path d="M16.4 3.6 10.8 9.2"/><path d="M8.4 16.4H3.6v-4.8"/><path d="M3.6 16.4l5.6-5.6"/></svg>';
      pexpand.addEventListener('mousedown', e => e.stopPropagation());
      pexpand.addEventListener('click', e => { e.stopPropagation(); openBigEdit(n); });

      /* 描述框外面包一层，放大按钮才能稳稳贴在它的右上角 */
      const edwrap = document.createElement('div');
      edwrap.className = 'edwrap';
      edwrap.append(ed, pexpand);

      /* 时长并进底栏：排在模型 / 画幅 / 画质之后、费用之前，整块只占一行 */
      if (!isImg) {
        const costEl = cbar.querySelector('.cost');
        cbar.insertBefore(drow, costEl || cbar.querySelector('.send'));
      }
      genmain.append(ctools, strip, fhint, edwrap, prog, msg);
      box.append(cbar);

      n._ed = ed;
      n._fhint = fhint;
      n._strip = strip;
      renderEditor(n);

      ctools.addEventListener('mousedown', e => e.stopPropagation());
      ctools.addEventListener('click', e => {
        const b = e.target.closest('button');
        if (!b) return;
        e.stopPropagation();
        const a = b.dataset.a;
        if (a === 'opt') openOptPanel(n, b);
        else if (a === 'charsheet') quickCharSheet(n, b);
        else if (a === 'more') openNodeMore(n, b);
      });

      [drow, cbar].forEach(r => r.addEventListener('mousedown', e => e.stopPropagation()));
      cbar.querySelectorAll('select[data-f]').forEach(s => {
        if (s.dataset.pair) return;   /* 视频模型是「线路|模型」组合值，下面单独绑 */
        const f = s.dataset.f;
        s.value = n[f] || '';
        if (![...s.options].some(o => o.value === s.value)) {
          /* 旧节点存了已下线的档位（如 1.5K）：显示回退到首项，同时把数据纠正，
             否则界面显示 1K、提交时仍传 1.5K，接口继续报错。 */
          s.value = s.options[0].value;
          n[f] = s.value;
        }
        s.title = (f === 'resolution')
          ? (s.value + '：' + rateOf({ model: n.model, resolution: s.value }).toFixed(2) + ' 元/秒')
          : (s.selectedOptions[0] ? s.selectedOptions[0].textContent : '');
        s.addEventListener('change', () => {
          n[f] = s.value;
          s.title = (f === 'resolution')
            ? (s.value + '：' + rateOf({ model: n.model, resolution: s.value }).toFixed(2) + ' 元/秒')
            : (s.selectedOptions[0] ? s.selectedOptions[0].textContent : '');
          syncCost(n);
          commit(); scheduleSave();
        });
      });
      if (!isImg) bindVidModel(cbar, n);
      cbar.querySelector('.send').addEventListener('mousedown', e => e.stopPropagation());
      cbar.querySelector('.send').addEventListener('click', e => { e.stopPropagation(); runGen(n); });

      syncRefs(n);
      syncPrioUI(n);
      syncCands(n);
      renderPrev(n);
      refreshGen(n);
    }
  }

  function ph(txt) {
    const d = document.createElement('div');
    d.style.cssText = 'width:100%;height:100%;display:flex;align-items:center;justify-content:center;color:#9aa1ad;font-size:calc(12px*var(--fs,1))';
    d.textContent = txt;
    return d;
  }

  /* ============================================================ 右侧资源栏
     预览、历史、放大都挂在这里。没有结果时也画占位，
     节点尺寸因此恒定 —— 出图不会把文字区挤走。 */
  const HIST_MAX = 24;
  const ICO_HIST = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M3.2 10a6.8 6.8 0 1 0 2-4.8"/><path d="M3 4.2v3.6h3.6"/><path d="M10 6.6V10l2.6 1.6"/></svg>';
  const ICO_EXPAND = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M11.6 3.6h4.8v4.8"/><path d="M16.4 3.6 10.6 9.4"/><path d="M8.4 16.4H3.6v-4.8"/><path d="M3.6 16.4l5.8-5.8"/></svg>';

  function histOf(n) {
    if (!Array.isArray(n.history)) n.history = [];
    n.history = n.history.filter(x => x && x.src);
    return n.history;
  }
  function pushHistory(n) {
    if (!n.src) return;
    const list = histOf(n);
    const i = list.findIndex(x => x.src === n.src);
    const rec = {
      src: n.src, name: n.name || '', at: Date.now(),
      model: n.type === 'genimg' ? (n.imgModel || '') : (n.model || ''),
      ratio: n.ratio || '', dur: n.type === 'genimg' ? 0 : (+n.duration || 0)
    };
    if (i >= 0) Object.assign(list[i], { at: rec.at, name: rec.name || list[i].name });
    else {
      list.unshift(rec);
      if (list.length > HIST_MAX) list.length = HIST_MAX;
    }
  }
  const playIco = on => on
    ? '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M7 5h3.4v14H7zM13.6 5H17v14h-3.4z"/></svg>'
    : '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5.5v13l11-6.5z"/></svg>';

  function renderPrev(n) {
    const prev = $('.genprev', n.el) || n._prev;
    if (!prev) return;
    n._prev = prev;
    const isImg = n.type === 'genimg';
    prev.innerHTML = '';

    const act = document.createElement('div');
    act.className = 'pvact';
    act.innerHTML =
      `<button type="button" class="pvbtn" data-pv="hist" title="历史生成：换一版当结果">${ICO_HIST}</button>` +
      `<button type="button" class="pvbtn" data-pv="big" title="放大查看">${ICO_EXPAND}</button>` +
      `<button type="button" class="pvbtn" data-pv="dl" title="下载到本地">${ICO.save}</button>`;
    act.addEventListener('mousedown', e => e.stopPropagation());
    act.addEventListener('click', e => {
      const b = e.target.closest('button[data-pv]');
      if (!b) return;
      e.stopPropagation();
      if (b.dataset.pv === 'hist') openBig(n, { hist: true });
      else if (b.dataset.pv === 'big') openBig(n);
      else saveMedia(n);
    });

    if (!n.src) {
      const blank = document.createElement('div');
      blank.className = 'pvblank';
      blank.innerHTML = (isImg ? ICO.image : ICO.video) +
        '<span>' + (n.status === 'run' ? '正在生成…'
          : n.status === 'wait' ? '排队中…'
          : '还没有结果<br>生成后出现在这里') + '</span>';
      prev.append(blank, act);
      return;
    }

    const stage = document.createElement('div');
    stage.className = 'pvstage';

    if (isImg) {
      const im = document.createElement('img');
      im.className = 'genprev-img';
      im.src = n.src;
      im.alt = '';
      im.draggable = false;
      im.addEventListener('mousedown', e => e.stopPropagation());
      im.addEventListener('click', e => { e.stopPropagation(); openBig(n); });
      stage.appendChild(im);
      prev.append(stage, act);
      return;
    }

    const v = document.createElement('video');
    v.src = n.src;
    v.loop = false; v.playsInline = true; v.preload = 'metadata';
    v.setAttribute('playsinline', '');
    v.addEventListener('mousedown', e => e.stopPropagation());
    v.addEventListener('click', e => {
      e.stopPropagation();
      if (Date.now() - lastDragEnd < 350) return;
      togglePlay(n);
    });
    v.addEventListener('play', () => { n.el.classList.add('playing'); syncBar(); });
    v.addEventListener('pause', () => { n.el.classList.remove('playing'); syncBar(); });
    v.addEventListener('timeupdate', syncBar);
    v.addEventListener('loadedmetadata', syncBar);
    stage.appendChild(v);

    const bar = document.createElement('div');
    bar.className = 'pvbar';
    bar.innerHTML =
      `<button type="button" class="pvplay" title="播放 / 暂停">${playIco(false)}</button>` +
      `<span class="pvt">0:00</span>` +
      `<span class="pvtrack"><i><b></b></i></span>`;
    bar.addEventListener('mousedown', e => e.stopPropagation());
    const fill = bar.querySelector('.pvtrack b');
    const tv = bar.querySelector('.pvt');
    const pb = bar.querySelector('.pvplay');
    function syncBar() {
      const d = isFinite(v.duration) ? v.duration : 0;
      const p = d ? clamp(v.currentTime / d, 0, 1) : 0;
      fill.style.width = (p * 100).toFixed(2) + '%';
      tv.textContent = fmtTime(v.currentTime) + (d ? ' / ' + fmtTime(d) : '');
      pb.innerHTML = playIco(!v.paused);
    }
    pb.addEventListener('click', e => { e.stopPropagation(); togglePlay(n); });

    const track = bar.querySelector('.pvtrack');
    const seekTo = e => {
      const r = track.getBoundingClientRect();
      if (!r.width || !isFinite(v.duration)) return;
      const p = clamp((e.clientX - r.left) / r.width, 0, 1);
      try { v.currentTime = p * v.duration; } catch (_) {}
      syncBar();
    };
    track.addEventListener('pointerdown', e => {
      e.stopPropagation(); e.preventDefault();
      try { track.setPointerCapture(e.pointerId); } catch (_) {}
      seekTo(e);
      const mv = ev2 => { ev2.stopPropagation(); seekTo(ev2); };
      const up = () => {
        track.removeEventListener('pointermove', mv);
        track.removeEventListener('pointerup', up);
      };
      track.addEventListener('pointermove', mv);
      track.addEventListener('pointerup', up);
    });

    prev.append(stage, act, bar);
    syncBar();
  }

  /* ================= 大视图：视频带完整进度条，图片可缩放/拖动 ================= */
  const BIG = { on: false, n: null, src: '', v: null, hist: false, scale: 1,
                img: null, tx: 0, ty: 0, ztip: null };

  /* 图片大视图的缩放/拖动。套在 openBig 的图片分支里用，缩放中心固定画面中心，
     拖动位移做限位——再怎么拖也不会把图整体拖出可视区域。 */
  function bindBigZoom(im, stage) {
    const Z = BIG;
    const tip = document.createElement('div');
    tip.className = 'bigv-ztip';
    tip.textContent = '滚轮缩放 · 按住拖动 · 双击还原';
    stage.appendChild(tip);
    Z.ztip = tip;
    im.draggable = false;

    const clampPan = () => {
      // 放大后图片比舞台大出的部分，一半就是该方向可拖的最大距离
      const r = stage.getBoundingClientRect();
      const iw = im.offsetWidth * Z.scale, ih = im.offsetHeight * Z.scale;
      const mx = Math.max(0, (iw - r.width) / 2 + 8);
      const my = Math.max(0, (ih - r.height) / 2 + 8);
      Z.tx = clamp(Z.tx, -mx, mx);
      Z.ty = clamp(Z.ty, -my, my);
    };
    const apply = (animate) => {
      im.style.transition = animate ? 'transform .18s' : 'none';
      im.style.transform = 'translate(' + Z.tx + 'px,' + Z.ty + 'px) scale(' + Z.scale + ')';
      im.classList.toggle('zoomed', Z.scale > 1);
      tip.textContent = Z.scale > 1
        ? (Z.scale.toFixed(1) + '× · 按住拖动 · 双击还原')
        : '滚轮缩放 · 按住拖动 · 双击还原';
    };
    const zoomAt = (factor, cx, cy) => {
      const r = stage.getBoundingClientRect();
      const midX = r.left + r.width / 2, midY = r.top + r.height / 2;
      // d = 鼠标相对舞台中心的偏移；t = 当前平移。图片中心在 中心+t，
      // 鼠标下的本地点 = (d-t)/s，缩放后要让它仍落在 d：
      //   t' = d - (d-t) * (s'/s)
      const dx = (cx == null ? midX : cx) - midX;
      const dy = (cy == null ? midY : cy) - midY;
      const next = clamp(Z.scale * factor, 1, 8);
      const ratio = next / Z.scale;
      Z.tx = dx - (dx - Z.tx) * ratio;
      Z.ty = dy - (dy - Z.ty) * ratio;
      Z.scale = next;
      if (Z.scale <= 1) { Z.tx = 0; Z.ty = 0; }
      clampPan();
      apply(true);
    };
    Z.img = im;
    Z.scale = 1; Z.tx = 0; Z.ty = 0;
    apply(false);

    // 滚轮缩放：以指针为锚点，页面本身不滚动
    stage.addEventListener('wheel', e => {
      if (!Z.img) return;
      e.preventDefault();
      zoomAt(e.deltaY < 0 ? 1.18 : 1 / 1.18, e.clientX, e.clientY);
    }, { passive: false });

    // 拖动平移：位移超过阈值才算拖，避免和双击/单击冲突
    let drag = null;
    im.addEventListener('pointerdown', e => {
      if (Z.scale <= 1) return;
      e.preventDefault();
      drag = { id: e.pointerId, x: e.clientX, y: e.clientY, tx: Z.tx, ty: Z.ty, moved: 0 };
      try { im.setPointerCapture(e.pointerId); } catch (_) {}
      im.classList.add('dragging');
    });
    im.addEventListener('pointermove', e => {
      if (!drag || e.pointerId !== drag.id) return;
      const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
      drag.moved = Math.max(drag.moved, Math.abs(dx) + Math.abs(dy));
      Z.tx = drag.tx + dx; Z.ty = drag.ty + dy;
      clampPan(); apply(false);
    });
    const endDrag = e => {
      if (!drag || e.pointerId !== drag.id) return;
      try { im.releasePointerCapture(e.pointerId); } catch (_) {}
      im.classList.remove('dragging');
      drag = null;
    };
    im.addEventListener('pointerup', endDrag);
    im.addEventListener('pointercancel', endDrag);

    // 单击放大/还原；双击还原（放在单击之后，用定时器让双击能覆盖单击）
    let clickT = 0;
    im.addEventListener('click', () => {
      clearTimeout(clickT);
      clickT = setTimeout(() => {
        if (Z.scale > 1) { Z.scale = 1; Z.tx = 0; Z.ty = 0; }
        else zoomAt(2.4, null, null);
        apply(true);
      }, 220);
    });
    im.addEventListener('dblclick', e => {
      e.preventDefault();
      clearTimeout(clickT);
      Z.scale = 1; Z.tx = 0; Z.ty = 0;
      apply(true);
    });
  }

  function openBig(n, opt) {
    if (!n || !n.src) { toast('这个节点还没有结果'); return; }
    const o = opt || {};
    const imgs = histOf(n).filter(x => x.src);
    const list = imgs.length ? imgs : [{ src: n.src, at: Date.now() }];
    if (o.pick) BIG.src = o.pick;
    else BIG.src = n.src;
    BIG.on = true; BIG.n = n; BIG.scale = 1;
    BIG.hist = !!o.hist;
    const isImg = n.type === 'genimg';
    const big = $('#bigView');
    big.classList.add('on');
    big.setAttribute('aria-hidden', 'false');
    $('#bigvTitle').textContent = n.name || (isImg ? '图片' : '视频') + ' · ' + (n.shot ? ('#' + (n.shot.no || '')) : '预览');
    const cur = list.find(x => x.src === BIG.src) || {};
    $('#bigvMeta').textContent = [
      cur.ratio || n.ratio || '',
      cur.dur ? cur.dur + 's' : '',
      cur.model || '',
      cur.elapsed ? '用时 ' + fmtElapsed(cur.elapsed) : ''
    ].filter(Boolean).join(' · ');

    const stage = $('#bigvStage');
    stage.innerHTML = '';
    BIG.v = null; BIG.img = null; BIG.ztip = null;
    BIG.scale = 1; BIG.tx = 0; BIG.ty = 0;

    if (isImg) {
      const im = document.createElement('img');
      im.src = BIG.src;
      im.alt = '';
      im.addEventListener('load', () => { if (BIG.img !== im) bindBigZoom(im, stage); });
      im.addEventListener('error', () => { toast('图片加载失败，可以点「下载」用本地看图软件打开'); });
      stage.appendChild(im);
      // 缓存命中时 load 可能已经发生，兜底初始化一次（bindBigZoom 幂等靠 BIG.img 判断）。
      if (im.complete && im.naturalWidth && BIG.img !== im) bindBigZoom(im, stage);
      // 图片没有时间轴，进度条必须彻底隐藏（CSS 里 [hidden] 覆盖 display:flex）
      $('#bigvVBar').hidden = true;
    } else {
      const v = document.createElement('video');
      v.src = BIG.src;
      v.playsInline = true; v.preload = 'auto'; v.controls = false;
      v.setAttribute('playsinline', '');
      stage.appendChild(v);
      BIG.v = v;
      $('#bigvVBar').hidden = false;
      bindBigVideo(v);
      setTimeout(() => { const p = v.play(); if (p && p.catch) p.catch(() => {}); }, 60);
    }

    /* 按钮亮起 = 抽屉打开状态；抽屉本体是 #bigvHistList，
       别把 .on 挂到按钮上（挂错了抽屉永远出不来） */
    $('#bigvHist').classList.toggle('on', BIG.hist);
    bigHistDrawer(BIG.hist);
    renderBigHist(n, BIG.src);
    document.body.style.overflow = 'hidden';
  }

  function closeBig() {
    const big = $('#bigView');
    if (!big.classList.contains('on')) return;
    if (BIG.v) { try { BIG.v.pause(); } catch (_) {} }
    big.classList.remove('on');
    big.setAttribute('aria-hidden', 'true');
    $('#bigvStage').innerHTML = '';
    BIG.on = false; BIG.v = null; BIG.n = null; BIG.img = null; BIG.ztip = null;
    BIG.scale = 1; BIG.tx = 0; BIG.ty = 0;
    BIG.hist = false;
    $('#bigvHist').classList.remove('on');
    bigHistDrawer(false);
    document.body.style.overflow = '';
  }

  /* 历史抽屉：按钮亮 ≠ 抽屉开，抽屉是独立的 #bigvHistList */
  function bigHistDrawer(show) {
    const d = $('#bigvHistList');
    if (!d) return;
    d.hidden = !show;
    d.classList.toggle('on', !!show);
  }

  function bindBigVideo(v) {
    const fill = $('#bigvFill'), knob = $('#bigvKnob'), tm = $('#bigvTime');
    const ico = $('#bigvPlayIco');
    const sync = () => {
      const d = isFinite(v.duration) ? v.duration : 0;
      const p = d ? clamp(v.currentTime / d, 0, 1) : 0;
      fill.style.width = (p * 100).toFixed(2) + '%';
      knob.style.left = (p * 100).toFixed(2) + '%';
      tm.textContent = fmtTime(v.currentTime) + ' / ' + fmtTime(d);
      ico.setAttribute('d', v.paused ? 'M8 5.5v13l11-6.5z' : 'M7 5h3.4v14H7zM13.6 5H17v14h-3.4z');
    };
    ['timeupdate', 'loadedmetadata', 'play', 'pause', 'seeking', 'seeked']
      .forEach(ev => v.addEventListener(ev, sync));
    v.addEventListener('ended', () => { try { v.currentTime = 0; } catch (_) {} sync(); });
    sync();

    const track = $('#bigvTrack');
    const seekTo = e => {
      const r = track.getBoundingClientRect();
      if (!r.width || !isFinite(v.duration)) return;
      const p = clamp((e.clientX - r.left) / r.width, 0, 1);
      try { v.currentTime = p * v.duration; } catch (_) {}
      sync();
    };
    track.onpointerdown = e => {
      e.preventDefault();
      try { track.setPointerCapture(e.pointerId); } catch (_) {}
      seekTo(e);
      const mv = ev2 => seekTo(ev2);
      const up = () => {
        track.removeEventListener('pointermove', mv);
        track.removeEventListener('pointerup', up);
      };
      track.addEventListener('pointermove', mv);
      track.addEventListener('pointerup', up);
    };
    $('#bigvPlay').onclick = () => {
      if (v.paused) { const p = v.play(); if (p && p.catch) p.catch(() => {}); }
      else v.pause();
    };
    $('#bigvMute').onclick = () => { v.muted = !v.muted; };
  }

  function renderBigHist(n, cur) {
    const box = $('#bigvHistList');
    const list = histOf(n);
    const rows = list.length ? list : (n.src ? [{ src: n.src, at: Date.now(), name: n.name }] : []);
    const head = `<h4>历史生成<span>${rows.length ? ('共 ' + rows.length + ' 版 · 点一版设为当前结果') : ''}</span>
      <button class="bhx" type="button" title="收起">✕</button></h4>`;
    if (!rows.length) {
      box.innerHTML = head + '<div class="bhempty">这个节点还没有生成记录。生成过一次之后，每一版都会留在这里。</div>';
      bindHistClose(box);
      return;
    }
    const isImg = n.type === 'genimg';
    const rowsHtml = rows.map((r, i) => {
      const thumb = isImg
        ? `<img src="${esc(r.src)}" alt="">`
        : `<video src="${esc(r.src)}" preload="metadata" muted playsinline></video>`;
      const when = r.at ? new Date(r.at).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '';
      return `<div class="bhrow${r.src === cur ? ' on' : ''}" data-i="${i}" data-src="${esc(r.src)}">
        ${thumb}
        <div class="bhm"><b>${esc(r.name || ('第 ' + (rows.length - i) + ' 版'))}</b>
        <i>${esc([when, r.ratio || '', r.dur ? r.dur + 's' : '', r.model || ''].filter(Boolean).join(' · '))}</i></div>
      </div>`;
    }).join('');
    box.innerHTML = head + '<div class="bhlist">' + rowsHtml + '</div>';
    bindHistClose(box);
    box.querySelectorAll('.bhrow').forEach(row => {
      row.addEventListener('click', () => {
        const src = row.dataset.src;
        if (!src) return;
        /* 选中的这一版直接成为节点结果 */
        n.src = src;
        const hit = histOf(n).find(x => x.src === src);
        if (hit && hit.name) n.name = hit.name;
        renderPrev(n);
        syncRefs(n);
        commit(); scheduleSave();
        openBig(n, { pick: src, hist: true });
        toast('已把这一版设为当前结果');
      });
    });
  }

  function bindHistClose(box) {
    const x = box.querySelector('.bhx');
    if (!x) return;
    x.addEventListener('click', e => {
      e.stopPropagation();
      BIG.hist = false;
      $('#bigvHist').classList.remove('on');
      bigHistDrawer(false);
    });
  }

  /* ================= 文本放大编辑 ================= */
  const BE = { n: null };
  function openBigEdit(n) {
    if (!n || !n._ed) return;
    BE.n = n;
    const box = $('#bigEdit');
    box.classList.add('on');
    box.setAttribute('aria-hidden', 'false');
    const ed = $('#beEd');
    ed.innerHTML = n._ed.innerHTML;
    $('#beTitle').textContent = (n.type === 'genimg' ? '编辑图片描述' : '编辑视频描述') +
      (n.shot ? (' · 镜头 #' + (n.shot.no || '')) : '');
    renderBeRefs(n);
    const cnt = () => { $('#beCount').textContent = (readEditor(ed, n) || '').length + ' 字'; };
    cnt();
    ed.oninput = cnt;
    setTimeout(() => { ed.focus(); const r = document.createRange(); r.selectNodeContents(ed); r.collapse(false);
      const sl = window.getSelection(); sl.removeAllRanges(); sl.addRange(r); }, 40);
  }
  function renderBeRefs(n) {
    const box = $('#beRefs');
    const refs = (n.refs || []);
    if (!refs.length) { box.innerHTML = '<span style="font-size:11px;color:var(--dim)">这次没有引用素材</span>'; return; }
    box.innerHTML = refs.map(r =>
      `<span class="bt">${r.thumb ? `<img src="${esc(r.thumb)}" alt="">` : ''}<span>${esc(r.name || ('图' + (n.refs.indexOf(r) + 1)))}</span></span>`
    ).join('');
  }
  function saveBigEdit() {
    const n = BE.n;
    if (!n || !n._ed) return;
    const ed = $('#beEd');
    n._ed.innerHTML = ed.innerHTML;
    n.prompt = readEditor(n._ed, n);
    syncEditorPh(n);
    commit(); scheduleSave();
  }
  function closeBigEdit(keep) {
    const box = $('#bigEdit');
    if (!box.classList.contains('on')) return;
    if (keep) saveBigEdit();
    box.classList.remove('on');
    box.setAttribute('aria-hidden', 'true');
    BE.n = null;
  }

  function fitImage(n, img) {
    if (!img.naturalWidth) return;
    const ratio = img.naturalHeight / img.naturalWidth;
    n.h = clamp(Math.round(n.w * ratio), 50, 900);
    n.el.style.height = n.h + 'px';
    updateEdgesOf(n); scheduleSave();
  }
  function fitVideo(n, v) {
    if (!v.videoWidth) return;
    const ratio = v.videoHeight / v.videoWidth;
    const headH = 26;
    n.h = clamp(Math.round((n.w - 2) * ratio) + headH, 80, 920);
    n.el.style.height = n.h + 'px';
    updateEdgesOf(n); scheduleSave();
  }
  function fmtTime(s) {
    if (!isFinite(s)) return '';
    const m = Math.floor(s / 60), r = Math.floor(s % 60);
    return m + ':' + (r < 10 ? '0' : '') + r;
  }
  function togglePlay(n) {
    const v = $('video', n.el);
    if (!v) return;
    if (v.paused) {
      try { if (v.ended) v.currentTime = 0; } catch (_) {}
      const p = v.play();
      if (p && p.catch) p.catch(err => {
        toast('浏览器播不了这段视频（' + (err.message || err) + '），可以点「下载」用本地播放器看');
      });
    } else {
      v.pause();
    }
  }
  function openOriginal(n) {
    if (n.type === 'note') return;
    if (n.src) window.open(n.src, '_blank');
  }

  /* 引用素材的缩略图要在节点全部建好之后再渲染一次（否则先生成的节点拿不到后建的素材） */
  function refreshRefViews() {
    state.nodes.forEach(n => {
      if (!isGen(n.type) || !n.el) return;
      try { renderEditor(n); } catch (_) {}
      try { renderStrip(n); } catch (_) {}
      try { syncTokenLabels(n); } catch (_) {}
      requestAnimationFrame(() => fitGenHeight(n));
    });
  }

  /* ============================================================ 本地文件 */
  /* 把节点上的文件对应到 media/ 里的真实文件名（不是本地文件就返回空） */
  function mediaFile(n) {
    if (!n || !n.src) return '';
    if (n.src.indexOf('/media/') === 0) {
      try { return decodeURIComponent(n.src.slice(7)); } catch (_) { return n.src.slice(7); }
    }
    return '';
  }

  function baseNameOf(n) {
    const t = String(n.prompt || n.name || '视频')
      .replace(/[\r\n]+/g, ' ')
      .replace(/[\\/:*?"<>|@#]/g, ' ')
      .replace(/[，。、：；！？,;!?·…—]+/g, ' ')
      .replace(/\s+/g, ' ')
      .trim();
    return (t.slice(0, 16).trim() || '视频');
  }

  /* 老节点存的是远端临时链接：先落到本地，再返回本地文件名 */
  async function ensureLocal(n) {
    let name = mediaFile(n);
    if (name) return name;
    if (!n || !/^https?:\/\//.test(n.src || '')) return '';
    const r = await fetch('/api/fetch', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: n.src, name: baseNameOf(n) })
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
    n.src = j.url;
    n.size = j.size;
    if (!n.name) n.name = j.name;
    fillContent(n, $('.box', n.el));
    commit(); scheduleSave();
    return j.name;
  }

  async function saveMedia(n) {
    if (!n || !n.src) { toast('还没有可下载的文件'); return; }
    try {
      const needFetch = !mediaFile(n);
      if (needFetch) toast('正在把文件存到本地…');
      const name = await ensureLocal(n);
      if (!name) { toast('这个节点没有可下载的文件'); return; }
      const want = downloadNameOf(n, name);
      const a = document.createElement('a');
      a.href = downloadHref(name, want);
      /* 下载出去的名字跟节点标题一致：素材库里看到的是什么，文件夹里就是什么 */
      a.download = want;
      document.body.appendChild(a);
      a.click();
      a.remove();
      toast('已下载：media / ' + name);
    } catch (e) {
      toast('下载失败：' + (e.message || e));
    }
  }

  async function revealMedia(n) {
    try {
      const name = n ? await ensureLocal(n) : '';
      const r = await fetch('/api/reveal', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: name || '' })
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
      toast('已在文件夹中打开');
    } catch (e) {
      toast('打不开文件夹：' + (e.message || e));
    }
  }

  /* 启动时把遗留的远端链接补存到本地（CDN 链接会过期） */
  async function rescueRemote() {
    const list = state.nodes.filter(n => n.src && /^https?:\/\//.test(n.src) &&
      (isGen(n.type) || n.type === 'video'));
    for (const n of list) {
      if (!nodeById(n.id)) continue;
      try { await ensureLocal(n); } catch (_) { /* 链接已失效就留着，稍后手动处理 */ }
    }
  }

  function syncTag(n) {
    if (!n.tag) return;
    const k = view.k;
    /* 改名输入框自带 _h（接著原标题高度），编辑期间重排不跳 */
    const tagH = n.tag._h || n.tag.offsetHeight || 18;
    /* 标题左边缘和分组框左边对齐（不再缩进 9px 去假装自己是颗胶囊） */
    const sx = view.x + (n.x + 1) * k;
    let top = view.y + n.y * k - 8 - tagH;
    if (top < 74) top = 74;                 // 被顶栏挡住就压到栏下方，绝不重叠
    n.tag.style.left = Math.round(sx) + 'px';
    n.tag.style.top = Math.round(top) + 'px';
    n.tag.style.maxWidth = Math.max(90, n.w * k - 2) + 'px';
  }
  function syncEl(n) {
    n.el.style.left = n.x + 'px';
    n.el.style.top = n.y + 'px';
    n.el.style.width = n.w + 'px';
    n.el.style.height = n.h + 'px';
    syncTag(n);
  }
  function syncAll() {
    state.nodes.forEach(n => { syncEl(n); n.el.classList.toggle('sel', state.sel.has(n.id)); });
    renderEdges();
    $('#empty').classList.toggle('hide', state.nodes.length > 0);
    updateStatus();
  }
  function updateStatus() {
    $('#stCount').textContent = state.nodes.length + ' 节点';
    $('#stMedia').textContent = state.nodes.filter(n => ['image', 'video', 'audio'].includes(n.type)).length + ' 媒体';
    $('#stLink').textContent = state.edges.length + ' 连线';
    $('#empty').classList.toggle('hide', state.nodes.length > 0);
  }

  /* ============================================================ 连线 */
  const outPos = n => ({ x: n.x + n.w, y: n.y + n.h / 2 });
  const inPos = n => ({ x: n.x, y: n.y + n.h / 2 });

  function curve(a, b) {
    const acx = a.x + a.w / 2, acy = a.y + a.h / 2;
    const bcx = b.x + b.w / 2, bcy = b.y + b.h / 2;
    const overlapX = Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x);
    const overlapY = Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y);

    /* 上下关系（水平区间重叠）：纵向短连 */
    if (Math.abs(bcx - acx) < 36 || overlapX > Math.min(a.w, b.w) * 0.55) {
      if (bcy >= acy) {
        const y1 = a.y + a.h, y2 = b.y;
        const dy = Math.max(24, Math.abs(y2 - y1) * 0.45);
        return `M${acx},${y1} C${acx},${y1 + dy} ${bcx},${y2 - dy} ${bcx},${y2}`;
      }
      const y1 = a.y, y2 = b.y + b.h;
      const dy = Math.max(24, Math.abs(y1 - y2) * 0.45);
      return `M${acx},${y1} C${acx},${y1 - dy} ${bcx},${y2 + dy} ${bcx},${y2}`;
    }

    /* 左右关系 */
    const y1 = acy, y2 = bcy;
    if (bcx > acx) {
      const x1 = a.x + a.w, x2 = b.x;
      const dx = Math.max(46, Math.abs(x2 - x1) * 0.45);
      return `M${x1},${y1} C${x1 + dx},${y1} ${x2 - dx},${y2} ${x2},${y2}`;
    }
    /* 反向：从左侧出、进目标右侧，避免穿过卡片 */
    const x1 = a.x, x2 = b.x + b.w;
    const dx = Math.max(40, Math.min(96, Math.abs(x1 - x2) * 0.45));
    return `M${x1},${y1} C${x1 - dx},${y1} ${x2 + dx},${y2} ${x2},${y2}`;
  }

  /* 两点之间的临时曲线（拖拽连线时用） */
  function curvePt(a, b) {
    const dx = Math.max(46, Math.abs(b.x - a.x) * 0.45);
    return `M${a.x},${a.y} C${a.x + dx},${a.y} ${b.x - dx},${b.y} ${b.x},${b.y}`;
  }

  /* ---------- 缠绕类特效的几何 ----------
     沿贝塞尔采样，再按法线方向做偏移：锯齿＝闪电电弧，正弦＝藤蔓缠绕。
     线圈必须跟着节点位置实时重算，所以放在 updateEdge 里。 */
  function cubicOf(a, b) {
    const m = curve(a, b).match(/-?\d+(?:\.\d+)?/g).map(Number);
    return [{ x: m[0], y: m[1] }, { x: m[2], y: m[3] },
      { x: m[4], y: m[5] }, { x: m[6], y: m[7] }];
  }
  function cubicPts(p0, p1, p2, p3, n) {
    const out = [];
    for (let i = 0; i <= n; i++) {
      const t = i / n, u = 1 - t;
      const a = u * u * u, b = 3 * u * u * t, c = 3 * u * t * t, e = t * t * t;
      out.push({ x: a * p0.x + b * p1.x + c * p2.x + e * p3.x,
        y: a * p0.y + b * p1.y + c * p2.y + e * p3.y });
    }
    return out;
  }
  function pathLen(pts) {
    let L = 0;
    for (let i = 1; i < pts.length; i++) L += Math.hypot(pts[i].x - pts[i - 1].x, pts[i].y - pts[i - 1].y);
    return L;
  }
  function normalsOf(pts) {
    return pts.map((p, i) => {
      const a = pts[Math.max(0, i - 1)], b = pts[Math.min(pts.length - 1, i + 1)];
      const dx = b.x - a.x, dy = b.y - a.y, L = Math.hypot(dx, dy) || 1;
      return { nx: -dy / L, ny: dx / L };
    });
  }
  const toD = pts => pts.map((p, i) =>
    (i ? 'L' : 'M') + p.x.toFixed(1) + ',' + p.y.toFixed(1)).join('');
  const seedOf = s => [...String(s)].reduce((a, c) => a + c.charCodeAt(0), 0) % 97;

  /* ---- 带状路径：沿法线左右各偏 w(t)，得到一条有粗细变化的实体线 ----
     光靠 stroke 是做不出「根粗梢细」的，必须自己拼轮廓。 */
  function ribbonD(pts, wOf) {
    const nor = normalsOf(pts), N = pts.length - 1, L = [], R = [];
    for (let i = 0; i <= N; i++) {
      const w = Math.max(0.3, wOf(pts[i].gt === undefined ? i / N : pts[i].gt));
      L.push({ x: pts[i].x + nor[i].nx * w, y: pts[i].y + nor[i].ny * w });
      R.push({ x: pts[i].x - nor[i].nx * w, y: pts[i].y - nor[i].ny * w });
    }
    R.reverse();
    return toD(L) + toD(R).replace('M', 'L') + 'Z';
  }

  /* ---- 电弧：三角波绕线 + 高频抖动，两端收拢贴回节点 ----
     ph 是闪烁相位，每隔一会儿换一次，电弧的锯齿就会重新抖，看起来才像放电。 */
  function arcPts(pts, amp, seed, turns, ph) {
    const N = pts.length - 1, nor = normalsOf(pts), out = [];
    const K = Math.max(56, Math.min(200, Math.round(pts.length * 0.95)));
    const rnd = (i, k) => {
      const s = Math.sin((i + seed * 3.1 + (ph || 0) * 11.7) * (12.9898 + k * 0.7351)) * 43758.5453;
      return s - Math.floor(s);
    };
    for (let j = 0; j <= K; j++) {
      const t = j / K, i = Math.round(t * N);
      const taper = Math.pow(Math.sin(Math.PI * t), 0.26);
      const tri = Math.asin(Math.sin(t * Math.PI * 2 * turns)) * 0.6366;  /* -1..1 三角波 */
      const o = amp * (tri * 0.88 + (rnd(j, 1) - 0.5) * 0.34) * taper;
      const al = (rnd(j, 2) - 0.5) * 1.2 * taper;   /* 沿切线抖一点，锯齿才不会像折纸 */
      const tx = -nor[i].ny, ty = nor[i].nx;
      out.push({
        x: pts[i].x + nor[i].nx * o + tx * al,
        y: pts[i].y + nor[i].ny * o + ty * al,
        gt: t,                                    /* 全局进度，分段后粗细仍连续 */
        s: Math.sin(t * Math.PI * 2 * turns)      /* 正=绕到缆前面，负=绕到后面 */
      });
    }
    return out;
  }

  /* 把电弧按「前面 / 后面」切成若干连续段 —— 后面那圈要暗下去才有立体感 */
  function runsOf(arc, front) {
    const res = [];
    let cur = [];
    for (const p of arc) {
      const ok = front ? (p.s === undefined || p.s >= 0) : p.s < 0;
      if (ok) cur.push(p);
      else if (cur.length) { if (cur.length > 2) res.push(cur); cur = []; }
    }
    if (cur.length > 2) res.push(cur);
    return res;
  }
  const ribbonOfRuns = (rs, w) => rs.map(r => ribbonD(r, w)).join('');
  const dOfRuns = rs => rs.map(r => toD(r)).join('');

  /* ---- 分叉：从主干甩出几条短枝，这是「电」最关键的一笔 ---- */
  function branchD(arc, amp, seed, n) {
    let d = '';
    const rnd = i => {
      const s = Math.sin(i * 24.13 + seed * 9.7) * 43758.5453;
      return s - Math.floor(s);
    };
    for (let b = 0; b < n; b++) {
      const t = 0.14 + (0.7 * (b + 0.5)) / n + (rnd(b) - 0.5) * 0.05;
      const i = Math.max(1, Math.min(arc.length - 2, Math.round(t * (arc.length - 1))));
      const p = arc[i], q = arc[i + 1];
      const dx = q.x - p.x, dy = q.y - p.y, L = Math.hypot(dx, dy) || 1;
      const nx = -dy / L, ny = dx / L, side = b % 2 ? 1 : -1;
      const len = amp * (0.55 + rnd(b + 4) * 0.7);
      let d2 = '';
      for (let s = 1; s <= 3; s++) {
        const k = s / 3;
        const jx = (rnd(b * 7 + s) - 0.5) * len * 0.8 * (1 - k);
        const X = p.x + nx * side * len * k + (dx / L) * len * 0.42 * k + nx * jx;
        const Y = p.y + ny * side * len * k + (dy / L) * len * 0.42 * k + ny * jx;
        d2 += 'L' + X.toFixed(1) + ',' + Y.toFixed(1);
      }
      d += 'M' + p.x.toFixed(1) + ',' + p.y.toFixed(1) + d2;
    }
    return d;
  }

  /* ---- 火星：绕着电弧飘的点，用短线段 + 圆头画成圆点 ---- */
  function sparkD(arc, amp, seed) {
    let d = '';
    const rnd = i => {
      const s = Math.sin(i * 41.7 + seed * 5.9) * 43758.5453;
      return s - Math.floor(s);
    };
    for (let k = 0; k < 11; k++) {
      const i = Math.round((0.05 + rnd(k) * 0.9) * (arc.length - 1));
      const p = arc[i] || arc[0];
      const a = rnd(k + 20) * Math.PI * 2;
      const r = amp * (0.45 + rnd(k + 40) * 0.95);
      const X = p.x + Math.cos(a) * r, Y = p.y + Math.sin(a) * r;
      d += 'M' + X.toFixed(1) + ',' + Y.toFixed(1) + 'h.01';
    }
    return d;
  }

  /* ---- 藤蔓：正弦绕线；phase 给 π 就是另一边，两条叠一起像编起来的 ---- */
  function vinePts(pts, amp, turns, phase) {
    const N = pts.length - 1, nor = normalsOf(pts), out = [];
    for (let i = 0; i <= N; i++) {
      const t = i / N;
      const taper = Math.pow(Math.sin(Math.PI * t), 0.22);
      const th = t * Math.PI * 2 * turns + 0.5 * Math.sin(t * 7.3) + (phase || 0);
      const o = amp * Math.sin(th) * taper;
      out.push({ x: pts[i].x + nor[i].nx * o, y: pts[i].y + nor[i].ny * o });
    }
    return out;
  }

  /* 叶片：长在藤身的波峰上（真的藤就是从节点处冒叶），左右交替、叶尖顺流向 */
  const LEAF_D = 'M0,0C2.2,-2.5 6.4,-3.5 10.2,-2.9'
    + 'C12.6,-2.5 13.9,-1.1 14.3,0C13.3,1.6 11,2.5 8.2,2.5'
    + 'C4.8,2.5 1.8,1.5 0,0Z';
  function vineLeaves(pts, vine, turns, seed) {
    const N = pts.length - 1, nor = normalsOf(pts), out = [];
    const rnd = i => {
      const s = Math.sin(i * 17.31 + seed * 6.7) * 43758.5453;
      return s - Math.floor(s);
    };
    const peaks = Math.max(4, Math.min(11, Math.round(turns * 2)));
    for (let k = 0; k < peaks; k++) {
      const t = (0.25 + k * 0.5) / turns;
      if (t <= 0.03 || t >= 0.97) continue;
      const i = Math.round(t * N);
      const p = vine[i] || pts[i], nn = nor[i];
      const side = k % 2 ? 1 : -1;
      const base = Math.atan2(nn.ny, nn.nx) * 180 / Math.PI + (side > 0 ? 0 : 180);
      out.push({
        x: p.x, y: p.y,
        deg: base + (k % 2 ? 26 : -20) + (rnd(k) - 0.5) * 16,
        s: 1.0 + rnd(k + 9) * 0.62
      });
    }
    return out;
  }


  function edgeEl(id) {
    let g = edgeEls.get(id);
    if (g) return g;
    g = document.createElementNS(NS, 'g');
    g.dataset.id = id;
    const hit = document.createElementNS(NS, 'path');
    hit.setAttribute('class', 'edge-hit');
    /* 三层：外发光（glow）→ 实线（line）→ 流动外壳（flow / flow2） */
    const glow = document.createElementNS(NS, 'path');
    glow.setAttribute('class', 'edge-glow');
    const line = document.createElementNS(NS, 'path');
    line.setAttribute('class', 'edge-line');
    line.setAttribute('marker-end', 'url(#arw)');
    const flow = document.createElementNS(NS, 'path');
    flow.setAttribute('class', 'edge-flow');
    const flow2 = document.createElementNS(NS, 'path');
    flow2.setAttribute('class', 'edge-flow2');
    /* 缠绕层：实体线体 / 高光 / 叶片 / 分叉 / 火星 */
    const bed = document.createElementNS(NS, 'path');
    bed.setAttribute('class', 'edge-bed');
    const back = document.createElementNS(NS, 'path');
    back.setAttribute('class', 'edge-back');
    const coil = document.createElementNS(NS, 'path');
    coil.setAttribute('class', 'edge-coil');
    const core = document.createElementNS(NS, 'path');
    core.setAttribute('class', 'edge-core');
    const coil2 = document.createElementNS(NS, 'path');
    coil2.setAttribute('class', 'edge-coil2');
    const coil3 = document.createElementNS(NS, 'path');
    coil3.setAttribute('class', 'edge-coil3');
    const branch = document.createElementNS(NS, 'path');
    branch.setAttribute('class', 'edge-branch');
    const spark = document.createElementNS(NS, 'path');
    spark.setAttribute('class', 'edge-spark');
    const wrap = document.createElementNS(NS, 'g');
    wrap.setAttribute('class', 'edge-leaves');
    for (let i = 0; i < 12; i++) {
      const leaf = document.createElementNS(NS, 'path');
      leaf.setAttribute('class', 'edge-leaf');
      wrap.appendChild(leaf);
    }
    g.append(bed, hit, glow, line, flow, flow2, back, coil, core, coil2, coil3, branch, spark, wrap);
    svg.appendChild(g);
    edgeEls.set(id, g);
    return g;
  }

  const FX_CLASSES = ['fx-e', 'fx-c', 'fx-h', 'fx-s', 'fx-p',
    'fx-u', 'fx-x', 'fx-b', 'fx-g', 'fx-l', 'fx-v'];

  /* ---------- 画质分级 ----------
     闪电/藤蔓用的是多层辉光 + 每次移动都重算几何，连线一多就吃不消。
     自动档：连线 > 70 条、或同时点亮 > 12 条时，砍掉辉光层/分叉/火星，只留线体。 */
  function flowCount() {
    const sel = state.sel;
    if (!state.selEdge && !sel.size) return 0;
    let n = 0;
    for (const e of state.edges) {
      if (e.id === state.selEdge || sel.has(e.from) || sel.has(e.to)) n++;
    }
    return n;
  }
  let qLow = null;
  function qualLow() {
    if (PREF.motion === 0) return true;
    if (PREF.qual === 'low') return true;
    if (PREF.qual === 'high') return false;
    return state.edges.length > 70 || state.nodes.length > 90 || flowCount() > 12;
  }
  function applyQual(low) {
    if (low === qLow) return;
    qLow = low;
    document.documentElement.classList.toggle('q-low', low);
    PREF._low = low ? 1 : 0;
  }

  /* ---- 缩放 LOD ----
     缩到看全局时，缠绕层/辉光/闪烁在屏幕上只剩几个像素，却还在每次移动重算几何。
     分三档：0 全量；1 砍缠绕与辉光；2 只留一条直线和命中区。
     先做这一层，完整视野裁剪（只渲染可见节点）留到下一步。 */
  let lodNow = 0;
  function applyLod() {
    const t = view.k < 0.25 ? 2 : view.k < 0.5 ? 1 : 0;
    if (t === lodNow) return;
    lodNow = t;
    document.documentElement.classList.toggle('lod-1', t >= 1);
    document.documentElement.classList.toggle('lod-2', t >= 2);
    state.edges.forEach(e => { try { updateEdge(e); } catch (_) {} });
  }

  /* 缠绕类：线圈几何随节点位置重算，只在用到时才计算，省开销 */
  function paintCoil(g, a, b, cur, ph) {
    if (lodNow >= 1) return;   // 缩小时这些层已被 CSS 隐藏，别再算几何
    const coil = g.querySelector('.edge-coil');
    const coil2 = g.querySelector('.edge-coil2');
    const coil3 = g.querySelector('.edge-coil3');
    const branch = g.querySelector('.edge-branch');
    const spark = g.querySelector('.edge-spark');
    const glow = g.querySelector('.edge-glow');
    const leaves = [...g.querySelectorAll('.edge-leaf')];
    const low = qualLow();
    if (cur === 'fx-l' || cur === 'fx-v') applyQual(low);
    if (cur !== 'fx-l' && cur !== 'fx-v') {
      if (coil.dataset.on !== '0') {
        coil.dataset.on = '0';
        [coil, coil2, coil3, branch, spark].forEach(p => p.setAttribute('d', ''));
        g.querySelector('.edge-back').setAttribute('d', '');
        g.querySelector('.edge-core').setAttribute('d', '');
        g.querySelector('.edge-bed').setAttribute('d', '');
        leaves.forEach(l => l.setAttribute('d', ''));
        g.style.removeProperty('--flk');
      }
      return;
    }
    coil.dataset.on = '1';
    const [p0, p1, p2, p3] = cubicOf(a, b);
    const pts = cubicPts(p0, p1, p2, p3, low ? 54 : 112);
    const len = pathLen(pts);
    const amp = Math.min(12, Math.max(5.5, len * 0.03));
    const seed = seedOf(g.dataset.id || 'e');

    if (cur === 'fx-l') {
      const turns = Math.max(3, Math.min(14, Math.round(len / 54)));
      const arc = arcPts(pts, amp, seed, turns, ph || 0);
      const dd = toD(arc);
      const wMain = t => 0.55 + 0.95 * Math.pow(Math.sin(Math.PI * t), 0.4);
      const front = runsOf(arc, true), behind = runsOf(arc, false);
      /* 线体：中间厚、两头尖；绕过缆后背面的那几段单独画，压暗 */
      g.querySelector('.edge-back').setAttribute('d', low ? dOfRuns(behind)
        : ribbonOfRuns(behind, t => 0.45 + 0.8 * Math.pow(Math.sin(Math.PI * t), 0.4)));
      g.querySelector('.edge-core').setAttribute('d', dOfRuns(front));
      coil.setAttribute('d', low ? dOfRuns(front) : ribbonOfRuns(front, wMain));
      coil2.setAttribute('d', '');
      coil3.setAttribute('d', dd);
      branch.setAttribute('d', low ? '' : branchD(arc, amp * 0.9, seed, 4));
      spark.setAttribute('d', low ? '' : sparkD(arc, amp, seed));
      leaves.forEach(l => l.setAttribute('d', ''));
      glow.setAttribute('d', dd);
      g.querySelector('.edge-bed').setAttribute('d', dd);
    } else {
      g.querySelector('.edge-back').setAttribute('d', '');
      g.querySelector('.edge-core').setAttribute('d', '');
      g.querySelector('.edge-bed').setAttribute('d', '');
      const turns = Math.max(3, Math.min(9, len / 68));
      const main = vinePts(pts, amp * 1.05, turns, 0);
      const shine = vinePts(pts, amp * 1.05, turns, 0);
      /* 主藤：根部粗、梢头细；背面那条细一圈，两条交错就像绕在线上 */
      coil.setAttribute('d', low ? toD(main)
        : ribbonD(main, t => Math.max(0.35, (3.7 - 3.1 * t) * Math.pow(Math.sin(Math.PI * t), 0.14))));
      /* 高光：沿藤身偏内侧的一条细带，做出圆柱感 */
      coil2.setAttribute('d', low ? ''
        : ribbonD(shine.map(p => ({ x: p.x, y: p.y })), t => Math.max(0.16, (1.25 - 0.95 * t) * Math.pow(Math.sin(Math.PI * t), 0.16))));
      coil3.setAttribute('d', toD(main));
      branch.setAttribute('d', '');
      spark.setAttribute('d', '');
      const lv = vineLeaves(pts, main, turns, seed);
      leaves.forEach((l, i) => {
        const L = lv[i];
        if (!L) { l.setAttribute('d', ''); return; }
        l.setAttribute('d', LEAF_D);
        l.setAttribute('transform',
          `translate(${L.x.toFixed(1)},${L.y.toFixed(1)}) rotate(${L.deg.toFixed(0)}) scale(${L.s.toFixed(2)})`);
      });
      glow.setAttribute('d', toD(main));
    }
    g.style.removeProperty('--flk');
  }

  /* 电弧闪烁：每 0.12 秒换一次相位，锯齿重新抖 —— 这是「像电」的关键一帧
     只在真的点亮着闪电时才跑，且页面隐藏、低画质时自动停。 */
  let flkPh = 0;
  function flickTick() {
    if (document.hidden || PREF.motion === 0 || lodNow >= 1) return;
    const gs = document.querySelectorAll('.edges g.fx-l.flow');
    if (!gs.length || qualLow()) return;
    flkPh = (flkPh + 7) % 233;
    gs.forEach(g => {
      const e = state.edges.find(x => x.id === g.dataset.id);
      if (!e) return;
      const a = nodeById(e.from), b = nodeById(e.to);
      if (!a || !b) return;
      paintCoil(g, a, b, 'fx-l', flkPh);
      g.style.setProperty('--flk', (0.74 + Math.random() * 0.26).toFixed(2));
    });
  }
  setInterval(flickTick, 120);

  function updateEdge(e) {
    const g = edgeEl(e.id);
    const active = state.selEdge === e.id;
    /* 选中这条线本身，或选中它的任一端点 → 实线 + 流动光效 */
    const flowing = active || (state.sel.size > 0 && (state.sel.has(e.from) || state.sel.has(e.to)));
    g.classList.toggle('sel', active);
    g.classList.toggle('flow', !!flowing);
    const cur = 'fx-' + (PREF.fx || 'e');
    FX_CLASSES.forEach(c => g.classList.toggle(c, flowing && c === cur));
    g.style.setProperty('--fxc', PREF.color || '#5b6bd6');

    const line = g.querySelector('.edge-line');
    line.classList.toggle('ref', e.kind === 'ref');
    /* 重连拖拽中这条线先藏起来，由临时线代替 */
    if (relink && relink.edgeId === e.id) { g.style.display = 'none'; return; }
    const a = nodeById(e.from), b = nodeById(e.to);
    if (!a || !b) { g.style.display = 'none'; return; }
    g.style.display = '';
    /* 极小缩放：两端之间画直线就行，屏幕上看不出曲线差别 */
    const d = lodNow >= 2
      ? 'M' + (a.x + a.w).toFixed(1) + ',' + (a.y + a.h / 2).toFixed(1)
        + 'L' + b.x.toFixed(1) + ',' + (b.y + b.h / 2).toFixed(1)
      : curve(a, b);
    g.querySelectorAll('.edge-hit,.edge-glow,.edge-line,.edge-flow,.edge-flow2')
      .forEach(p => p.setAttribute('d', d));
    paintCoil(g, a, b, flowing ? cur : '');
  }

  function renderEdges() {
    const alive = new Set(state.edges.map(e => e.id));
    edgeEls.forEach((g, id) => { if (!alive.has(id)) { g.remove(); edgeEls.delete(id); } });
    state.edges.forEach(updateEdge);
  }
  function updateEdgesOf(n) {
    state.edges.forEach(e => { if (e.from === n.id || e.to === n.id) updateEdge(e); });
  }

  function addEdge(from, to, kind = 'link', silent = false) {
    if (!from || !to || from === to) return null;
    if (state.edges.some(e => e.from === from && e.to === to)) return null;
    const e = { id: uid('e'), from, to, kind };
    state.edges.push(e);
    updateEdge(e);
    updateStatus();
    if (!silent) { commit(); scheduleSave(); }
    return e;
  }
  function removeEdge(id, silent = false) {
    const e = state.edges.find(x => x.id === id);
    state.edges = state.edges.filter(x => x.id !== id);
    const g = edgeEls.get(id);
    if (g) { g.remove(); edgeEls.delete(id); }
    if (state.selEdge === id) state.selEdge = null;
    /* 删掉一条参考线，等于取消这次引用 */
    if (e && e.kind === 'ref') {
      const t = nodeById(e.to);
      if (t) {
        t.refs = (t.refs || []).filter(r => r.id !== e.from);
        syncRefs(t);
      }
    }
    updateStatus();
    if (!silent) { commit(); scheduleSave(); }
  }
  function selectEdge(id) {
    state.selEdge = id;
    selectOnly(null);
    const ae = document.activeElement;
    if (ae && (ae.tagName === 'TEXTAREA' || ae.tagName === 'INPUT')) ae.blur();
    state.edges.forEach(updateEdge);
  }

  /* ---------------- 连线右键：重连 / 删除 ----------------
     重连是「拖拽式」：选完后这一端从节点上断开，一条临时线跟着鼠标走，
     拖到任意节点上松手即改连；点空白处或 Esc 取消，原来的线原样还原。 */
  const nodeLabel = n => (n.name || TYPENAME[n.type] || GEN_LABEL[n.type] || '节点').slice(0, 28);

  /* 引用关系以 ref 连线为准，重连之后按边重建一次 */
  function rebuildRefs(t) {
    if (!t || !isGen(t.type)) return;
    const srcs = state.edges.filter(e => e.to === t.id && e.kind === 'ref')
      .map(e => nodeById(e.from)).filter(Boolean);
    t.refs = srcs.map(s => ({ id: s.id, name: s.name || '未命名', type: s.type }));
    syncRefs(t);
  }

  const TIP_KEY = 'canvas.relinkTipOff';
  function showRelinkTip() {
    let off = false;
    try { off = localStorage.getItem(TIP_KEY) === '1'; } catch (_) {}
    if (off) return;
    const el = $('#relinkTip');
    if (!el) return;
    el.classList.add('on');
    clearTimeout(showRelinkTip._t);
    showRelinkTip._t = setTimeout(() => el.classList.remove('on'), 7000);
  }
  function hideRelinkTip() {
    const el = $('#relinkTip');
    if (el) el.classList.remove('on');
    clearTimeout(showRelinkTip._t);
  }

  function relinkAnchorPos() {
    const a = relink.anchor;
    return relink.side === 'from' ? inPos(a) : outPos(a);
  }
  function relinkPathTo(pt) {
    const anchor = relinkAnchorPos();
    return relink.side === 'to' ? curvePt(anchor, pt) : curvePt(pt, anchor);
  }

  function startRelink(edgeId, side) {
    const ed = state.edges.find(x => x.id === edgeId);
    if (!ed || relink) return;
    const anchor = nodeById(side === 'from' ? ed.to : ed.from);
    const loose = nodeById(side === 'from' ? ed.from : ed.to);
    if (!anchor) { toast('这条线的另一端已经不在了'); return; }

    const temp = document.createElementNS(NS, 'path');
    temp.setAttribute('class', 'edge-line temp');
    temp.setAttribute('marker-end', 'url(#arw)');
    svg.appendChild(temp);

    relink = { edgeId, side, temp, anchor, target: null, loose };
    canvas.classList.add('relinking');
    /* 先让临时线停在被断开的那一端，之后跟着鼠标 */
    if (loose) {
      const lp = side === 'from' ? outPos(loose) : inPos(loose);
      temp.setAttribute('d', relinkPathTo(lp));
    }
    updateEdge(ed);            // 让原线隐藏
    window.addEventListener('mousemove', onRelinkMove);
    window.addEventListener('mouseup', onRelinkUp);
    showRelinkTip();
  }

  function onRelinkMove(e) {
    if (!relink) return;
    const w = toWorld(e.clientX, e.clientY);
    relink.temp.setAttribute('d', relinkPathTo(w));
    const el = document.elementFromPoint(e.clientX, e.clientY);
    const box = el && el.closest && el.closest('.node');
    const tn = box ? nodeById(box.dataset.id) : null;
    const next = tn && tn.id !== relink.anchor.id ? tn : null;
    if (relink.target && relink.target !== next) relink.target.el.classList.remove('drop');
    relink.target = next;
    if (next) next.el.classList.add('drop');
    canvas.classList.toggle('relinking-over', !!next);
  }

  function onRelinkUp(e) {
    if (!relink) return;
    const hit = relink.target;
    if (hit) finishRelink(hit);
    else cancelRelink(e && e.clientX != null ? e : null);
  }

  function clearRelinkDom() {
    if (!relink) return null;
    const r = relink;
    if (r.target) r.target.el.classList.remove('drop');
    r.temp.remove();
    relink = null;
    canvas.classList.remove('relinking', 'relinking-over');
    window.removeEventListener('mousemove', onRelinkMove);
    window.removeEventListener('mouseup', onRelinkUp);
    hideRelinkTip();
    return r;
  }

  function cancelRelink() {
    const r = clearRelinkDom();
    if (!r) return;
    const ed = state.edges.find(x => x.id === r.edgeId);
    if (ed) updateEdge(ed);        // 还原
    toast('已取消，连线恢复原样');
  }

  function finishRelink(n) {
    const r = clearRelinkDom();
    if (!r) return;
    const ed = state.edges.find(x => x.id === r.edgeId);
    if (!ed) return;
    const oldTarget = nodeById(ed.to);
    const oldFrom = ed.from;
    if (r.side === 'from') ed.from = n.id; else ed.to = n.id;
    if (ed.from === ed.to) { removeEdge(ed.id); toast('起点和终点是同一个节点，这条线删掉了'); return; }
    /* 同一条线不能重复 */
    const dup = state.edges.find(x => x !== ed && x.from === ed.from && x.to === ed.to);
    if (dup) { removeEdge(ed.id); toast('这两个节点已经有连线了'); return; }
    updateEdge(ed);
    updateEdgesOf(n);
    const a = nodeById(ed.from), b = nodeById(ed.to);
    if (a) updateEdgesOf(a);
    if (b) updateEdgesOf(b);
    if (ed.kind === 'ref') { rebuildRefs(oldTarget); rebuildRefs(nodeById(ed.to)); }
    if (oldFrom !== ed.from) rebuildRefs(nodeById(ed.to));
    commit(); scheduleSave();
    toast('已改连：' + nodeLabel(n));
  }

  function openEdgeMenu(id, x, y) {
    const ed = state.edges.find(x => x.id === id);
    if (!ed) return;
    selectEdge(id);
    const a = nodeById(ed.from), b = nodeById(ed.to);
    ctxOpen(x, y, {
      title: ed.kind === 'ref' ? '引用连线' : '连线',
      items: [
        { icon: 'arrow', label: '重连起点', sub: a ? '现在：' + nodeLabel(a) : '未知', kw: 'relink from 重连 起点', act: () => startRelink(id, 'from') },
        { icon: 'arrow', label: '重连终点', sub: b ? '现在：' + nodeLabel(b) : '未知', kw: 'relink to 重连 终点', act: () => startRelink(id, 'to') },
        { icon: 'trash', label: '删除连线', sub: ed.kind === 'ref' ? '同时取消这条引用' : 'Delete', kw: 'delete 删除', act: () => removeEdge(id) }
      ]
    });
  }

  /* --- 拖端口连线 --- */
  let linking = null;
  function startLink(e, n) {
    e.stopPropagation();
    e.preventDefault();
    const a = outPos(n);
    const temp = document.createElementNS(NS, 'path');
    temp.setAttribute('class', 'edge-line temp');
    svg.appendChild(temp);
    linking = { from: n, temp, target: null };
    canvas.classList.add('linking');
    window.addEventListener('mousemove', onLinkMove);
    window.addEventListener('mouseup', onLinkUp);
  }
  function onLinkMove(e) {
    if (!linking) return;
    const w = toWorld(e.clientX, e.clientY);
    linking.temp.setAttribute('d', curvePt(outPos(linking.from), w));
    const el = document.elementFromPoint(e.clientX, e.clientY);
    const t = el && el.closest && el.closest('.node');
    const tn = t && t.dataset.id !== linking.from.id ? nodeById(t.dataset.id) : null;
    if (linking.target && linking.target !== tn) linking.target.el.classList.remove('drop');
    linking.target = tn;
    if (tn) tn.el.classList.add('drop');
  }
  function onLinkUp() {
    if (linking) {
      const { from, target, temp } = linking;
      temp.remove();
      if (target) {
        target.el.classList.remove('drop');
        addEdge(from.id, target.id);
        if (isGen(target.type)) addRef(target, from);
      }
    }
    linking = null;
    canvas.classList.remove('linking');
    window.removeEventListener('mousemove', onLinkMove);
    window.removeEventListener('mouseup', onLinkUp);
  }

  svg.addEventListener('mousedown', e => {
    const g = e.target.closest('g');
    if (!g || !g.dataset.id) return;
    e.stopPropagation();
    selectEdge(g.dataset.id);
  });
  svg.addEventListener('dblclick', e => {
    const g = e.target.closest('g');
    if (g && g.dataset.id) { e.stopPropagation(); removeEdge(g.dataset.id); }
  });

  /* ============================================================ 引用（@） */
  function addRef(n, src) {
    if (!src || src.id === n.id) return false;
    if (!['image', 'genimg', 'video', 'audio'].includes(src.type)) return false;
    if (n.refs.some(r => r.id === src.id)) return false;
    n.refs.push({ id: src.id, name: src.name || '未命名', type: src.type });
    addEdge(src.id, n.id, 'ref', true);
    syncRefs(n);
    updateStatus();
    commit(); scheduleSave();
    return true;
  }
  function removeRef(n, id) {
    const e = state.edges.find(x => x.kind === 'ref' && x.from === id && x.to === n.id);
    if (e) { removeEdge(e.id); return; }        // removeEdge 会同步清掉引用标签
    n.refs = n.refs.filter(r => r.id !== id);
    syncRefs(n);
    commit(); scheduleSave();
  }
  /* 引用编号：同类素材按顺序编号，图片1 / 视频1 / 音频1 */
  function refLabel(refs, i) {
    const r = refs[i];
    const name = r.type === 'image' ? '图片' : r.type === 'video' ? '视频' : '音频';
    let k = 0;
    for (let j = 0; j <= i; j++) if (refs[j].type === r.type) k++;
    return name + k;
  }

  /* ---------- 素材缩略图条（编号 + 删除 + 追加） ---------- */
  function renderStrip(n) {
    const strip = n._strip;
    if (!strip) return;
    strip.innerHTML = '';
    const m = modeOf(n);
    const frameId = frameOf(n);
    /* 参考模式：前 N 张图片全部生效（N 按模型上限，HappyWan 50、其余 9）；
       视频素材只在 ref 模式发（最多 3 段）；首帧只认被点中的那张 */
    const liveIds = m === 'ref'
      ? imgRefsOf(n).slice(0, refCapOf(n)).map(r => r.id)
      : m === 'first' && frameId ? [frameId] : [];
    const liveVidIds = m === 'ref'
      ? (n.refs || []).filter(r => {
          const s = nodeById(r.id);
          return s && s.type === 'video';
        }).slice(0, 3).map(r => r.id)
      : [];
    (n.refs || []).forEach((r, i) => {
      const src = nodeById(r.id);
      const d = document.createElement('div');
      const on = liveIds.indexOf(r.id) >= 0 || liveVidIds.indexOf(r.id) >= 0;
      const isVid = r.type === 'video';
      d.className = 'thumb' + (on ? (m === 'first' ? ' frame' : ' on') : '');
      d.title = refLabel(n.refs, i) + ' · ' + (r.name || '') +
        (on ? (m === 'first' ? '（当前首帧）'
              : (isVid ? '（会作为参考视频发给模型）' : '（会作为参考图发给模型）'))
            : '（不生效）');
      if (isPic(src)) {
        const im = document.createElement('img');
        im.src = src.src; im.alt = ''; im.draggable = false;
        d.appendChild(im);
      } else {
        const ic = document.createElement('span');
        ic.className = 'ic';
        ic.innerHTML = r.type === 'video' ? ICO.video : r.type === 'audio' ? ICO.audio : ICO.image;
        d.appendChild(ic);
      }
      const num = document.createElement('b');
      num.className = 'num';
      num.textContent = i + 1;
      const x = document.createElement('button');
      x.type = 'button'; x.className = 'x'; x.textContent = '×'; x.title = '移除引用';
      x.addEventListener('mousedown', ev => ev.stopPropagation());
      x.addEventListener('click', ev => { ev.stopPropagation(); removeRef(n, r.id); });
      d.append(num, x);
      /* 首帧模式下可以点选「哪张当第一帧」 */
      if (m === 'first' && isPic(src)) {
        const fr = document.createElement('button');
        fr.type = 'button';
        fr.className = 'fr';
        fr.textContent = '首帧';
        fr.title = r.id === frameId ? '取消首帧（改成纯文字生成）' : '用这张图当视频第一帧';
        fr.addEventListener('mousedown', ev => ev.stopPropagation());
        fr.addEventListener('click', ev => {
          ev.stopPropagation();
          const was = frameOf(n) === r.id;
          n.frameRef = was ? 'none' : r.id;
          commit(); scheduleSave();
          renderStrip(n); syncFrame(n);
          toast(was ? '已取消首帧（这次是纯文字生成）' : ('已设为首帧：' + (r.name || '')));
        });
        d.appendChild(fr);
      }
      d.addEventListener('mousedown', ev => ev.stopPropagation());
      d.addEventListener('click', ev => { ev.stopPropagation(); focusNode(r.id); });
      strip.appendChild(d);
    });
    const add = document.createElement('div');
    add.className = 'thumb add';
    add.title = '添加参考素材（上传本地文件 / 从画布选）';
    add.textContent = '＋';
    add.addEventListener('mousedown', ev => ev.stopPropagation());
    add.addEventListener('click', ev => { ev.stopPropagation(); openRefMenu(n, add); });
    strip.appendChild(add);
    syncFrame(n);
  }

  /* 「＋」是参考素材的唯一入口：本地上传、从画布挑，两条路都收在这里。
     节点顶部工具栏因此不再需要「上传」「画布参考」两个按钮。
     名字别叫 openAddMenu —— 那是画布右键的「添加节点」菜单，重名会被后者盖掉。 */
  function openRefMenu(n, anchor) {
    const b = anchor.getBoundingClientRect();
    ctxOpen(Math.round(b.left), Math.round(b.bottom + 6), {
      title: '添加参考',
      items: [
        {
          icon: 'upload', label: '上传本地文件',
          sub: '图片 / 视频 / 音频，可一次多选',
          act: () => uploadInto(n)
        },
        {
          icon: 'image', label: '从画布选素材',
          sub: '把画布上已有的素材加进参考',
          act: () => openPicker(n, anchor)
        }
      ]
    });
  }

  /* 上传进来的东西落在节点左下角、同时直接挂成本节点的参考 */
  function uploadInto(n) {
    pickerCtx = { at: { x: Math.round(n.x - n.w - 40), y: Math.round(n.y) }, refFor: n, accept: '' };
    picker.accept = 'image/*,video/*,audio/*';
    picker.click();
  }

  /* 首帧：显式指定优先，否则取第一张图片引用；frameRef='none' 表示明确不要首帧 */
  function frameOf(n) {
    if (n.frameRef === 'none') return '';
    const refs = n.refs || [];
    const usable = r => {
      const s = nodeById(r.id);
      return s && s.type === 'image' && s.src;
    };
    if (n.frameRef) {
      const hit = refs.find(r => r.id === n.frameRef);
      if (hit && usable(hit)) return n.frameRef;
    }
    const first = refs.find(usable);
    return first ? first.id : '';
  }

  /* 能真正发给模型的图片引用（本地文件已存在） */
  /* 素材卡（genimg）也是图：只要节点上有图就算，不按节点类型卡 */
  function isPic(n) {
    return !!n && (n.type === 'image' || n.type === 'genimg') && !!n.src;
  }

  function imgRefsOf(n) {
    return (n.refs || []).filter(r => {
      const s = nodeById(r.id);
      return isPic(s);
    });
  }

  /* 生成模式：参考图（reference_images）/ 首帧（first_frame_url）/ 纯文字 */
  function modeOf(n) {
    let m;
    const hasVid = (n.refs || []).some(r => {
      const s = nodeById(r.id);
      return s && s.type === 'video';
    });
    if (n.genMode === 'ref' || n.genMode === 'first' || n.genMode === 'text') m = n.genMode;
    else m = (imgRefsOf(n).length || hasVid) ? 'ref' : 'text';
    /* 这条线路被确认不吃图（cfg.modes 里只有 text）：挂着图也按纯文字走，
       省得提交后被上游一句「不支持参数」顶回来。 */
    if (m !== 'text' && !canModeOf(n, m)) m = 'text';
    return m;
  }

  /* 这次真正会发出去的图片文件名，顺序即 图1、图2…… */
  function sentImages(n) {
    const m = modeOf(n);
    if (m === 'text') return [];
    if (m === 'first') {
      const id = frameOf(n);
      const s = id ? nodeById(id) : null;
      return s && s.src ? [String(s.src).split('/').pop()] : [];
    }
    return imgRefsOf(n).slice(0, refCapOf(n)).map(r => String(nodeById(r.id).src).split('/').pop());
  }

  /* 这次真正会发出去的参考视频文件名（只有 ref 模式才发；首帧模式与参考视频互斥）。
     Seedance 2.0 / H3-30s 上限 3 段、总时长 ≤15 秒。 */
  function sentVideos(n) {
    if (modeOf(n) !== 'ref') return [];
    const out = [];
    for (const r of (n.refs || [])) {
      const s = nodeById(r.id);
      if (!s || s.type !== 'video' || !s.src) continue;
      const nm = String(s.src).split('/').pop();
      if (nm && out.indexOf(nm) < 0) out.push(nm);
      if (out.length >= vidCapOf(n)) break;
    }
    return out;
  }

  function frameSrcName(n) {
    const id = frameOf(n);
    if (!id) return '';
    const s = nodeById(id);
    if (!s || !s.src) return '';
    return String(s.src).split('/').pop();
  }

  /* 模式条：参考图 / 首帧 + 这次到底喂了什么给模型 */
  function syncFrame(n) {
    const bar = n._fhint;
    if (!bar) return;
    const m = modeOf(n);
    const imgs = imgRefsOf(n);
    const sent = sentImages(n);
    bar.classList.toggle('off', m === 'text' ||
      (!sent.length && !(m === 'ref' && sentVideos(n).length)));
    bar.innerHTML = '';

    const chips = document.createElement('span');
    chips.className = 'modes';
    const ms = lineModesOf(n);
    [['ref', '参考图'], ['first', '首帧']].forEach(([k, label]) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'mchip' + (m === k ? ' on' : '');
      b.textContent = label;
      /* 这条线路被上游确认只吃纯文字：按钮直接锁掉，别让人点了才失败 */
      if (ms.indexOf(k) < 0) {
        b.disabled = true;
        b.classList.add('dis');
        b.style.opacity = '0.4';
        b.style.cursor = 'not-allowed';
        b.title = '这条线路只支持文生视频，参考图 / 首帧发不过去。'
          + '要图生视频，换一条支持参考图的线路（MiniMax-H3、Seedance 2.0）。';
        b.addEventListener('mousedown', e => e.stopPropagation());
        chips.appendChild(b);
        return;
      }
      b.title = k === 'ref'
        ? '把图片作为「参考」发给模型：人物长相、服装、场景照图来，画面按你的描述重新生成'
        : '把这张图当作视频的第一帧，画面从它开始';
      b.addEventListener('mousedown', e => e.stopPropagation());
      b.addEventListener('click', e => {
        e.stopPropagation();
        if (k === 'first') { if (!imgs.length) { toast('先引用至少一张图片'); return; } }
        else if (!imgs.length && !sentVideos(n).length) { toast('先引用至少一张图片或一段视频'); return; }
        if (m === k) return;
        n.genMode = k;
        n._warm = true;
        commit(); scheduleSave();
        renderStrip(n); syncFrame(n);
        toast(k === 'ref' ? ('已切换：参考图模式（' + Math.min(imgs.length, 9) + ' 张' +
            (sentVideos(n).length ? ' / ' + sentVideos(n).length + ' 段视频' : '') + '）')
          : '已切换：首帧模式（只发第 1 张）');
      });
      chips.appendChild(b);
    });
    bar.appendChild(chips);

    const info = document.createElement('span');
    info.className = 'fn';
    if (onlyTextOf(n)) {
      info.className = 'fn warn';
      info.textContent = '仅文生视频 · 图片不发送';
      bar.title = '这条线路的分组只上架了文生视频：参考图 / 首帧发过去会被上游拒绝。'
        + '要照着图生成，换一条支持参考图的线路（MiniMax-H3、Seedance 2.0），'
        + '或把这枚令牌换到支持多模态的分组。';
    } else if (!imgs.length) {
      const vids = m === 'ref' ? sentVideos(n) : [];
      if (vids.length) {
        info.textContent = '参考视频 ' + vids.length + ' 段';
        bar.title = '这 ' + vids.length + ' 段视频会作为参考视频（reference_video）提交：'
          + '运镜、节奏、风格照它来。上限 ' + vidCapOf(n) + ' 段'
          + (vidCapOf(n) > 3 ? '（万相全模态参考，视频不限总时长）。' : '、总时长 ≤15 秒。');
      } else {
        info.className = 'fn muted';
        info.textContent = '未引用图片 · 纯文字生成';
      }
    } else if (m === 'ref') {
      const capR = refCapOf(n);
      const n2 = Math.min(imgs.length, capR);
      const vids = sentVideos(n);
      const labels = imgs.slice(0, capR).map((r, i) => '图' + (i + 1));
      info.textContent = '参考 ' + n2 + ' 张' +
        (n2 === 1 ? '' : n2 <= 3 ? '：' + labels.join(' ') : ' · 图1–图' + n2) +
        (imgs.length > capR ? '（另 ' + (imgs.length - capR) + ' 张超上限）' : '') +
        (vids.length ? ' · 视频 ' + vids.length + ' 段' : '');
      bar.title = (n2 ? '这 ' + n2 + ' 张图会以 reference_images 提交，模型按图定人物与场景。' : '') +
        (vids.length ? ' ' + vids.length + ' 段视频会作为参考视频（reference_video）提交。' : '') +
        (imgs.length > capR ? '官方上限 ' + capR + ' 张。' : '');
    } else {
      const nameOf = (() => {
        const id = frameOf(n);
        const nd = id ? nodeById(id) : null;
        return nd ? (nd.name || String(nd.src).split('/').pop()) : '';
      })();
      info.textContent = sent.length ? ('首帧 · ' + nameOf) : '未选择 · 这次是纯文字生成';
      const extra = Math.max(0, imgs.length - sent.length);
      if (extra > 0) {
        const sp = document.createElement('span');
        sp.className = 'fx';
        sp.textContent = '另 ' + extra + ' 张不生效';
        sp.title = '首帧模式一次只接受 1 张图；想让多张图都生效，点上面的「参考图」';
        info.appendChild(sp);
      }
      bar.title = '首帧 = 视频的第一画面，只有这一张会发给模型。三视图 / 定妆照会被原样拍进画面。';
    }
    bar.appendChild(info);

    const st = document.createElement('span');
    st.className = 'upst';
    bar.appendChild(st);
    n._upEl = st;
    paintUp(n);
    if (m !== 'text' && sent.length && n._warm) warmUploads(n, sent);
  }

  /* 上传状态：提前把本地图换成公网地址，顺带把令牌/余额问题暴露出来 */
  function paintUp(n) {
    const el = n._upEl;
    if (!el) return;
    const s = n._upState || '';
    el.className = 'upst' + (s ? ' ' + s : '');
    el.textContent = s === 'busy' ? '素材上传中…'
      : s === 'ok' ? '素材已就绪'
        : s === 'err' ? '上传失败 · 重试' : '';
    el.title = s === 'err'
      ? ((n._upMsg || '素材上传失败') + '\n参考图必须先上传成公网链接，模型才能读取；点这里重试')
      : '参考图会先上传为公网临时链接（24 小时有效），再交给模型';
    if (s === 'err' && !el._bind) {
      el._bind = true;
      el.addEventListener('mousedown', e => e.stopPropagation());
      el.addEventListener('click', e => {
        e.stopPropagation();
        n._upKey = ''; n._upState = '';
        warmUploads(n, sentImages(n), true);
      });
    }
  }

  function warmUploads(n, names, force) {
    if (!names || !names.length) { n._upState = ''; paintUp(n); return; }
    const key = names.join('|');
    if (!force && n._upKey === key && n._upState !== '' && n._upState !== 'err') return;
    clearTimeout(n._upTimer);
    n._upTimer = setTimeout(async () => {
      if (!nodeById(n.id)) return;
      n._upState = 'busy'; n._upMsg = ''; paintUp(n);
      try {
        const r = await fetch('/api/prewarm', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ images: names })
        });
        const j = await r.json().catch(() => ({}));
        if (!r.ok) { n._upState = 'err'; n._upMsg = (j && j.error) || '上传失败'; }
        else { n._upState = 'ok'; n._upKey = key; }
      } catch (e) {
        n._upState = 'err'; n._upMsg = '上传失败：' + (e.message || e);
      }
      paintUp(n);
    }, 700);
  }

  /* ---------- 描述框：内联引用标签（缩略图 + 编号 + 名称） ---------- */
  function tokenEl(n, ref, idx) {
    const t = document.createElement('span');
    t.className = 'tok';
    t.contentEditable = 'false';
    t.dataset.ref = ref.id;
    const src = nodeById(ref.id);
    if (isPic(src)) {
      const im = document.createElement('img');
      im.src = src.src; im.alt = ''; im.draggable = false;
      t.appendChild(im);
    } else {
      const ic = document.createElement('span');
      ic.className = 'tic';
      ic.textContent = ref.type === 'audio' ? '♫' : ref.type === 'video' ? '▤' : '▣';
      t.appendChild(ic);
    }
    const b = document.createElement('b');
    b.textContent = refLabel(n.refs, idx);
    const nm = document.createElement('i');
    nm.textContent = ref.name || '';
    t.append(b, nm);
    t.title = refLabel(n.refs, idx) + '：' + (ref.name || '');
    return t;
  }

  /* 把存下来的 @图片1 之类还原成内联标签 */
  function renderEditor(n) {
    const ed = n._ed;
    if (!ed) return;
    ed.textContent = '';
    const refs = n.refs || [];
    const src = n.prompt || '';
    const re = /@(图片|视频|音频)(\d+)/g;
    const frag = document.createDocumentFragment();
    let last = 0, m;
    while ((m = re.exec(src))) {
      const idx = parseInt(m[2], 10) - 1;
      const ref = refs[idx];
      if (ref && TYPENAME[ref.type] === m[1]) {
        if (m.index > last) frag.appendChild(document.createTextNode(src.slice(last, m.index)));
        frag.appendChild(tokenEl(n, ref, idx));
        last = re.lastIndex;
      }
    }
    if (last < src.length) frag.appendChild(document.createTextNode(src.slice(last)));
    ed.appendChild(frag);
    syncEditorPh(n);
  }

  /* 从描述框读回纯文本（内联标签写成 @图片1） */
  function readEditor(ed, n) {
    let out = '';
    const walk = p => {
      for (const ch of p.childNodes) {
        if (ch.nodeType === 3) out += ch.nodeValue;
        else if (ch.nodeType === 1) {
          if (ch.classList.contains('tok')) {
            const i = (n.refs || []).findIndex(r => r.id === ch.dataset.ref);
            out += i >= 0 ? '@' + refLabel(n.refs, i) : (ch.textContent || '');
          } else if (ch.tagName === 'BR') out += '\n';
          else if (/^(DIV|P|LI)$/.test(ch.tagName)) {
            if (out && !out.endsWith('\n')) out += '\n';
            const onlyBr = ch.childNodes.length === 1 && ch.firstChild.nodeName === 'BR';
            if (!onlyBr) walk(ch);
          } else walk(ch);
        }
      }
    };
    walk(ed);
    return out.replace(/\u00a0/g, ' ').replace(/\n{3,}/g, '\n\n').replace(/^\n+/, '');
  }

  function syncEditorPh(n) {
    const ed = n._ed;
    if (!ed) return;
    ed.classList.toggle('ph', !(n.prompt || '').trim());
  }

  /* 引用顺序变了：标签上的编号/名称跟着更新 */
  function syncTokenLabels(n) {
    const ed = n._ed;
    if (!ed) return;
    ed.querySelectorAll('.tok').forEach(t => {
      const i = (n.refs || []).findIndex(r => r.id === t.dataset.ref);
      if (i < 0) { t.remove(); return; }
      const r = n.refs[i];
      const label = refLabel(n.refs, i);
      const b = t.querySelector('b');
      const nm = t.querySelector('i');
      if (b) b.textContent = label;
      if (nm) nm.textContent = r.name || '';
      t.title = label + '：' + (r.name || '');
    });
  }

  /* 文字偏移 → DOM 位置 */
  function textPos(ed, offset) {
    const w = document.createTreeWalker(ed, NodeFilter.SHOW_TEXT);
    let acc = 0, node;
    while ((node = w.nextNode())) {
      const len = node.nodeValue.length;
      if (acc + len >= offset) return { node, off: offset - acc };
      acc += len;
    }
    return { node: ed, off: ed.childNodes.length };
  }

  /* 删掉光标前 count 个字符（用于把输入的 @xxx 换成引用标签） */
  function deleteBeforeCaret(ed, count) {
    const sel = window.getSelection();
    if (!sel.rangeCount || !count) return;
    const cur = sel.getRangeAt(0);
    if (!ed.contains(cur.startContainer)) return;
    const pre = document.createRange();
    pre.selectNodeContents(ed);
    pre.setEnd(cur.startContainer, cur.startOffset);
    const all = pre.toString();
    const n = Math.min(count, all.length);
    const p = textPos(ed, all.length - n);
    const del = document.createRange();
    del.setStart(p.node, p.off);
    del.setEnd(cur.startContainer, cur.startOffset);
    del.deleteContents();
    sel.removeAllRanges();
    sel.collapse(p.node, p.off);
  }

  /* 在光标处插入一个引用标签 */
  function insertToken(n, ref) {
    const ed = n._ed;
    if (!ed) return;
    const el = tokenEl(n, ref, n.refs.indexOf(ref));
    const sel = window.getSelection();
    if (!sel.rangeCount || !ed.contains(sel.anchorNode)) {
      ed.appendChild(el);
    } else {
      const r = sel.getRangeAt(0);
      r.deleteContents();
      r.insertNode(el);
    }
    const sp = document.createTextNode(' ');
    if (el.parentNode) el.parentNode.insertBefore(sp, el.nextSibling);
    const nr = document.createRange();
    nr.setStart(sp, 1);
    nr.collapse(true);
    sel.removeAllRanges();
    sel.addRange(nr);
    n.prompt = readEditor(ed, n);
    syncEditorPh(n);
  }

  function syncRefs(n) {
    syncTokenLabels(n);
    /* 引用变了以后，正文里的 @图片1 也要跟着对齐 */
    if (n._ed) {
      n.prompt = readEditor(n._ed, n);
      syncEditorPh(n);
    }
    renderStrip(n);
    requestAnimationFrame(() => fitGenHeight(n));
    /* 参考图数量会改变按张成本（豆比特输入图另计费），顺手刷新底栏 */
    syncCost(n);
  }

  /* 时长滑杆 + 费用：跟秒数、画质、模型实时联动（单价见上面的 VID_RATE） */
  function syncCost(n) {
    const box = $('.box', n.el);
    if (!box) return;
    const cap = durMaxOf(n), lo = durMinOf(n);
    const d = clamp(Math.round(+n.duration || lo), lo, cap);
    n.duration = d;
    /* 画质下拉跟着模型走，并且顺手把悬停说明换成这个模型的价 */
    syncResOptions(n);
    const rate = rateOf(n);
    const sl = $('.gen-slider', box), dv = $('.dval', box), cost = $('.cost', box);
    if (sl) {
      /* 换到 30s / 45s 模型时把滑杆一起放宽；换回老模型则收回来 */
      sl.min = lo;
      sl.max = cap;
      sl.value = d;
      sl.title = '拖动选择时长（' + lo + '–' + cap + ' 秒）';
      const drow = $('.durcell', box);
      if (drow) drow.title = '时长 ' + lo + '–' + cap + ' 秒：拖动调整';
      const pct = cap > lo ? ((d - lo) / (cap - lo)) * 100 : 100;
      sl.style.background =
        `linear-gradient(90deg,var(--accent) 0 ${pct}%,var(--line) ${pct}% 100%)`;
    }
    if (dv) {
      /* 秒数框是输入框：正在输入时别把光标位置顶掉，值一样也不用重写 */
      if (document.activeElement !== dv && dv.value !== d + 's') dv.value = d + 's';
    }
    if (cost) {
      if (n.type === 'genimg') {
        const mid = n.imgModel || '';
        if (mid === 'workbuddy') {
          cost.textContent = '积分';
          cost.title = 'WorkBuddy 取单出图：按张扣积分（5-10 积分／张）';
        } else {
          const price = imgPriceOf(mid, n);
          cost.textContent = mid ? (price ? price.text : '按张计费') : '跟随模型';
          cost.title = mid
            ? (price ? price.title : (mid + '：单价看模型（模型里改可以换）'))
            : '用的是模型里配的那一条，单价看模型';
        }
      } else {
        /* 时长前面已经有独立的秒数标签，这里只放钱，省出宽度 */
        const mid = vidModelOf(n) || '';
        const byToken = seedanceOf(mid);
        cost.textContent = (byToken ? '≈¥' : '¥') + (d * rate).toFixed(2);
        cost.title = (mid || '跟随模型默认') + ' · ' + (n.resolution || '768P') +
          '：时长 ' + d + ' 秒 × ' + rate.toFixed(2) + ' 元/秒 ≈ ' +
          (d * rate).toFixed(2) + ' 元' +
          (byToken
            ? '\nSeedance 按 token 计费，按秒价是官方标准时长折算的参考估价。' +
              '实际费用取决于提示词长度、参考素材等 token 用量；中转站通常先预扣、跑完按实际结算，多退少补。'
            : '');
      }
    }
  }

  /* v23：生成节点尺寸固定 —— 出图、换模型、放大字号都不许改节点大小。
     描述框自己内部滚动，右侧预览按框裁剪。这里保留函数名，调用点不用改。 */
  function fitGenHeight() { /* 有意留空 */ }

  /* ============================================================
     v24：提示词优化
     规则引擎在 prompt-opt.js（H3 三段式 / 参考图六段 / 分镜拆分 / 轻量补全）
     这里只管面板：挑方式 → 看预览 → 写回描述框
     想加新方式：改 prompt-opt.js 末尾的 PROMPT_OPT.register(...)，界面自动多一项
     ============================================================ */
  const OPTUI = { n: null, method: '', picked: false, open: false, bound: false, result: null };

  const OPT_CODE =
    "PROMPT_OPT.register({\n" +
    "  id: 'my-style',\n" +
    "  name: '我的专属优化',\n" +
    "  tag: '自定义',            // 可留空\n" +
    "  desc: '一句话说明这个方式做什么',\n" +
    "  run(ctx) {\n" +
    "    // ctx.text 原文 · ctx.duration 秒数 · ctx.kind t2va/i2va/ref2va\n" +
    "    // 返回 text 就会显示在右侧预览里\n" +
    "    return { text: ctx.text + '。', notes: ['做了什么'] };\n" +
    "  }\n" +
    "});";

  /* 这次到底算哪种模式 —— 判据和真正提交时完全一致 */
  function optKind(n) {
    const m = modeOf(n);
    const sent = sentImages(n);
    if (m === 'first' && sent.length) return 'i2va';
    if (m === 'ref' && sent.length) return 'ref2va';
    return 't2va';
  }

  function optCtx(n) {
    const k = optKind(n);
    const sent = sentImages(n);
    const cnt = k === 't2va' ? 0 : Math.min(sent.length || 1, k === 'i2va' ? 1 : 9);
    const labels = Array.from({ length: cnt }, (_, i) => '<Picture ' + (i + 1) + '>');
    const names = sent.slice(0, cnt).map(f => (f.length > 18 ? f.slice(0, 16) + '…' : f));
    return {
      text: (n.prompt || '').trim(),
      kind: k,
      duration: clamp(Math.round(+n.duration || durMinOf(n)), durMinOf(n), durMaxOf(n)),
      ratio: n.ratio || '16:9',
      labels, refNames: names, shotCount: 1,
    };
  }

  function optDefaultMethod(n) {
    /* 图片节点：默认就用四视图资产卡（H3 三段式是给视频的，别套到生图上） */
    if (n && n.type === 'genimg') return 'charsheet';
    return optKind(n) === 'ref2va' ? 'ref' : 'h3';
  }

  function optMetaText() {
    const n = OPTUI.n;
    if (!n) return '';
    const k = optKind(n);
    const d = clamp(Math.round(+n.duration || durMinOf(n)), durMinOf(n), durMaxOf(n));
    if (n && n.type === 'genimg') {
      const imgs = sentImages(n);
      return ((imgs.length ? '参考图 ' + imgs.length + ' 张' : '纯文字') + ' · 图片生成');
    }
    const short = k === 'i2va' ? 'I2VA 首帧'
      : k === 'ref2va' ? 'Ref2VA 参考图'
        : 'T2VA 文生视频';
    return short + ' · ' + d + 's';
  }

  function optRenderList() {
    const eng = window.PROMPT_OPT;
    $('#optList').innerHTML = (eng ? eng.methods : []).map(m => {
      const on = m.id === OPTUI.method;
      return `<div class="optp-m${on ? ' on' : ''}" data-m="${esc(m.id)}" role="radio" aria-checked="${on}">
        <div class="hd"><b>${esc(m.name)}</b>${m.tag ? `<span class="tag">${esc(m.tag)}</span>` : ''}
          <span class="ck"><svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2.4 6.4l2.2 2.2 4.9-5"/></svg></span>
        </div>
        <p>${esc(m.desc || '')}</p>
      </div>`;
    }).join('');
  }

  function optRun() {
    const n = OPTUI.n;
    const eng = window.PROMPT_OPT;
    if (!n || !eng) return;
    const ctx = optCtx(n);
    const out = $('#optOut'), cnt = $('#optCount'), notes = $('#optNotes');
    const cur = eng.get(OPTUI.method);
    /* 四视图这类方式允许只挂一张参考图、不写描写；其余方式还是要有文字 */
    const emptyOk = cur && cur.allowEmpty && ctx.labels && ctx.labels.length;
    if (!ctx.text && !emptyOk) {
      OPTUI.result = null;
      out.textContent = '这个节点还没写描述。\n\n' +
        (cur && cur.allowEmpty
          ? '「' + cur.name + '」支持只挂一张图：在节点上上传一张大头照（或引用一张图片素材），再来点这里。'
          : '先在描述框写一句画面——哪怕只有「一个女孩在雨里回头」——再来点这里，效果最好。');
      cnt.textContent = '';
      notes.innerHTML = '';
      return;
    }
    const r = eng.run(OPTUI.method, ctx);
    if (!r.ok) {
      OPTUI.result = null;
      out.textContent = '这个方式没跑通：' + r.error;
      cnt.textContent = '';
      notes.innerHTML = '<span class="bad">规则执行出错</span>';
      return;
    }
    OPTUI.result = r;
    out.textContent = r.text;
    out.scrollTop = 0;
    cnt.textContent = ctx.text.length + ' 字 → ' + r.text.length + ' 字';
    notes.innerHTML = (r.notes || []).map(s => `<span>${esc(s)}</span>`).join('');
  }

  function optPlace(anchor) {
    const p = $('#optPanel');
    const r = anchor ? anchor.getBoundingClientRect()
      : { left: innerWidth / 2 - 340, top: 70, right: innerWidth / 2 + 340, bottom: 110 };
    const w = p.offsetWidth, h = p.offsetHeight;
    const left = Math.max(10, Math.min(r.left - 10, innerWidth - w - 10));
    let top = r.bottom + 8;
    if (top + h > innerHeight - 10) top = Math.max(10, r.top - h - 8);
    p.style.left = Math.round(left) + 'px';
    p.style.top = Math.round(top) + 'px';
  }

  function openOptPanel(n, anchor) {
    if (!window.PROMPT_OPT) { toast('优化规则没加载上，刷新一下页面'); return; }
    /* 从「更多」菜单进来时先把菜单收掉，免得两层浮层叠在一起 */
    if (ctxMenu) ctxClose();
    /* 再点一次同一个按钮 = 收起 */
    if (OPTUI.open && OPTUI.n === n) { closeOptPanel(); return; }

    OPTUI.n = n;
    if (!OPTUI.picked) OPTUI.method = optDefaultMethod(n);
    const p = $('#optPanel');
    p.hidden = false;
    OPTUI.open = true;

    let seen = false;
    try { seen = !!localStorage.getItem('canvas.optGuide'); } catch (_) {}
    $('#optGuide').hidden = seen;
    $('#optHow').hidden = true;
    optRenderList();
    $('#optMeta').textContent = optMetaText();
    optRun();
    optPlace(anchor);

    if (!OPTUI.bound) { bindOptPanel(); OPTUI.bound = true; }
  }

  function closeOptPanel() {
    const p = $('#optPanel');
    if (!p || p.hidden) return;
    p.hidden = true;
    OPTUI.open = false;
    OPTUI.n = null;
    OPTUI.result = null;
  }

  function optApply() {
    const n = OPTUI.n, r = OPTUI.result;
    if (!n || !r || !r.text) { toast('还没有可用的优化结果'); return; }
    n._optUndo = n.prompt || '';
    n.prompt = r.text;
    n.optMethod = OPTUI.method;
    n.optAt = Date.now();
    /* 模板写死 16:9：替换时顺手把节点画幅设过去，免得出了图比例不对被裁 */
    const cur = window.PROMPT_OPT && window.PROMPT_OPT.get(OPTUI.method);
    if (cur && cur.ratio && n.type === 'genimg') {
      n.ratio = cur.ratio;
      const rs = n.el && n.el.querySelector('[data-f="ratio"]');
      if (rs) rs.value = cur.ratio;
    }
    renderEditor(n);
    if (n._ed) n._ed.scrollTop = 0;
    commit(); scheduleSave();
    closeOptPanel();
    toast('已替换描述 · 想反悔可在节点右上「更多 → 撤销提示词优化」');
  }

  /* 图片节点「人物三视图」一键填充：生成提示词 + 设画幅/画质，一次点完就位。 */
  function quickCharSheet(n, anchor) {
    const eng = window.PROMPT_OPT;
    if (!eng) { toast('优化规则没加载上，刷新一下页面'); return; }
    if (ctxMenu) ctxClose();
    const before = n.prompt || '';
    const ctx = optCtx(n);
    const r = eng.run('charsheet', ctx);
    if (!r.ok || !r.text) { toast('三视图提示词没生成：' + (r.error || '未知错误')); return; }
    n._optUndo = before;
    n.prompt = r.text;
    n.optMethod = 'charsheet';
    n.optAt = Date.now();
    n.ratio = '16:9';
    n.quality = '2K';
    ['ratio', 'quality'].forEach(f => {
      const s = n.el && n.el.querySelector('[data-f="' + f + '"]');
      if (s) s.value = n[f];
    });
    renderEditor(n);
    if (n._ed) n._ed.scrollTop = 0;
    commit(); scheduleSave();
    toast('四视图提示词已填入 · 画幅 16:9 / 画质 2K' +
      (before ? ' · 可撤销' : '') + (ctx.labels.length ? ' · 已锁定参考图面部' : ''));
  }

  function optUndo(n) {
    if (!n || typeof n._optUndo !== 'string') return false;
    n.prompt = n._optUndo;
    n._optUndo = null;
    renderEditor(n);
    commit(); scheduleSave();
    toast('已还原成优化前的描述');
    return true;
  }

  function bindOptPanel() {
    $('#optClose').onclick = closeOptPanel;
    $('#optCancel').onclick = closeOptPanel;
    $('#optApply').onclick = optApply;
    $('#optRe').onclick = () => optRun();
    $('#optGuideOk').onclick = () => {
      $('#optGuide').hidden = true;
      try { localStorage.setItem('canvas.optGuide', '1'); } catch (_) {}
      document.querySelectorAll('.ctools .newdot').forEach(d => d.remove());
    };
    $('#optHelp').onclick = () => {
      const how = $('#optHow');
      how.hidden = !how.hidden;
      if (!how.hidden) {
        $('#optHowCode').textContent = OPT_CODE;
        how.scrollIntoView({ block: 'nearest' });
      }
    };
    $('#optHowCopy').onclick = () => copyText(OPT_CODE);

    $('#optList').addEventListener('click', e => {
      const it = e.target.closest('.optp-m');
      if (!it) return;
      const id = it.dataset.m;
      if (id === OPTUI.method) return;
      OPTUI.method = id;
      OPTUI.picked = true;
      optRenderList();
      optRun();
    });

    /* 点面板外面收起（点同一个「提示词优化」按钮除外，交给按钮自己 toggle） */
    document.addEventListener('mousedown', e => {
      if (!OPTUI.open) return;
      if (e.target.closest('#optPanel') || e.target.closest('[data-a="opt"]')) return;
      closeOptPanel();
    }, true);

    document.addEventListener('keydown', e => {
      if (!OPTUI.open) return;
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeOptPanel(); }
      else if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); optApply(); }
    }, true);
  }

  /* 生成节点右上「更多」 */
  function openNodeMore(n, anchor) {
    const b = anchor.getBoundingClientRect();
    ctxOpen(b.right - 8, b.bottom + 6, {
      title: n.type === 'genimg' ? '图片' : '视频',
      items: [
        { icon: 'edit', label: '重命名', sub: '双击题名也能改', act: () => renameNode(n) },
        { icon: 'copy', label: '复制描述', act: () => { copyText(n.prompt || ''); } },
        {
          icon: 'spark', label: '提示词优化',
          sub: n.optMethod ? ('上次：' + ((window.PROMPT_OPT && window.PROMPT_OPT.get(n.optMethod).name) || n.optMethod)) : 'H3 规则',
          act: () => openOptPanel(n, null)
        },
        {
          icon: 'undo', label: '撤销提示词优化',
          sub: typeof n._optUndo === 'string' ? '还原成优化前的写法' : '暂无',
          disabled: typeof n._optUndo !== 'string',
          act: () => optUndo(n)
        },
        { icon: 'trash', label: '清空描述', act: () => { n.prompt = ''; renderEditor(n); commit(); scheduleSave(); } },
        { icon: 'image', label: '移除全部引用', act: () => { [...(n.refs || [])].forEach(r => removeRef(n, r.id)); } },
        /* 生成结果：下载 / 定位文件 / 回看 */
        { icon: 'save', label: n.src ? (n.type === 'genimg' ? '下载图片到本地' : '下载视频到本地') : '还没有生成结果', disabled: !n.src, act: () => saveMedia(n) },
        { icon: 'folder', label: '在文件夹中显示', disabled: !n.src, act: () => revealMedia(n) },
        { icon: 'open', label: n.src ? (n.type === 'genimg' ? '打开图片' : '打开生成的视频') : '还没有生成结果', disabled: !n.src, act: () => { if (n.src) window.open(n.src, '_blank'); } },
        {
          icon: 'frame', label: '质检这一镜',
          kw: 'qa 质检 检查 打分',
          sub: n.type === 'genimg' ? '只对视频有效'
            : (!n.src ? '还没有视频' : (n.qa ? ('上次：' + qaCn(n.qa.verdict)) : '抽三帧看画面')),
          disabled: n.type === 'genimg' || !n.src,
          act: () => qaNode(n)
        },
        { icon: 'copy', label: '复制节点', sub: 'Ctrl+D', act: () => duplicate([n.id]) },
        { icon: 'trash', label: '删除节点', sub: 'Delete', act: () => removeNodes([n.id]) }
      ]
    });
  }

  /* ---------------- 质检：抽三帧交给视觉模型打分 ---------------- */
  const QA_CN = { pass: '通过', retry: '要返工', reject: '有硬伤', unknown: '判不了' };
  const qaCn = v => QA_CN[v] || v || '—';

  function qaLine(q) {
    const s = q.scores || {};
    const one = k => (typeof s[k] === 'number' ? s[k] : '–');
    return '质检：' + qaCn(q.verdict) +
      '　人物' + one('character') + ' 动作' + one('action') +
      ' 运镜' + one('camera') + ' 穿帮' + one('artifact') + ' 光线' + one('lighting');
  }

  async function qaNode(n) {
    if (!n || !n.src) { toast('这一镜还没有视频'); return; }
    toast('质检中…要抽帧再让模型看，大约一分钟', 60000);
    try {
      const r = await fetch('/api/qa', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ b: boardId, id: n.id })
      });
      const j = await r.json();
      if (!j.ok) { toast('质检没跑成：' + (j.error || '未知原因'), 6000); return; }
      n.qa = j.qa;
      commit(); scheduleSave();
      toast(qaLine(j.qa) + (j.qa.why ? '（' + j.qa.why + '）' : ''), 7000);
    } catch (e) {
      toast('质检请求失败：' + (e && e.message ? e.message : e), 6000);
    }
  }

  /* 质检抽的三帧：报告里点开看一眼，就知道模型打分时看的是哪三张 */
  function showQaFrames(row) {
    const frames = (row && row.frames) || [];
    const fracs = (row && row.frameFracs) || [0.1, 0.45, 0.85];
    if (!frames.length) { toast('这条还没有抽帧记录（可能还没自检）', 4000); return; }
    const box = document.createElement('div');
    box.className = 'qaframes';
    box.innerHTML = '<div class="qfhead"><b>镜 ' + (row.no || '?') + ' 的质检三帧</b>'
      + '<span>' + (row.verdict === 'pass' ? '合格' : row.verdict === 'reject' ? '需重拍'
        : row.verdict === 'retry' ? '需返工' : '未自检') + (row.why ? ' · ' + row.why : '') + '</span>'
      + '<button type="button" class="qfclose">关闭</button></div>'
      + '<div class="qfgrid">' + frames.map((f, i) => '<figure><img src="/api/qa/frame?p='
        + encodeURIComponent(f) + '" alt="帧"><figcaption>' + Math.round((fracs[i] || 0) * 100)
        + '% · ' + String(f).split('/').pop() + '</figcaption></figure>').join('') + '</div>';
    document.body.appendChild(box);
    box.addEventListener('click', e => {
      if (e.target === box || e.target.classList.contains('qfclose')) box.remove();
    });
  }
  window.showQaFrames = showQaFrames;

  /* 生成报告：现在住在跑片队列里，不再走节点右键菜单 */
  function showQaReport() {
    openRun();
    runTabSet('report');
  }

  /* 调试/应急入口：控制台或自动化里能直接拉报告，不用非得点到菜单 */
  window.showQaReport = showQaReport;
  window.retakeBad = retakeBad;

  async function retakeBad(ids) {
    try {
      const r = await fetch('/api/qa/retake', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ b: boardId, ids: ids || undefined })
      });
      const j = await r.json();
      if (!j.ok) { toast('补拍没排上：' + (j.error || '未知原因'), 6000); return; }
      toast(j.queued ? ('已排 ' + j.queued + ' 个镜头补拍') : (j.note || '没有要补的镜头'), 5000);
      loadJobs();
      if (RUN.tab !== 'jobs') loadQaPanes();
    } catch (e) {
      toast('补拍请求失败：' + (e && e.message ? e.message : e), 5000);
    }
  }

  function copyText(t) {
    if (!t) { toast('没有可复制的内容'); return; }
    const done = () => toast('已复制');
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(t).then(done, () => fallback());
    } else fallback();
    function fallback() {
      const ta = document.createElement('textarea');
      ta.value = t;
      ta.style.cssText = 'position:fixed;left:-9999px';
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand('copy'); done(); } catch { toast('复制失败'); }
      ta.remove();
    }
  }

  function focusNode(id) {
    const n = nodeById(id);
    if (!n) return;
    view.x = innerWidth / 2 - (n.x + n.w / 2) * view.k;
    view.y = innerHeight / 2 - (n.y + n.h / 2) * view.k;
    applyView();
    selectOnly(n);
    n.el.classList.add('flash');
    setTimeout(() => n.el.classList.remove('flash'), 900);
    scheduleSave();
  }

  /* --- @ 菜单 / 引用选择器 --- */
  let mention = null;

  const mediaNodes = n => state.nodes
    .filter(x => x.id !== n.id && ['image', 'genimg', 'video', 'audio'].includes(x.type));

  /* 从光标往前找 @（半角/全角都认），有就开菜单 */
  function detectMention(n) {
    const ed = n._ed;
    if (!ed) return;
    const sel = window.getSelection();
    if (!sel.rangeCount || !ed.contains(sel.anchorNode)) return;
    const r = sel.getRangeAt(0).cloneRange();
    const pre = document.createRange();
    pre.selectNodeContents(ed);
    pre.setEnd(r.startContainer, r.startOffset);
    const before = pre.toString();
    let at = -1;
    for (let i = before.length - 1; i >= 0; i--) {
      const c = before[i];
      if (c === '@' || c === '＠') { at = i; break; }
      if (/\s/.test(c)) break;
    }
    if (at >= 0) openMention(n, before.slice(at + 1), before.length - at);
    else closeMention();
  }

  function openMention(n, q, delCount) {
    const kw = (q || '').toLowerCase();
    const items = mediaNodes(n).filter(x => !kw || (x.name || '').toLowerCase().includes(kw)).slice(0, 50);
    if (!items.length) { closeMention(); return; }
    mountMention(n, { q, delCount, rect: caretRect(n._ed), range: currentRange(n._ed) }, items, 'caret');
  }

  function currentRange(ed) {
    const sel = window.getSelection();
    if (sel.rangeCount && ed.contains(sel.anchorNode)) {
      try { return sel.getRangeAt(0).cloneRange(); } catch (_) { return null; }
    }
    return null;
  }

  function caretRect(ed) {
    const sel = window.getSelection();
    if (sel.rangeCount && ed.contains(sel.anchorNode)) {
      const r = sel.getRangeAt(0).cloneRange();
      r.collapse(true);
      const rs = r.getClientRects();
      if (rs.length) return rs[0];
    }
    const b = ed.getBoundingClientRect();
    return { left: b.left + 12, top: b.top + 6, bottom: b.top + 26, right: b.left + 12, width: 0 };
  }

  function openPicker(n, anchor) {
    const items = mediaNodes(n).slice(0, 50);
    if (!items.length) { toast('画布上还没有图片 / 视频 / 音频，先拖入素材'); return; }
    mountMention(n, { q: '', delCount: 0, rect: null }, items, 'dock', anchor);
    const idx = items.findIndex(x => !n.refs.some(r => r.id === x.id));
    if (idx >= 0) { mention.idx = idx; drawMention(); }
  }

  function mountMention(n, opt, items, mode, anchor) {
    if (!mention || mention.node !== n || mention.mode !== mode) {
      closeMention();
      const el = document.createElement('div');
      el.className = 'mention' + (mode === 'dock' ? ' dock' : '');
      world.appendChild(el);
      mention = { node: n, opt, items, idx: 0, el, mode, anchor };
    } else {
      mention.opt = opt;
      mention.items = items;
      mention.idx = clamp(mention.idx, 0, items.length - 1);
    }
    positionMention();
    drawMention();
  }

  function positionMention() {
    if (!mention) return;
    const el = mention.el;
    el.classList.remove('up');
    el.style.transform = '';
    if (mention.mode === 'dock') {
      /* 作为浮出面板贴在节点外侧，不遮挡节点本身 */
      const w = 250, rows = Math.min(238, 34 + mention.items.length * 34);
      const nb = mention.node.el.getBoundingClientRect();
      const pw = w * view.k, ph = rows * view.k;
      let sx = nb.right + 12;
      if (sx + pw > innerWidth - 12) sx = Math.max(12, nb.left - pw - 12);
      let sy = mention.anchor.getBoundingClientRect().top - 8;
      if (sy + ph > innerHeight - 12) sy = Math.max(12, innerHeight - 12 - ph);
      const p = toWorld(sx, sy);
      el.style.width = w + 'px';
      el.style.left = p.x + 'px';
      el.style.top = p.y + 'px';
      return;
    }
    const r = mention.opt.rect || caretRect(mention.node._ed);
    const p = toWorld(r.left, r.bottom + 6);
    el.style.width = Math.max(200, 232 / view.k) + 'px';
    el.style.left = p.x + 'px';
    const h = Math.min(238, 10 + mention.items.length * 34);
    if (r.bottom + h * view.k + 20 > innerHeight && r.top > h * view.k + 20) {
      el.classList.add('up');
      el.style.top = toWorld(r.left, r.top - 6).y + 'px';
      el.style.transform = 'translateY(-100%)';
    } else {
      el.style.top = p.y + 'px';
    }
  }

  function drawMention() {
    if (!mention) return;
    mention.el.innerHTML = '';
    const head = document.createElement('div');
    head.className = 'mhead';
    head.textContent = mention.mode === 'dock' ? '选择要引用的素材' : '引用素材';
    mention.el.appendChild(head);
    mention.items.forEach((x, i) => {
      const used = mention.node.refs.some(r => r.id === x.id);
      const d = document.createElement('div');
      d.className = 'mi' + (i === mention.idx ? ' on' : '') + (used ? ' used' : '');
      if (isPic(x)) {
        const im = document.createElement('img');
        im.src = x.src; im.alt = '';
        d.appendChild(im);
      } else {
        const ic = document.createElement('i');
        ic.className = 'ic';
        ic.textContent = x.type === 'audio' ? '♫' : x.type === 'video' ? '▤' : '▣';
        d.appendChild(ic);
      }
      const nm = document.createElement('span');
      nm.className = 'nm';
      nm.textContent = x.name || '未命名';
      const tp = document.createElement('em');
      tp.textContent = used ? '已引用' : isPic(x) ? '图片' : x.type === 'video' ? '视频' : '音频';
      d.append(nm, tp);
      d.addEventListener('mousedown', e => e.preventDefault());
      d.addEventListener('click', e => { e.stopPropagation(); mention.idx = i; mentionPick(); });
      mention.el.appendChild(d);
    });
    const on = mention.el.querySelector('.mi.on');
    if (on) on.scrollIntoView({ block: 'nearest' });
  }

  function mentionMove(d) {
    if (!mention) return;
    mention.idx = (mention.idx + d + mention.items.length) % mention.items.length;
    drawMention();
  }

  function mentionPick() {
    if (!mention) return;
    const { node, opt, items, idx, mode } = mention;
    const item = items[idx];
    if (!item) return;
    closeMention();
    let ref = node.refs.find(r => r.id === item.id);
    if (!ref) {
      addRef(node, item);
      ref = node.refs.find(r => r.id === item.id);
    }
    if (mode === 'caret' && node._ed) {
      node._ed.focus();
      /* 恢复点击菜单前的光标位置，再把 @xxx 换成引用标签 */
      if (opt.range) {
        try {
          const s = window.getSelection();
          s.removeAllRanges();
          s.addRange(opt.range);
        } catch (_) {}
      }
      if (opt.delCount) deleteBeforeCaret(node._ed, opt.delCount);
      if (ref) insertToken(node, ref);
      commit(); scheduleSave();
    }
    if (mode === 'dock') syncRefs(node);
  }

  function closeMention() {
    if (!mention) return;
    mention.el.remove();
    mention = null;
  }

  /* 下载文件名：优先用节点标题，重名由浏览器自己加 (1)(2) */
  function safeFileBase(t) {
    let v = String(t || '');
    const bad = ['/', ':', '*', '?', '"', '<', '>', '|',
      String.fromCharCode(92), String.fromCharCode(10),
      String.fromCharCode(13), String.fromCharCode(9)];
    bad.forEach(ch => { v = v.split(ch).join('_'); });
    v = v.replace(/^_+|_+$/g, '').replace(/^[. ]+|[. ]+$/g, '');
    return v.slice(0, 60) || '未命名';
  }
  function extOf(name) {
    const s0 = String(name || '');
    const i = s0.lastIndexOf('.');
    return i > 0 ? s0.slice(i) : '';
  }
  /* 节点标题有时自带扩展名（老数据的标题就是文件名），先剥掉再拼一次，
     否则会下成 xxx.mp4.mp4 */
  function stripMediaExt(s) {
    const m = String(s || '').match(/[.](png|jpe?g|webp|gif|bmp|mp4|mov|webm|m4v|mp3|wav|m4a|bin)$/i);
    return m ? String(s).slice(0, String(s).length - m[0].length) : String(s || '');
  }
  function downloadNameOf(n, realName) {
    const ext = extOf(realName);
    const base = stripMediaExt(safeFileBase(n && (n.name || (n.shot && ('#' + (n.shot.no || ''))))));
    const raw = String(realName || '');
    const fallback = raw.slice(0, raw.length - ext.length);
    return (base && base !== '未命名' ? base : fallback) + ext;
  }
  /* 下载时把「想存成什么名」一并带给服务端：响应的 Content-Disposition 用它，
     这样不管浏览器认 a.download 还是认响应头，落盘名都等于节点名 */
  function downloadHref(name, as) {
    let u = '/download/' + encodeURIComponent(name);
    if (as) u += '?as=' + encodeURIComponent(as);
    return u;
  }
  /* 素材库条目 ↔ 画布节点：同一 src 即同一份文件，用它来作「节点名」 */
  function nodeForMedia(it) {
    const fn = String((it && it.name) || '');
    return state.nodes.find(n => {
      const src = String(n.src || '');
      return src && decodeURIComponent(src.split('?')[0].split('/').pop()) === fn;
    }) || null;
  }

  /* ============================================================ 素材库 */
  const FAV_KEY = 'canvas.favs';
  let favs = new Set();
  try { favs = new Set(JSON.parse(localStorage.getItem(FAV_KEY) || '[]')); } catch (_) {}
  const saveFavs = () => { try { localStorage.setItem(FAV_KEY, JSON.stringify([...favs])); } catch (_) {} };

  const libData = { items: [], counts: {} };
  const libState = { nav: 'gen', type: 'all', list: [], sel: -1, pick: null, selSet: new Set(), multi: false };

  const libEl = document.createElement('div');
  libEl.className = 'lib';
  libEl.innerHTML =
    `<div class="libpanel">
      <aside class="libside">
        <div class="lt">素材库</div>
        <button class="libnav on" data-nav="gen">${ICO.clock}<span>生成历史</span><span class="ln"></span></button>
        <button class="libnav" data-nav="saved">${ICO.folder}<span>我保存的</span><span class="ln"></span></button>
        <button class="libnav" data-nav="up">${ICO.upload}<span>我上传的</span><span class="ln"></span></button>
      </aside>
      <section class="libmain">
        <header class="libhead">
          <div>
            <span class="lh-title">本项目</span>
            <span class="lh-sub" id="libPath">canvas / media</span>
          </div>
          <div class="libacts">
            <button class="libmulti" type="button" title="多选：批量下载 / 删除 / 改名">多选</button>
            <button class="libup">${ICO.upload}<span>上传</span></button>
            <button class="libclose" title="关闭（Esc）">✕</button>
          </div>
        </header>
        <div class="libchips"></div>
        <div class="libbody"></div>
        <div class="libmultibar">
          <span class="lm-n">已选 0</span>
          <button type="button" class="lm-all">全选</button>
          <button type="button" class="lm-dl">批量下载</button>
          <button type="button" class="lm-del">批量删除</button>
          <button type="button" class="lm-exit">退出多选</button>
        </div>
        <div class="libpickbar">
          <span class="lp-n">已选 0 张</span>
          <em class="lp-tip">只显示图片 · 单击选中，双击直接加入</em>
          <button class="lpcancel" type="button">取消</button>
          <button class="lpok" type="button" disabled>加入资产</button>
        </div>
      </section>
    </div>`;
  document.body.appendChild(libEl);

  const libDurText = s => !s ? '' : (s < 60 ? s.toFixed(1) + 's' : fmtTime(s));

  function byNav(it) {
    if (libState.nav === 'gen') return it.gen;
    if (libState.nav === 'up') return !it.gen;
    return favs.has(it.name);
  }

  function libCardHtml(it, i) {
    let inner;
    if (it.type === 'image') {
      inner = `<img src="${it.url}?v=${it.mtime}" alt="" loading="lazy" draggable="false">`;
    } else if (it.type === 'video') {
      inner = `<video src="${it.url}#t=0.2" preload="metadata" muted playsinline></video>`;
    } else {
      inner = `<div class="lph audio">${[10, 18, 26, 14, 22, 12, 20, 16]
        .map(h => `<i style="height:${h}px"></i>`).join('')}</div>`;
    }
    const fav = favs.has(it.name);
    /* 挑图模式用「选中集合」而不是单选游标，一次能挑好几张 */
    const picked = !!libState.pick;
    const multi = !!libState.multi;
    const on = picked ? libState.selSet.has(it.name) : libState.sel === i;
    const marked = multi ? libState.selSet.has(it.name) : on;
    return `<div class="libcard${marked ? ' on' : ''}" data-i="${i}" title="${esc(it.name)}">
      ${(picked || multi) ? `<span class="lpick">${marked ? '✓' : ''}</span>` : ''}
      ${inner}
      ${it.dur ? `<span class="ldur">${libDurText(it.dur)}</span>` : `<span class="ldur" data-audio="${i}"></span>`}
      <div class="lacts">
        <button type="button" class="lfav${fav ? ' on' : ''}" title="${fav ? '取消收藏' : '收藏到「我保存的」'}">${fav ? '★' : '☆'}</button>
        <button type="button" class="ladd" title="加入画布">＋</button>
      </div>
      <div class="lname">${esc(it.name)}</div>
    </div>`;
  }

  /* 挑图时的底部条：选了几张、能不能确认 */
  function libPickBar() {
    const bar = libEl.querySelector('.libpickbar');
    if (!bar) return;
    const n = libState.selSet.size;
    bar.querySelector('.lp-n').textContent = '已选 ' + n + ' 张';
    const okBtn = bar.querySelector('.lpok');
    okBtn.disabled = !n;
    okBtn.textContent = n ? '加入 ' + n + ' 张' : '加入资产';
  }

  /* 素材库预览：单击卡片就打开（以前只能选中，什么都看不到） */
  function showLibPreview(it) {
    if (!it || !it.url) return;
    const old = document.querySelector('.libview');
    if (old) old.remove();
    const box = document.createElement('div');
    box.className = 'qaframes libview';
    const head = '<div class="qfhead"><b>' + esc(it.name) + '</b><span>'
      + (it.type === 'video' ? '视频' : it.type === 'image' ? '图片' : '音频')
      + (it.dur ? ' · ' + libDurText(it.dur) : '') + '</span>'
      + '<span>' + ((it.size / 1048576).toFixed(1)) + ' MB</span>'
      + '<button type="button" class="qfclose">关闭</button></div>';
    let body;
    if (it.type === 'video') {
      body = '<video src="' + it.url + '" controls autoplay muted playsinline '
        + 'style="max-width:min(1080px,88vw);max-height:78vh;display:block;background:#000"></video>';
    } else if (it.type === 'image') {
      body = '<img src="' + it.url + '" style="max-width:min(1080px,88vw);max-height:78vh;display:block">';
    } else {
      body = '<audio src="' + it.url + '" controls autoplay style="width:min(680px,80vw)"></audio>';
    }
    box.innerHTML = '<div>' + head + body + '</div>';
    document.body.appendChild(box);
    box.addEventListener('click', e => {
      if (e.target === box || e.target.classList.contains('qfclose')) box.remove();
    });
  }

  /* 调试口：验证下载命名用（只读，不改数据） */
  window.__libDebug = {
    items: () => libData.items,
    name: (it) => downloadNameOf(nodeForMedia(it), it && it.name),
    node: (it) => { const n = nodeForMedia(it); return n ? { id: n.id, name: n.name } : null; }
  };

  function libSelectedItems() {
    return libData.items.filter(i => libState.selSet.has(i.name));
  }

  function libPatchNodes(names, newName) {
    /* 改名/删除后先把本地节点改掉，免得等刷新；服务端那边同名操作已经落盘 */
    let hit = 0;
    state.nodes.forEach(n => {
      const src = String(n.src || '');
      if (!src) return;
      const fn = decodeURIComponent(src.split('?')[0].split('/').pop());
      if (!names.has(fn)) return;
      if (newName) n.src = String(newName).replace(fn, encodeURIComponent(newName));
      else n.src = '';
      hit++;
    });
    (state.nodes || []).forEach(n => {
      (n.cands || []).forEach(cd => {
        const cs = String((cd && cd.src) || '');
        if (!cs) return;
        const fn = decodeURIComponent(cs.split('?')[0].split('/').pop());
        if (names.has(fn)) { if (newName) cd.src = '/media/' + encodeURIComponent(newName); }
      });
    });
    if (hit) { commit(); scheduleSave(); }
    return hit;
  }

  function libDownload(it, asName) {
    const n = nodeForMedia(it);
    const want = asName || (n ? downloadNameOf(n, it.name) : it.name);
    const a = document.createElement('a');
    a.href = downloadHref(it.name, want);
    a.download = want;
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  function libMultiBar() {
    const bar = libEl.querySelector('.libmultibar');
    if (!bar) return;
    bar.classList.toggle('on', !!libState.multi);
    bar.querySelector('.lm-n').textContent = '已选 ' + libState.selSet.size;
  }

  async function libBatchDelete() {
    const items = libSelectedItems();
    if (!items.length) return toast('先勾选要删的素材', 4000);
    const refs = items.filter(it => nodeForMedia(it)).length;
    const msg = '删除 ' + items.length + ' 个素材？'
      + (refs ? ('；其中 ' + refs + ' 个正被画布节点引用，删除后这些节点会变成没有结果。') : '');
    if (!confirm(msg)) return;
    try {
      const r = await fetch('/api/library/delete', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ names: items.map(i => i.name) })
      });
      const j = await r.json();
      if (!j.ok) throw new Error(j.error || '删除失败');
      libPatchNodes(new Set(j.deleted || []), null);
      toast('已删除 ' + (j.deleted || []).length + ' 个素材'
        + (j.clearedNodes ? ('，清空 ' + j.clearedNodes + ' 个节点引用') : ''), 5000);
      libState.selSet = new Set();
      loadLib();
    } catch (e) { toast('删除失败：' + (e.message || e), 5000); }
  }



  function renderLib() {
    const picking = !!libState.pick;
    libMultiBar();
    let navArr = libData.items.filter(byNav);
    /* 挑选模式：资产步只要图片，复刻步只要视频（pick.type 可指定） */
    if (picking) {
      const want = libState.pick.type || 'image';
      navArr = navArr.filter(i => i.type === want);
    }
    const c = { all: navArr.length, image: 0, video: 0, audio: 0 };
    navArr.forEach(i => { c[i.type] = (c[i.type] || 0) + 1; });

    /* 左侧数字 */
    libEl.querySelectorAll('.libnav').forEach(b => {
      b.classList.toggle('on', b.dataset.nav === libState.nav);
      const n = libData.items.filter(i => {
        if (b.dataset.nav === 'gen') return i.gen;
        if (b.dataset.nav === 'up') return !i.gen;
        return favs.has(i.name);
      }).length;
      const ln = b.querySelector('.ln');
      if (ln) ln.textContent = n ? n : '';
    });

    /* 分类 chips */
    libEl.querySelector('.libchips').innerHTML = picking ? '' :
      [['all', '全部'], ['image', '图片'], ['video', '视频'], ['audio', '音频']]
        .map(([k, label]) =>
          `<button class="libchip${libState.type === k ? ' on' : ''}" data-t="${k}">${label}<b>${c[k] || 0}</b></button>`)
        .join('');

    const list = navArr.filter(i => libState.type === 'all' || i.type === libState.type);
    libState.list = list;
    const body = libEl.querySelector('.libbody');

    if (!list.length) {
      const txt = {
        gen: ['还没有生成过视频', '在「视频」节点里写描述，点生成'],
        saved: ['当前暂无收藏', '点素材右上角的 ☆ 收进来'],
        up: ['暂无上传的资源', '把图片、视频、音频传进来']
      }[libState.nav];
      const wantType = (libState.pick && libState.pick.type) || 'image';
      const typeLabel = wantType === 'video' ? '视频' : (wantType === 'audio' ? '音频' : '图片');
      body.innerHTML = `<div class="libempty">
        <div class="le-ico">${ICO.image}</div>
        <div class="le-t">${picking ? '这里还没有' + typeLabel : txt[0]}</div>
        <div class="le-s">${picking ? '可以从上面「上传」传一个进来，或者切到别的分类' : txt[1]}</div>
        <button class="le-btn">上传</button>
      </div>`;
      libPickBar();
      return;
    }

    const groups = new Map();
    list.forEach((it, i) => {
      if (!groups.has(it.date)) groups.set(it.date, []);
      groups.get(it.date).push(libCardHtml(it, i));
    });
    body.innerHTML = [...groups.entries()]
      .map(([d, cards]) => `<div class="libdate">${d}</div><div class="libgrid">${cards.join('')}</div>`)
      .join('');

    /* 音频时长是懒加载的：渲染完再补 */
    list.forEach((it, i) => {
      if (it.type !== 'audio' || it.dur) return;
      const a = new Audio(it.url);
      a.addEventListener('loadedmetadata', () => {
        it.dur = a.duration || 0;
        const el = body.querySelector(`[data-audio="${i}"]`);
        if (el && it.dur) el.textContent = libDurText(it.dur);
      });
    });
    libPickBar();
  }

  async function loadLib() {
    try {
      const r = await fetch('/api/library');
      const j = await r.json();
      libData.items = j.items || [];
      libData.counts = j.counts || {};
    } catch (_) { libData.items = []; }
    /* 挑选时别让人先撞一堵空墙：当前分类没有目标类型，就自动挪到有的那一类 */
    if (libState.pick) {
      const want = libState.pick.type || 'image';
      const pics = nav => libData.items.filter(i => i.type === want &&
        (nav === 'gen' ? i.gen : nav === 'up' ? !i.gen : favs.has(i.name)));
      if (!pics(libState.nav).length) {
        const other = libState.nav === 'gen' ? 'up' : 'gen';
        if (pics(other).length) libState.nav = other;
      }
    }
    renderLib();
  }
  /* openLib({pick:{onDone}}) 是「挑选模式」：资产步从素材库里挑图用，别的入口照旧浏览 */
  function openLib(opt) {
    const pick = (opt && opt.pick) || null;
    libState.pick = pick;
    libState.selSet = new Set();
    libState.sel = -1;
    libState.type = 'all';
    libEl.classList.toggle('picking', !!pick);
    libEl.classList.add('on');
    libWatchStart();
    setTabUI('lib');
    const path = libEl.querySelector('#libPath');
    if (path) path.textContent = 'canvas / media · ' + (libData.items.length || '');
    libPickBar();
    loadLib();
  }
  /* 素材库开着时轻量盯一下队列：完成数涨了就重载列表，
     这样片子跑完不用关掉再打开，多选勾选状态也保留 */
  let libWatchTimer = 0;
  let libDoneMark = -1;
  function libWatchStart() {
    libWatchStop();
    libDoneMark = -1;
    libWatchTimer = setInterval(async () => {
      if (!libEl.classList.contains('on')) return;
      try {
        const d = await (await fetch('/api/library/stat')).json();
        const sig = (d.n || 0) + ':' + (d.newest || 0);
        if (libDoneMark === -1) { libDoneMark = sig; return; }
        if (sig !== libDoneMark) { libDoneMark = sig; loadLib(); }
      } catch (_) {}
    }, 4000);
  }
  function libWatchStop() {
    if (libWatchTimer) clearInterval(libWatchTimer);
    libWatchTimer = 0;
  }
  function closeLib() {
    libWatchStop();
    libEl.classList.remove('on', 'picking');
    libState.sel = -1;
    libState.pick = null;
    libState.selSet = new Set();
    setTabUI('canvas');
  }

  /* 挑好了：把选中的图交给调用方，别在面板里自己处理（资产那边要改名 + 排版） */
  function libPickDone(items) {
    if (!libState.pick || !(items || []).length) return;
    const cb = libState.pick.onDone;
    closeLib();
    if (cb) setTimeout(() => cb(items), 40);
  }
  function libPickConfirm() {
    if (!libState.pick || !libState.selSet.size) return;
    libPickDone(libData.items.filter(i => libState.selSet.has(i.name)));
  }

  function addFromLib(i) {
    const it = libState.list[i];
    if (!it) return;
    const p = centerWorld();
    const off = (state.nodes.length % 6) * 26;
    const n = addNode({
      type: it.type, x: p.x + off, y: p.y + off,
      w: it.type === 'audio' ? 320 : 340,
      h: it.type === 'audio' ? 86 : 220,
      src: it.url, name: it.name, size: it.size
    });
    closeLib();
    focusNode(n.id);
    toast('已加入画布：' + it.name);
  }

  function libUpload() {
    pickerCtx = { at: centerWorld(), refFor: null };
    /* 挑选模式按 pick.type 收文件：资产只收图，复刻只收视频 */
    picker.accept = libState.pick
      ? ((libState.pick.type === 'video' ? 'video/*' :
          libState.pick.type === 'audio' ? 'audio/*' : 'image/*'))
      : 'image/*,video/*,audio/*';
    picker.click();
  }

  libEl.addEventListener('click', e => {
    if (e.target === libEl) return closeLib();
    if (e.target.closest('.libclose')) return closeLib();
    if (e.target.closest('.lpcancel')) return closeLib();
    if (e.target.closest('.lpok')) return libPickConfirm();
    if (e.target.closest('.libup') || e.target.closest('.le-btn')) return libUpload();
    const nav = e.target.closest('.libnav');
    if (nav) { libState.nav = nav.dataset.nav; libState.type = 'all'; libState.sel = -1; renderLib(); return; }
    const chip = e.target.closest('.libchip');
    if (chip) { libState.type = chip.dataset.t; libState.sel = -1; renderLib(); return; }
    if (e.target.closest('.libmulti')) {
      libState.multi = !libState.multi;
      libState.selSet = new Set();
      libEl.classList.toggle('multi', libState.multi);
      renderLib();
      return;
    }
    if (e.target.closest('.lm-exit')) {
      libState.multi = false; libState.selSet = new Set();
      libEl.classList.remove('multi'); renderLib(); return;
    }
    if (e.target.closest('.lm-all')) {
      const all = libState.list.map(x => x.name);
      libState.selSet = (libState.selSet.size === all.length) ? new Set() : new Set(all);
      renderLib(); return;
    }
    if (e.target.closest('.lm-dl')) {
      const items = libSelectedItems();
      if (!items.length) return toast('先勾选要下载的素材', 4000);
      /* 两条素材可能对应同名节点：按节点名导出时补 -2 -3，别让后一个盖掉前一个 */
      const seen = new Map();
      items.forEach((it, k) => {
        const n = nodeForMedia(it);
        let want = n ? downloadNameOf(n, it.name) : it.name;
        const ext = extOf(it.name);
        const base = ext ? want.slice(0, want.length - ext.length) : want;
        const c = (seen.get(base) || 0) + 1;
        seen.set(base, c);
        if (c > 1) want = base + '-' + c + (extOf(want) || ext);
        setTimeout(() => libDownload(it, want), k * 320);
      });
      toast('开始下载 ' + items.length + ' 个文件', 4000);
      return;
    }
    if (e.target.closest('.lm-del')) { libBatchDelete(); return; }
    const card = e.target.closest('.libcard');
    if (!card) return;
    const i = +card.dataset.i;
    /* 多选模式：点一下勾一下，不打开预览 */
    if (libState.multi) {
      const it0 = libState.list[i];
      if (!it0) return;
      if (libState.selSet.has(it0.name)) libState.selSet.delete(it0.name);
      else libState.selSet.add(it0.name);
      renderLib();
      return;
    }
    /* 挑图模式：点一张勾一张，底部条跟着报数 */
    if (libState.pick) {
      const it = libState.list[i];
      if (!it) return;
      if (libState.selSet.has(it.name)) libState.selSet.delete(it.name); else libState.selSet.add(it.name);
      card.classList.toggle('on', libState.selSet.has(it.name));
      const dot = card.querySelector('.lpick');
      if (dot) dot.textContent = libState.selSet.has(it.name) ? '✓' : '';
      libPickBar();
      return;
    }
    const favBtn = e.target.closest('.lfav');
    if (favBtn) {
      const it = libState.list[i];
      if (!it) return;
      if (favs.has(it.name)) favs.delete(it.name); else favs.add(it.name);
      saveFavs();
      renderLib();
      return;
    }
    if (e.target.closest('.ladd')) return addFromLib(i);
    libState.sel = i;
    libEl.querySelectorAll('.libcard').forEach(c => c.classList.toggle('on', +c.dataset.i === i));
    showLibPreview(libState.list[i]);
  });
  libEl.addEventListener('dblclick', e => {
    const card = e.target.closest('.libcard');
    if (!card) return;
    const it = libState.list[+card.dataset.i];
    if (libState.pick) {
      /* 双击 = 就挑这一张，省一次确认 */
      if (!it) return;
      libPickDone([it]);
      return;
    }
    addFromLib(+card.dataset.i);
  });

  const libBtn = $('#btnLib');
  if (libBtn) libBtn.onclick = () => openLib();

  /* 轻提示 */
  let toastTimer = null;
  function toast(msg, ms) {
    let t = $('#toast');
    if (!t) {
      t = document.createElement('div');
      t.id = 'toast';
      document.body.appendChild(t);
    }
    t.textContent = msg;
    t.classList.add('on');
    clearTimeout(toastTimer);
    /* 默认 1.9 秒；质检这类要念一串结果的，自己传更长的停留时间 */
    toastTimer = setTimeout(() => t.classList.remove('on'), Math.max(1200, +ms || 1900));
  }

  /* 「正在生成，别重复点」这类必须看见的提示：正经弹一下，但一分钟最多五次，
     免得用户手快点了几下就被弹窗糊满屏 */
  const AW_POP = { at: [] };
  function awPopOnce(title, msg) {
    const now = Date.now();
    AW_POP.at = AW_POP.at.filter(t => now - t < 60000);
    if (AW_POP.at.length >= 5) return false;
    AW_POP.at.push(now);
    awShowPop(title, msg);
    return true;
  }
  function awShowPop(title, msg) {
    let el = $('#awPop');
    if (!el) {
      el = document.createElement('div');
      el.id = 'awPop';
      el.className = 'aw-pop';
      document.body.appendChild(el);
    }
    el.innerHTML = `<div class="aw-pop-box">
      <div class="aw-pop-hd"><span class="aw-pop-ic">!</span><b>${esc(title)}</b></div>
      <div class="aw-pop-tx">${esc(msg)}</div>
      <div class="aw-pop-ft"><button type="button" class="aw-pop-ok">知道了</button></div>
    </div>`;
    el.classList.add('on');
    el.dataset.shown = String((+el.dataset.shown || 0) + 1);
    el.querySelector('.aw-pop-ok').onclick = () => el.classList.remove('on');
    el.onclick = e => { if (e.target === el) el.classList.remove('on'); };
    clearTimeout(AW_POP.tm);
    AW_POP.tm = setTimeout(() => el.classList.remove('on'), 2800);
  }

  /* ============================================================ 选择 */
  /* 选择变化后：连线流光 + 对齐工具条 + 状态栏 */
  function syncSelectionUI() {
    state.edges.forEach(updateEdge);
    syncAlignBar();
    updateStatus();
  }
  function selectOnly(n, add = false) {
    if (!add) state.sel.clear();
    if (n) {
      if (add && state.sel.has(n.id)) state.sel.delete(n.id);
      else state.sel.add(n.id);
    }
    state.nodes.forEach(x => x.el.classList.toggle('sel', state.sel.has(x.id)));
    if (n) armWarm(n);
    syncSelectionUI();
  }
  /* 选中视频节点 = 有生成意图，这时才去预热参考图上传（免得一开画布就狂传） */
  function armWarm(n) {
    if (!n || !isGen(n.type)) return;
    n._warm = true;
    const imgs = sentImages(n);
    if (imgs.length) warmUploads(n, imgs);
  }
  function selectMany(ids, add = false) {
    if (!add) state.sel.clear();
    ids.forEach(id => state.sel.add(id));
    state.nodes.forEach(x => x.el.classList.toggle('sel', state.sel.has(x.id)));
    ids.forEach(id => armWarm(nodeById(id)));
    syncSelectionUI();
  }
  /* ---------------- 多选对齐 / 分布 / 打组 ---------------- */
  const movable = () => state.nodes.filter(n => state.sel.has(n.id) && n.type !== 'frame');

  /* 浮动工具条：选中 ≥2 个节点时出现在顶栏下方 */
  const alignBar = document.createElement('div');
  alignBar.className = 'aligntools';
  alignBar.innerHTML =
    `<span class="acount"></span>` +
    `<button data-a="left" title="左对齐">${sv('<path d="M2.6 2.4v11.2"/><rect x="4.6" y="4" width="8.4" height="3.2" rx="1"/><rect x="4.6" y="9" width="5.4" height="3.2" rx="1"/>')}</button>` +
    `<button data-a="hcenter" title="水平居中">${sv('<path d="M8 2.4v11.2"/><rect x="3" y="4" width="10" height="3.2" rx="1"/><rect x="5" y="9" width="6" height="3.2" rx="1"/>')}</button>` +
    `<button data-a="right" title="右对齐">${sv('<path d="M13.4 2.4v11.2"/><rect x="3" y="4" width="8.4" height="3.2" rx="1"/><rect x="6" y="9" width="5.4" height="3.2" rx="1"/>')}</button>` +
    `<span class="asep"></span>` +
    `<button data-a="top" title="顶对齐">${sv('<path d="M2.4 2.6h11.2"/><rect x="4" y="4.6" width="3.2" height="8.4" rx="1"/><rect x="9" y="4.6" width="3.2" height="5.4" rx="1"/>')}</button>` +
    `<button data-a="vcenter" title="垂直居中">${sv('<path d="M2.4 8h11.2"/><rect x="4" y="3" width="3.2" height="10" rx="1"/><rect x="9" y="5" width="3.2" height="6" rx="1"/>')}</button>` +
    `<button data-a="bottom" title="底对齐">${sv('<path d="M2.4 13.4h11.2"/><rect x="4" y="3" width="3.2" height="8.4" rx="1"/><rect x="9" y="6" width="3.2" height="5.4" rx="1"/>')}</button>` +
    `<span class="asep"></span>` +
    `<button data-a="disth" title="水平等距分布（≥3 个）">${sv('<path d="M2.4 2.6v10.8M13.6 2.6v10.8"/><rect x="6" y="4.4" width="4" height="7.2" rx="1"/>')}</button>` +
    `<button data-a="distv" title="垂直等距分布（≥3 个）">${sv('<path d="M2.6 2.4h10.8M2.6 13.6h10.8"/><rect x="4.4" y="6" width="7.2" height="4" rx="1"/>')}</button>` +
    `<span class="asep"></span>` +
    `<button data-a="group" class="strong" title="打组：把选中的节点包进一个分组框">${sv('<rect x="2.6" y="2.6" width="10.8" height="10.8" rx="2" stroke-dasharray="2.4 2.2"/>')}<span>打组</span></button>` +
    `<span class="asep"></span>` +
    `<button data-a="del" class="danger" title="删除选中的节点（也可以直接按 Delete）">${ICO.trash}<span>删除</span></button>`;
  document.body.appendChild(alignBar);
  alignBar.addEventListener('mousedown', e => { e.stopPropagation(); });
  alignBar.addEventListener('click', e => {
    const b = e.target.closest('button');
    if (!b) return;
    const a = b.dataset.a;
    if (a === 'del') {
      const ids = [...state.sel];
      if (!ids.length) return;
      removeNodes(ids);
      toast('已删除 ' + ids.length + ' 个节点');
      return;
    }
    if (a === 'group') groupSelection();
    else if (a === 'disth') distribute('h');
    else if (a === 'distv') distribute('v');
    else alignNodes(a);
  });
  function syncAlignBar() {
    const k = movable().length;
    alignBar.classList.toggle('on', k >= 2);
    const c = alignBar.querySelector('.acount');
    if (c) c.textContent = k >= 2 ? k + ' 个已选' : '';
  }

  function place(n) {
    n.el.style.left = n.x + 'px';
    n.el.style.top = n.y + 'px';
    syncTag(n);
    updateEdgesOf(n);
  }

  function alignNodes(mode) {
    const ns = movable();
    if (ns.length < 2) { toast('至少选中 2 个节点再对齐'); return; }
    const x1 = Math.min(...ns.map(n => n.x));
    const x2 = Math.max(...ns.map(n => n.x + n.w));
    const y1 = Math.min(...ns.map(n => n.y));
    const y2 = Math.max(...ns.map(n => n.y + n.h));
    ns.forEach(n => {
      if (mode === 'left') n.x = x1;
      else if (mode === 'right') n.x = x2 - n.w;
      else if (mode === 'hcenter') n.x = Math.round((x1 + x2 - n.w) / 2);
      else if (mode === 'top') n.y = y1;
      else if (mode === 'bottom') n.y = y2 - n.h;
      else if (mode === 'vcenter') n.y = Math.round((y1 + y2 - n.h) / 2);
      place(n);
    });
    commit(); scheduleSave();
    const name = {
      left: '左对齐', right: '右对齐', hcenter: '水平居中',
      top: '顶对齐', bottom: '底对齐', vcenter: '垂直居中'
    }[mode] || '对齐';
    toast(name + ' · ' + ns.length + ' 个节点');
  }

  function distribute(axis) {
    const ns = movable().slice().sort((a, b) => axis === 'h' ? a.x - b.x : a.y - b.y);
    if (ns.length < 3) { toast('等距分布至少选中 3 个节点'); return; }
    const first = ns[0], last = ns[ns.length - 1];
    if (axis === 'h') {
      const total = ns.reduce((s, n) => s + n.w, 0);
      const gap = ((last.x + last.w) - first.x - total) / (ns.length - 1);
      let cur = first.x;
      ns.forEach(n => { n.x = Math.round(cur); cur += n.w + gap; place(n); });
    } else {
      const total = ns.reduce((s, n) => s + n.h, 0);
      const gap = ((last.y + last.h) - first.y - total) / (ns.length - 1);
      let cur = first.y;
      ns.forEach(n => { n.y = Math.round(cur); cur += n.h + gap; place(n); });
    }
    commit(); scheduleSave();
    toast(axis === 'h' ? '水平等距分布' : '垂直等距分布');
  }

  /* 打组：把选中节点包进一个分组框，之后拖标题就能整组移动 */
  function groupSelection() {
    const ns = movable();
    if (!ns.length) { toast('先选中要打包的节点'); return; }
    const padX = 40, padTop = 56, padBottom = 44;
    const x1 = Math.min(...ns.map(n => n.x)) - padX;
    const y1 = Math.min(...ns.map(n => n.y)) - padTop;
    const x2 = Math.max(...ns.map(n => n.x + n.w)) + padX;
    const y2 = Math.max(...ns.map(n => n.y + n.h)) + padBottom;
    const f = addNode({
      type: 'frame', x: x1, y: y1, w: x2 - x1, h: y2 - y1,
      text: '分组 ' + (state.nodes.filter(n => n.type === 'frame').length + 1)
    }, { noSelect: true });
    selectMany([...ns.map(n => n.id), f.id]);
    commit(); scheduleSave();
    toast('已打组 · 拖分组标题可整组移动');
  }

  function removeNodes(ids) {
    const set = new Set(ids);
    state.nodes = state.nodes.filter(n => {
      if (set.has(n.id)) {
        n.el.remove(); if (n.tag) n.tag.remove();
        dom.delete(n.id); state.sel.delete(n.id); return false;
      }
      return true;
    });
    state.edges.filter(e => set.has(e.from) || set.has(e.to)).forEach(e => removeEdge(e.id, true));
    // 用户把节点全删光是明确操作，允许存成空画板（否则服务端会把这次存盘拦下来）
    if (!state.nodes.length) state.cut = true;
    // 清理指向已删除节点的引用
    state.nodes.forEach(n => {
      if (!n.refs || !n.refs.length) return;
      const before = n.refs.length;
      n.refs = n.refs.filter(r => !set.has(r.id));
      if (n.refs.length !== before) syncRefs(n);
    });
    syncAll(); commit(); scheduleSave();
  }
  function duplicate(ids) {
    const src = state.nodes.filter(n => ids.includes(n.id));
    const copy = src.map(n => {
      const d = ser(n);
      d.id = uid(); d.x = n.x + 26; d.y = n.y + 26;
      return d;
    });
    copy.forEach(d => addNode(d, { silent: true, noSelect: true }));
    selectMany(copy.map(d => d.id));
    syncAll(); commit(); scheduleSave();
  }

  /* ============================================================ 拖拽 / 缩放 */
  let drag = null, resize = null, pan = null, marq = null;

  function inFrame(x, f) {
    const cx = x.x + x.w / 2, cy = x.y + x.h / 2;
    return cx > f.x && cx < f.x + f.w && cy > f.y && cy < f.y + f.h;
  }

  /* 改名输入框的宽度跟着字数走：中文按 13px、西文按 7.2px 估一拍，
     不做真实排版测量，够用且不抖 */
  function nameW(s) {
    let w = 0;
    for (const c of String(s || '')) w += c.charCodeAt(0) > 255 ? 13 : 7.2;
    return Math.min(320, Math.max(96, Math.round(w) + 22));
  }

  function renameFrame(n, t) {
    const r = t.getBoundingClientRect();
    const inp = document.createElement('input');
    inp.className = 'ftname';
    inp.value = n.text || '分组';
    /* 必须接着标题原来的位置和高度：以前这里只 replaceWith，
       绝对定位的输入框没有 left/top，会掉到 .tags 的 (0,0) 被顶栏盖住，
       而标题已经被替换掉 —— 双击之后名字就"消失"了。
       _h 存原标题高度，syncTag 在编辑期间按同一个数重排，缩放时不跳。 */
    inp._h = r.height || 21;
    inp.style.left = Math.round(r.left) + 'px';
    inp.style.top = Math.round(r.top) + 'px';
    inp.style.width = nameW(inp.value) + 'px';
    t.replaceWith(inp);
    n.tag = inp;                      // 编辑期间缩放 / 平移仍然跟着分组框走
    inp.focus();
    inp.select();
    let closed = false;
    const done = ok => {
      if (closed) return;
      closed = true;
      const v = (inp.value || '').trim() || '分组';
      if (ok) n.text = v;
      t.textContent = n.text || '分组';
      inp.replaceWith(t);
      n.tag = t;
      syncTag(n);                     // 用标题自己的高度贴回原位
      if (ok) { commit(); scheduleSave(); }
    };
    inp.addEventListener('keydown', e => {
      if (e.key === 'Enter') { e.preventDefault(); done(true); }
      else if (e.key === 'Escape') { e.preventDefault(); done(false); }
      e.stopPropagation();
    });
    inp.addEventListener('input', () => { inp.style.width = nameW(inp.value) + 'px'; });
    inp.addEventListener('blur', () => done(true));
    inp.addEventListener('mousedown', e => e.stopPropagation());
    inp.addEventListener('dblclick', e => e.stopPropagation());
  }

  function setNodeName(n, v) {
    n.name = String(v || '').trim().slice(0, 60);
    const host = n.el && (n.type === 'video' ? $('.vname', n.el)
      : isGen(n.type) ? $('.gh-name', n.el) : $('.label', n.el));
    if (host) host.textContent = n.name || (n.type === 'genimg' ? '图片' : '视频');
    commit(); scheduleSave();
  }

  /* 所有节点都能改名：剧本便签/分组框走原来的文本编辑，生成节点走题名内联编辑 */
  /* 双击标题就地改名：视频标题条 / 图片标签 / 生成卡片题名共用一个入口，
     不用再去右键菜单翻。便签和分组框有自己的双击编辑，不抢。 */
  document.addEventListener('dblclick', e => {
    const host = e.target.closest('.gh-name, .vname, .label');
    if (!host) return;
    const box = host.closest('.node');
    const n = box && box.dataset.id && nodeById(box.dataset.id);
    if (!n || n.type === 'note' || n.type === 'frame') return;
    if (e.target.closest('.nname-input') || (n.el && $('.nname-input', n.el))) return;
    e.preventDefault();
    e.stopPropagation();
    renameNode(n);
  }, true);

  function renameNode(n) {
    if (!n) return;
    if (n.type === 'note') { const ta = n.el && $('textarea', n.el); ta && ta.focus(); return; }
    if (n.type === 'frame') { if (n.tag) renameFrame(n, n.tag); return; }
    const host = n.el && (n.type === 'video' ? $('.vname', n.el)
      : isGen(n.type) ? $('.gh-name', n.el) : $('.label', n.el));
    if (!host || !host.parentNode) return;
    const inp = document.createElement('input');
    inp.className = 'nname-input';
    inp.value = n.name || '';
    inp.placeholder = '给这个节点起个名字';
    host.parentNode.insertBefore(inp, host);
    host.style.display = 'none';
    inp.focus(); inp.select();
    let closed = false;
    const done = ok => {
      if (closed) return;
      closed = true;
      if (ok) setNodeName(n, inp.value);
      inp.replaceWith(host);
      host.style.display = '';
    };
    inp.addEventListener('keydown', e => {
      if (e.key === 'Enter') { e.preventDefault(); done(true); }
      else if (e.key === 'Escape') { e.preventDefault(); done(false); }
      e.stopPropagation();
    });
    inp.addEventListener('blur', () => done(true));
    ['mousedown', 'dblclick'].forEach(ev =>
      inp.addEventListener(ev, e => e.stopPropagation()));
  }

  function startDrag(e, n) {
    if (!state.sel.has(n.id)) selectOnly(n, e.shiftKey);
    else if (e.shiftKey) { selectOnly(n, true); if (!state.sel.has(n.id)) return; }

    const items = state.nodes.filter(x => state.sel.has(x.id)).map(x => ({ n: x, ox: x.x, oy: x.y }));
    /* 拖动分组框时带上框内的节点 */
    items.filter(it => it.n.type === 'frame').forEach(fr => {
      state.nodes.forEach(x => {
        if (x.type === 'frame' || items.some(it => it.n.id === x.id)) return;
        if (inFrame(x, fr.n)) items.push({ n: x, ox: x.x, oy: x.y });
      });
    });

    drag = { x: e.clientX, y: e.clientY, moved: false, over: null, items };
    drag.items.forEach(it => it.n.el.classList.add('drag'));
    window.addEventListener('mousemove', onDragMove);
    window.addEventListener('mouseup', onDragUp);
  }
  function onDragMove(e) {
    if (!drag) return;
    const dx = (e.clientX - drag.x) / view.k;
    const dy = (e.clientY - drag.y) / view.k;
    if (!drag.moved && Math.hypot(e.clientX - drag.x, e.clientY - drag.y) < 3) return;
    drag.moved = true;
    drag.items.forEach(it => {
      it.n.x = Math.round(it.ox + dx);
      it.n.y = Math.round(it.oy + dy);
      it.n.el.style.left = it.n.x + 'px';
      it.n.el.style.top = it.n.y + 'px';
      syncTag(it.n);
      updateEdgesOf(it.n);
    });
    // 拖到别的节点上：提示可建立关系
    if (drag.items.length === 1) {
      const el = document.elementFromPoint(e.clientX, e.clientY);
      const t = el && el.closest && el.closest('.node');
      const tn = t && t.dataset.id !== drag.items[0].n.id ? nodeById(t.dataset.id) : null;
      if (drag.over && drag.over !== tn) drag.over.el.classList.remove('drop');
      drag.over = tn;
      if (tn) tn.el.classList.add('drop');
    }
  }
  function onDragUp() {
    if (drag) {
      drag.items.forEach(it => it.n.el.classList.remove('drag'));
      if (drag.over) {
        drag.over.el.classList.remove('drop');
        const src = drag.items[0].n;
        if (drag.moved && drag.items.length === 1) {
          addEdge(src.id, drag.over.id);
          if (isGen(drag.over.type)) addRef(drag.over, src);
        }
      }
      if (drag.moved) { lastDragEnd = Date.now(); commit(); scheduleSave(); }
    }
    drag = null;
    window.removeEventListener('mousemove', onDragMove);
    window.removeEventListener('mouseup', onDragUp);
  }

  function startResize(e, n) {
    e.stopPropagation();
    resize = { n, sx: e.clientX, sy: e.clientY, w0: n.w, h0: n.h, k: view.k };
    window.addEventListener('mousemove', onResizeMove);
    window.addEventListener('mouseup', onResizeUp);
  }
  function onResizeMove(e) {
    if (!resize) return;
    const { n, sx, sy, w0, h0, k } = resize;
    n.w = clamp(Math.round(w0 + (e.clientX - sx) / k), 60, 4000);
    n.h = clamp(Math.round(h0 + (e.clientY - sy) / k), 40, 3000);
    n.el.style.width = n.w + 'px';
    n.el.style.height = n.h + 'px';
    syncTag(n);
    updateEdgesOf(n);
  }
  function onResizeUp() {
    if (resize) { commit(); scheduleSave(); }
    resize = null;
    window.removeEventListener('mousemove', onResizeMove);
    window.removeEventListener('mouseup', onResizeUp);
  }

  /* ============================================================ 画布事件 */
  function startPan(e) {
    closeMention();
    pan = { x: e.clientX, y: e.clientY, vx: view.x, vy: view.y };
    canvas.classList.add('dragging');
    window.addEventListener('mousemove', onPanMove);
    window.addEventListener('mouseup', onPanUp);
  }

  /* 点空白 = 结束编辑。
     Chromium 在点到画布底色 / 变换层这种不可聚焦的元素时，不一定把焦点从描述框
     （contenteditable 的 DIV）上拿走：光标留在框里，之后按空格、按字母就继续往那个框里打字，
     看起来像「点了一下外面，光标自己跑到旁边那张卡的描述框里去了」。
     所以任何落在非输入区上的按下动作，都统一把编辑状态收掉；松手后再兜一次，
     防浏览器在手势结束时把焦点又还回去。 */
  const IS_FIELD = 'input, textarea, select, [contenteditable="true"], .pedit, .mention, ' +
    '.ctx, .chat, .drawer, .optp, .bigv, .bedit-ed, .bedit-side';
  function endEditing() {
    const ae = document.activeElement;
    if (!ae || ae === document.body) return;
    if (!(ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA' || ae.tagName === 'SELECT' ||
      ae.isContentEditable || (ae.closest && ae.closest('[contenteditable="true"]')))) return;
    try { ae.blur(); } catch (_) {}
    try { const s = window.getSelection(); if (s && s.removeAllRanges) s.removeAllRanges(); } catch (_) {}
  }
  let blankPress = false;
  document.addEventListener('pointerdown', e => {
    if (e.button !== undefined && e.button !== 0) { blankPress = false; return; }
    blankPress = !(e.target.closest && e.target.closest(IS_FIELD));
    if (blankPress) endEditing();
  }, true);
  window.addEventListener('mouseup', e => {
    if (e.button !== 0 || !blankPress) { blankPress = false; return; }
    setTimeout(endEditing, 0);
    blankPress = false;
  }, true);

  /* 按住空格 / 抓手模式时，不论按在卡片还是输入框上，都直接平移画布 */
  canvas.addEventListener('mousedown', e => {
    if (e.button !== 0 || !(state.space || state.tool === 'hand')) return;
    if (inChrome(e.target) || e.target.closest('.mention')) return;
    e.preventDefault();
    e.stopPropagation();
    startPan(e);
  }, true);

  canvas.addEventListener('mousedown', e => {
    if (relink) return;                       // 重连拖拽中，画布不再做框选
    if (inChrome(e.target)) return;
    if (e.target.closest('.mention')) return;
    if (e.target.closest('.edges')) return;
    if (e.target.dataset.role === 'resize') { return startResize(e, nodeById(e.target.closest('.node').dataset.id)); }
    if (e.target.closest('.node')) return;

    if (state.tool === 'hand' || state.space || e.button === 1) { startPan(e); return; }
    // 框选
    closeMention();
    selectOnly(null);
    state.selEdge = null;
    state.edges.forEach(updateEdge);
    marq = { x: e.clientX, y: e.clientY };
    marqueeEl.style.display = 'block';
    marqueeEl.style.left = e.clientX + 'px';
    marqueeEl.style.top = e.clientY + 'px';
    marqueeEl.style.width = '0px';
    marqueeEl.style.height = '0px';
    window.addEventListener('mousemove', onMarqueeMove);
    window.addEventListener('mouseup', onMarqueeUp);
  });

  function onPanMove(e) {
    view.x = pan.vx + (e.clientX - pan.x);
    view.y = pan.vy + (e.clientY - pan.y);
    applyView();
  }
  function onPanUp() {
    pan = null; canvas.classList.remove('dragging'); scheduleSave();
    window.removeEventListener('mousemove', onPanMove);
    window.removeEventListener('mouseup', onPanUp);
  }

  function onMarqueeMove(e) {
    const x = Math.min(marq.x, e.clientX), y = Math.min(marq.y, e.clientY);
    const w = Math.abs(e.clientX - marq.x), h = Math.abs(e.clientY - marq.y);
    marqueeEl.style.left = x + 'px'; marqueeEl.style.top = y + 'px';
    marqueeEl.style.width = w + 'px'; marqueeEl.style.height = h + 'px';
    const ids = [];
    state.nodes.forEach(n => {
      const sx = view.x + n.x * view.k, sy = view.y + n.y * view.k;
      const sw = n.w * view.k, sh = n.h * view.k;
      if (sx < x + w && sx + sw > x && sy < y + h && sy + sh > y) ids.push(n.id);
    });
    selectMany(ids);
  }
  function onMarqueeUp() {
    marqueeEl.style.display = 'none';
    marqueeEl.style.width = '0px';
    marq = null;
    window.removeEventListener('mousemove', onMarqueeMove);
    window.removeEventListener('mouseup', onMarqueeUp);
  }

  canvas.addEventListener('wheel', e => {
    /* 光标在节点描述框 / 放大编辑 / 大视图 / 面板里时，滚轮只滚它自己，画布不许缩放 */
    if (e.target.closest('.pedit,.bedit-ed,.bedit-side,.bigv,.aw,.optp,.chat,.drawer')) return;
    e.preventDefault();
    if (mention) closeMention();
    zoomAt(e.clientX, e.clientY, Math.exp(-e.deltaY * (e.ctrlKey ? 0.0025 : 0.0016)));
  }, { passive: false });

  /* 点到别处就收起引用菜单 */
  document.addEventListener('mousedown', e => {
    if (!mention) return;
    if (e.target.closest('.mention')) return;
    if (mention.mode === 'caret' && mention.node._ed && mention.node._ed.contains(e.target)) return;
    closeMention();
  }, true);

  canvas.addEventListener('dblclick', e => {
    if (e.target.closest('.node') || inChrome(e.target) || e.target.closest('.edges')) return;
    const p = toWorld(e.clientX, e.clientY);
    const n = addNode({ type: 'note', x: p.x - 140, y: p.y - 70, w: 280, h: 150 });
    const ta = $('textarea', n.el);
    if (ta) setTimeout(() => ta.focus(), 30);
  });

  /* 右键：空白处出「添加节点」，节点上出节点菜单，连线上出连线菜单 */
  canvas.addEventListener('contextmenu', e => {
    if (e.target.closest('.pedit') || e.target.closest('textarea') ||
      e.target.closest('input') || e.target.closest('.mention') || e.target.closest('.ctx')) return;
    const eg = e.target.closest('.edges g');
    if (eg && eg.dataset.id) {
      e.preventDefault();
      e.stopPropagation();
      closeMention();
      openEdgeMenu(eg.dataset.id, e.clientX, e.clientY);
      return;
    }
    e.preventDefault();
    closeMention();
    const p = toWorld(e.clientX, e.clientY);
    const el = e.target.closest('.node');
    if (el && el.dataset.id) {
      const n = nodeById(el.dataset.id);
      if (n) { selectOnly(n); openNodeMenu(e.clientX, e.clientY, n); }
      return;
    }
    addPoint = p;
    openAddMenu(e.clientX, e.clientY);
  });

  /* ============================================================ 上传 */
  let pickerCtx = { at: null, refFor: null };

  /* 判断文件属于哪一类：优先看 MIME，没有 MIME 就退回看扩展名
     （从某些软件拖出来、或系统未注册的类型，f.type 会是空的） */
  const EXT_KIND = {
    jpg: 'image', jpeg: 'image', png: 'image', gif: 'image', webp: 'image',
    avif: 'image', bmp: 'image', heic: 'image', svg: 'image',
    mp4: 'video', mov: 'video', webm: 'video', m4v: 'video', mkv: 'video', avi: 'video',
    mp3: 'audio', wav: 'audio', m4a: 'audio', aac: 'audio', flac: 'audio', ogg: 'audio'
  };
  function kindOf(f) {
    const m = /^(image|video|audio)\//.exec(f.type || '');
    if (m) return m[1];
    const ext = (f.name.match(/\.([^.]+)$/) || ['', ''])[1].toLowerCase();
    return EXT_KIND[ext] || '';
  }

  /* 文件指纹：和 server.py 的 _raw_key 保持一致
     （大小 + 首尾各 256KB 的 SHA-1），两边算出同一个值才配得上「重复」。 */
  async function fileFp(f) {
    try {
      if (!(window.crypto && crypto.subtle) || !f.slice) return '';
      const N = 256 * 1024;
      const parts = [new TextEncoder().encode(String(f.size)),
                     new Uint8Array(await f.slice(0, N).arrayBuffer())];
      if (f.size > 512 * 1024) {
        parts.push(new Uint8Array(await f.slice(Math.max(0, f.size - N)).arrayBuffer()));
      }
      const total = parts.reduce((a, p) => a + p.length, 0);
      const buf = new Uint8Array(total);
      let off = 0;
      for (const p of parts) { buf.set(p, off); off += p.length; }
      const d = await crypto.subtle.digest('SHA-1', buf);
      return [...new Uint8Array(d)].map(b => b.toString(16).padStart(2, '0')).join('');
    } catch (_) { return ''; }
  }

  /* 查重结果弹窗：让用户逐个决定「用已有的 / 仍要上传 / 跳过」
     返回 {文件下标: 决定}；返回 null 表示整次上传取消 */
  function askDup(found, list) {
    return new Promise(resolve => {
      const mask = $('#dupMask'), listEl = $('#dupList');
      listEl.innerHTML = '';
      found.forEach((d, i) => {
        const f = list[d.key] || {};
        const m = d.match || {};
        const thumb = m.type === 'image'
          ? `<img src="${esc(m.url)}" alt="">`
          : m.type === 'video'
            ? `<video src="${esc(m.url)}" muted preload="metadata"></video>`
            : '♪';
        const row = document.createElement('div');
        row.className = 'duprow';
        row.innerHTML = `
          <div class="di">${thumb}</div>
          <div class="dmain">
            <div class="dn">${esc(f.name || d.name || '')}</div>
            <div class="dm">已有 ${esc(m.name || '')} · ${fmtSize(m.size)} · ${esc(m.date || '')}</div>
          </div>
          <select data-i="${i}">
            <option value="reuse">用已有的</option>
            <option value="upload">仍要上传</option>
            <option value="skip">跳过</option>
          </select>`;
        listEl.appendChild(row);
      });
      $('#dupTitle').textContent = `有 ${found.length} 个文件在素材库里已存在`;
      const close = () => { mask.classList.remove('on'); };
      const collect = () => {
        const out = {};
        [...listEl.querySelectorAll('select')].forEach(s => { out[+s.dataset.i] = s.value; });
        return out;
      };
      const finish = v => { close(); resolve(v); };
      $('#dupOk').onclick = () => finish(collect());
      $('#dupSkipAll').onclick = () => {
        const v = {}; found.forEach((_, i) => { v[i] = 'skip'; }); finish(v);
      };
      $('#dupCancel').onclick = () => finish(null);
      $('#dupClose').onclick = () => finish(null);
      mask.classList.add('on');
    });
  }

  async function uploadFiles(files, at) {
    const list = [...files].filter(f => kindOf(f));
    if (!list.length) { alert('只支持图片、视频、音频文件'); return []; }

    /* 1) 先探一遍：算指纹 → 问服务端素材库里有没有一样的 */
    const able = [];
    for (let j = 0; j < list.length; j++) {
      const fp = await fileFp(list[j]);
      if (fp) able.push({ key: j, fp });
    }
    let byFile = {};          // 文件下标 → reuse / upload / skip
    const matchOf = {};       // 文件下标 → 已有素材
    if (able.length) {
      let found = [];
      try {
        const r = await fetch('/api/check', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            items: able.map(a => ({ key: a.key, name: list[a.key].name,
                                    size: list[a.key].size, fp: a.fp }))
          })
        });
        if (r.ok) found = (await r.json()).dups || [];
      } catch (_) { found = []; }
      if (found.length) {
        const pick = await askDup(found, list);
        if (pick === null) return [];                 // 用户取消这次上传
        found.forEach((d, i) => { byFile[d.key] = pick[i] || 'reuse'; matchOf[d.key] = d.match; });
      }
    }

    /* 2) 按决定逐个处理 */
    const base = at || centerWorld();
    const made = [];
    let i = 0;
    for (let j = 0; j < list.length; j++) {
      const f = list[j];
      const act = byFile[j] || '';
      if (act === 'skip') continue;

      /* 用已有的：不重新上传，节点直接指向素材库里那份文件 */
      if (act === 'reuse' && matchOf[j]) {
        const m = matchOf[j];
        const type = m.type || kindOf(f);
        const n = addNode({
          type,
          x: Math.round(base.x + i * 28),
          y: Math.round(base.y + i * 28),
          w: type === 'audio' ? 300 : 320,
          h: type === 'audio' ? 86 : 200,
          name: m.name,
          src: m.url,
          size: m.size,
          refs: []
        }, { noSelect: true });
        made.push(n); i++;
        continue;
      }

      const type = kindOf(f);
      const n = addNode({
        type,
        x: Math.round(base.x + i * 28),
        y: Math.round(base.y + i * 28),
        w: type === 'audio' ? 300 : 320,
        h: type === 'audio' ? 86 : 200,
        name: f.name,
        refs: []
      }, { noSelect: true });
      made.push(n);
      i++;
      try {
        const qs = '?name=' + encodeURIComponent(f.name) + (act === 'upload' ? '&dup=1' : '');
        const r = await fetch('/api/upload' + qs, {
          method: 'POST', headers: { 'Content-Type': f.type || 'application/octet-stream' }, body: f
        });
        const j2 = await r.json();
        if (!r.ok) throw new Error(j2.error || 'HTTP ' + r.status);
        n.src = j2.url; n.size = j2.size;
        /* 重复上传的，显示名也带上 (2)，和文件对得上 */
        if (j2.label) {
          const ext = (f.name.match(/\.[^.]+$/) || [''])[0];
          n.name = f.name.slice(0, f.name.length - ext.length) + ' ' + j2.label + ext;
        }
        fillContent(n, $('.box', n.el));
        commit(); scheduleSave();
      } catch (err) {
        n.error = String(err.message || err);
        $('.box', n.el).insertBefore(ph('上传失败'), $('.box', n.el).firstChild);
      }
    }
    syncAll();
    return made;
  }

  $('#btnUpload').onclick = () => {
    pickerCtx = { at: centerWorld(), refFor: null };
    picker.accept = 'image/*,video/*,audio/*';
    picker.click();
  };

  /* 状态栏：一键打开素材文件夹（上传的文件、生成的视频都在这儿） */
  const mediaDirBtn = $('#btnMediaDir');
  if (mediaDirBtn) mediaDirBtn.onclick = e => { e.stopPropagation(); revealMedia(null); };
  picker.onchange = async () => {
    const files = [...picker.files];
    picker.value = '';
    const ctx = pickerCtx;
    pickerCtx = { at: null, refFor: null };
    const made = await uploadFiles(files, ctx.at);
    if (ctx.refFor && nodeById(ctx.refFor.id)) {
      made.filter(m => m.src).forEach(m => addRef(ctx.refFor, m));
    }
    /* 素材库开着就顺手刷新一下列表 */
    if (libEl.classList.contains('on')) setTimeout(loadLib, 300);
  };

  let dragDepth = 0;
  window.addEventListener('dragenter', e => {
    if (![...(e.dataTransfer.types || [])].includes('Files')) return;
    dragDepth++; dropEl.classList.add('on');
  });
  window.addEventListener('dragover', e => { e.preventDefault(); });
  window.addEventListener('dragleave', () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) dropEl.classList.remove('on');
  });
  window.addEventListener('drop', async e => {
    e.preventDefault();
    dragDepth = 0; dropEl.classList.remove('on');
    const files = [...(e.dataTransfer.files || [])];
    if (!files.length) return;
    const p = toWorld(e.clientX, e.clientY);
    await uploadFiles(files, { x: p.x - 40, y: p.y - 40 });
  });

  window.addEventListener('paste', async e => {
    const items = [...(e.clipboardData.items || [])].filter(i => i.kind === 'file');
    if (!items.length) return;
    const files = items.map(i => i.getAsFile()).filter(Boolean);
    if (files.length) { e.preventDefault(); uploadFiles(files, centerWorld()); }
  });

  /* ============================================================ 生成节点 */
  function fmtElapsed(s) {
    s = Math.max(0, Math.round(s));
    return s < 60 ? s + 's' : Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
  }
  /* 标题条上的计时：生成中走秒，完成后定格为「用时 xx」 */
  function paintTimer(n) {
    const el = n.el && $('.gh-timer', n.el);
    if (!el) return;
    if (n.status === 'wait') {
      /* 排队中还没开始跑：以前这里走 run 分支，没有 start 时间就算出「已用 0s」 */
      el.className = 'gh-timer wait';
      el.textContent = '排队中';
      el.title = '还没轮到它，队列在前面排队';
    } else if (n.status === 'run') {
      if (!n.startedAt) {
        el.className = 'gh-timer wait';
        el.textContent = '排队中';
        el.title = '还没拿到开始时间，仍在队列里';
        return;
      }
      const s = (Date.now() - n.startedAt) / 1000;
      el.className = 'gh-timer run';
      el.textContent = '已用 ' + fmtElapsed(s);
      el.title = '开始于 ' + new Date(n.startedAt).toLocaleTimeString();
    } else if (n.elapsed) {
      el.className = 'gh-timer done';
      el.textContent = '用时 ' + fmtElapsed(n.elapsed);
      el.title = '这次生成一共等了 ' + fmtElapsed(n.elapsed);
    } else if (n.status === 'err' && n.startedAt) {
      el.className = 'gh-timer err';
      el.textContent = '耗时 ' + fmtElapsed((Date.now() - n.startedAt) / 1000) + ' · 失败';
    } else {
      el.className = 'gh-timer';
      el.textContent = '';
    }
  }
  /* 图片走另一条链路：同步出图，服务端顺手存到 media，前端拿本地地址直接用 */
  /* 把节点派给 WorkBuddy：节点上记 job 号、模型下拉落到 WorkBuddy，
     面板和卡片都立刻显示「已派单 · 等取单」，不用再回对话催。 */
  /* 派单之后，不管面板开没开，都要把结果拉回来。
     以前只有资产面板开着才轮询：用户在画布上点「积分」，服务端早就把图出好了，
     卡片却还写着「出图中」、按钮还禁着 —— 看上去就是「怎么还是生成不了」。 */
  function wbSyncWatch() {
    if (wbSyncWatch.timer) return;
    wbSyncWatch.timer = setInterval(async () => {
      const live = state.nodes.filter(n => n.type === 'genimg' && !n.src &&
        ['waiting', 'running', 'run'].indexOf(String(n.status || '')) >= 0);
      if (!live.length) { clearInterval(wbSyncWatch.timer); wbSyncWatch.timer = 0; return; }
      try {
        await syncGenFromServer();
      } catch (_) {}
    }, 4000);
  }

  async function wbEnqueue(nodes) {
    const list = (nodes || []).filter(Boolean);
    if (!list.length) return null;
    const r = await fetch('/api/wb/enqueue', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ b: boardId, ids: list.map(n => n.id) })
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || '派单失败');
    const byNode = {};
    (d.jobs || []).forEach(j => { byNode[j.node] = j; });
    list.forEach(n => {
      n.imgModel = 'workbuddy';
      n.wbJob = (byNode[n.id] || {}).id || n.wbJob || '';
      n.status = 'running'; n.error = ''; n.warn = '';
      /* 卡片底栏的下拉要跟着变，不然还写着「模型默认」，看不出是派给谁了 */
      const sel = n.el && n.el.querySelector('select[data-f="imgModel"]');
      if (sel) {
        sel.value = 'workbuddy';
        if (IMG_WB) sel.title = IMG_WB.title;
      }
      try { refreshGen(n); } catch (_) {}
    });
    commit(); scheduleSave();
    try { awAssetPollStart(); } catch (_) {}
    try { wbSyncWatch(); } catch (_) {}
    return d;
  }

  async function runGenImg(n) {
    if (!n.prompt || !n.prompt.trim()) { n._ed && n._ed.focus(); return; }
    /* 模型选的是 WorkBuddy 就别往出图接口发（那边不认这个名字），直接派单 */
    if (n.imgModel === 'workbuddy') {
      try {
        await wbEnqueue([n]);
        toast('已派给 WorkBuddy，出好会自己贴到这张卡上');
        try { awLoadAssets(); } catch (_) {}
      } catch (e) {
        n.status = 'err'; n.error = String((e && e.message) || e);
        refreshGen(n);
        toast(n.error);
      }
      return;
    }
    n._warm = true;
    n.error = ''; n.warn = ''; n.status = 'run'; n.progress = 0;
    n.startedAt = Date.now(); n.elapsed = 0;
    refreshGen(n);
    try {
      const r = await fetch('/api/genimg', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          prompt: n.prompt,
          ratio: n.ratio || '1:1',
          quality: n.quality || '1K',
          model: n.imgModel || '',        // 空 = 用接口里配的那个模型
          name: baseNameOf(n),
          images: sentImages(n)           // 纯文生图模型会忽略它，并在 note 里说明
        })
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
      n.taskId = j.task_id || '';
      if (j.note) n.warn = j.note;
      if (j.warn) n.warn = (n.warn ? n.warn + '；' : '') + j.warn;
      if (j.status === 'SUCCESS' && j.url) {
        n.status = 'ok'; n.src = j.url;
        n.elapsed = Math.round((Date.now() - (n.startedAt || Date.now())) / 1000);
        if (j.local) n.name = j.local;
        if (n.assetLabel) assetNameBack(n);      /* 资产图收成规范名 */
        pushHistory(n);
        fillContent(n, $('.box', n.el));
        commit(); scheduleSave(); refreshGen(n);
        // 图出来后节点必须自己长高，否则底栏被 overflow 裁掉
        requestAnimationFrame(() => fitGenHeight(n, 430));
        setTimeout(() => fitGenHeight(n), 320);
        toast(j.local ? ('已生成并保存：media / ' + j.local)
          : '已生成，但没存到本地（链接会过期）');
        return;
      }
      pollGen(n);                       // 有些接口仍会给 task_id，交给轮询
    } catch (err) {
      n.status = 'err'; n.error = String(err.message || err);
      refreshGen(n);
    }
  }
  async function runGen(n) {
    if (n.type === 'genimg') return runGenImg(n);
    if (!n.prompt || !n.prompt.trim()) { n._ed && n._ed.focus(); return; }
    const mode = modeOf(n);
    const imgs = sentImages(n);
    n._warm = true;
    n.error = ''; n.warn = ''; n.status = 'run'; n.progress = 0;
    n.startedAt = Date.now(); n.elapsed = 0;
    refreshGen(n);
    try {
      const r = await fetch('/api/generate', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          prompt: n.prompt, duration: n.duration,
          resolution: n.resolution, ratio: n.ratio,
          model: n.model || '',
          provider: n.prov || '',
          mode: mode,                 // ref = 多图参考 / first = 首帧 / text
          images: imgs,               // 顺序即 图1、图2…（服务端换成公网 URL 再提交）
          videos: sentVideos(n),      // 参考视频（只 ref 模式发，最多 3 段）
          refs: n.refs.map(x => ({ id: x.id, type: x.type, name: x.name }))
        })
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
      n.taskId = j.task_id;
      if (j.mode && j.mode !== mode) n.genMode = j.mode;   // 服务端退回首帧时同步回来
      if (j.note) n.warn = j.note;
      if (j.warn) n.warn = (n.warn ? n.warn + '；' : '') + j.warn;
      n._sent = imgs;
      commit(); scheduleSave();
      pollGen(n);
    } catch (err) {
      n.status = 'err'; n.error = String(err.message || err);
      refreshGen(n);
    }
  }
  function pollGen(n) {
    /* 连续问不到状态时的兜底：服务重启 / 接口 500 会让 fetch 直接抛，
       以前 catch 静默吞掉，节点就永远停在「生成中」——上游早就出片了。
       这里数连续失败次数，到第 6 次（约 18 秒）就在节点上明说，让人知道该刷新。 */
    let miss = 0;
    const HINT = '连续查不到任务状态（画布服务可能重启过），刷新页面 Ctrl+F5 可继续';
    const timer = setInterval(async () => {
      if (!nodeById(n.id)) return clearInterval(timer);
      try {
        const r = await fetch('/api/task?id=' + encodeURIComponent(n.taskId) +
          '&name=' + encodeURIComponent(baseNameOf(n)));
        const j = await r.json();
        if (miss && n.warn === HINT) { n.warn = ''; refreshGen(n); }
        miss = 0;
        if (!r.ok) {
          n.status = 'err'; n.error = (j.error && (j.error.message || j.error)) || '模型报错';
          refreshGen(n); return clearInterval(timer);
        }
        if (j.status === 'SUCCESS' && j.url) {
          n.status = 'ok'; n.src = j.url;
          n.elapsed = n.startedAt ? Math.round((Date.now() - n.startedAt) / 1000) : 0;
          if (j.local) n.name = j.local;
          if (n.assetLabel) assetNameBack(n);
          if (!j.local && j.remote) {
            /* 服务端没能存到本地：链接是临时的，提醒一句 */
            n.error = '';
            n.warn = '视频只在上游临时链接上，点「下载视频」立即存到本地'
              + (j.saved_error ? '（保存失败：' + String(j.saved_error).slice(0, 70) + '）' : '');
          }
          pushHistory(n);
          fillContent(n, $('.box', n.el));      // 重建内容，右侧出现预览
          commit(); scheduleSave(); clearInterval(timer);
          toast(j.local ? ('已生成并保存：media / ' + j.local)
            : '已生成，但没能存到本地（链接会过期，请尽快下载）');
          refreshGen(n);
        } else if (String(j.status).startsWith('FAIL')) {
          n.status = 'err'; n.error = j.error || '生成失败'; refreshGen(n); clearInterval(timer);
        } else {
          n.status = 'run'; n.progress = j.progress; refreshGen(n);
        }
      } catch {
        /* 单次网络抖动先忍着；连续 6 次（约 18 秒）还问不到就在节点上说清楚 */
        miss += 1;
        if (miss === 6) { n.warn = HINT; refreshGen(n); }
      }
    }, 3000);
  }
  function refreshGen(n) {
    const box = $('.box', n.el);
    if (!box) return;
    const prog = $('.prog', box), msg = $('.msg', box), btn = $('.send', box);
    if (!prog) return;
    /* waiting / running 是 WorkBuddy 派单后的两个状态：卡片上得有动静，
       不然用户看到的就是一张空卡，不知道到底在不在跑。 */
    const wbWait = n.status === 'waiting', wbRun = n.status === 'running';
    const running = n.status === 'run' || n.status === 'wait' || wbWait || wbRun;
    prog.classList.toggle('on', running);
    prog.classList.toggle('wb', wbWait || wbRun);
    if (running && !wbWait && !wbRun) {
      const pct = parseInt(String(n.progress || '').replace('%', '')) || 4;
      $('i', prog).style.width = pct + '%';
    }
    const isLocal = !!mediaFile(n);
    msg.classList.toggle('on', !!n.error || !!n.warn || n.status === 'ok' || running);
    msg.classList.toggle('err', !!n.error);
    msg.classList.toggle('warn', !n.error && !!n.warn);
    let runMsg = '';
    if (wbWait) {
      runMsg = '已派单 · 等 WorkBuddy 取单';
    } else if (wbRun) {
      runMsg = 'WorkBuddy 正在出图…';
    } else if (n.status === 'wait') {
      runMsg = sentImages(n).length
        ? ('排队中 · 参考 ' + sentImages(n).length + ' 张，还没轮到它')
        : '排队中 · 还没轮到它';
    } else if (n.status === 'run') {
      const m = modeOf(n);
      const sent = sentImages(n);
      runMsg = m === 'first' && sent.length
        ? ('生成中 · 首帧：' + sent[0])
        : m === 'ref' && sent.length
          ? ('生成中 · 参考 ' + sent.length + ' 张（' + sent.map((_, i) => '图' + (i + 1)).join(' ') + '）')
          : '生成中 · 纯文字（未带任何图片）';
    }
    const okMsg = n.status === 'ok'
      ? ((n.type === 'genimg'
        ? (isLocal ? '已保存到本地 media' : '已生成（链接会过期，尽快下载）')
        : (isLocal ? '已保存到本地，点画面即可播放' : '已生成，点画面播放')) +
        (n.elapsed ? ' · 用时 ' + fmtElapsed(n.elapsed) : ''))
      : '';
    msg.textContent = n.error || n.warn || (running ? runMsg : okMsg);
    if (btn) {
      // 生成中才禁用，文案按节点类型走（图片节点不再假禁用）
      btn.disabled = running;
      btn.title = running ? '生成中…' : (n.type === 'genimg' ? '生成图片' : '生成视频');
      btn.innerHTML = running ? '<span class="spin"></span>' : ICO.arrow;
    }
    paintTimer(n);
    syncCost(n);
    requestAnimationFrame(() => fitGenHeight(n));
  }

  /* ============================================================ 复制 / 粘贴 */
  let clipboard = null, pasteN = 0;
  function copySel() {
    const ids = new Set(state.sel);
    if (!ids.size) return;
    clipboard = {
      nodes: state.nodes.filter(n => ids.has(n.id)).map(ser),
      edges: state.edges.filter(e => ids.has(e.from) && ids.has(e.to)).map(serEdge)
    };
    pasteN = 0;
    toast('已复制 ' + clipboard.nodes.length + ' 个节点');
  }
  function pasteClip() {
    if (!clipboard || !clipboard.nodes.length) return;
    pasteN++;
    const off = 30 * pasteN;
    const idmap = new Map();
    const created = clipboard.nodes.map(d => {
      const nd = JSON.parse(JSON.stringify(d));
      idmap.set(nd.id, uid());
      nd.id = idmap.get(nd.id);
      nd.x = (nd.x || 0) + off;
      nd.y = (nd.y || 0) + off;
      return nd;
    });
    created.forEach(nd => {
      if (Array.isArray(nd.refs)) nd.refs = nd.refs.map(r => ({ id: idmap.get(r.id) || r.id, name: r.name, type: r.type }));
    });
    created.forEach(d => addNode(d, { silent: true, noSelect: true }));
    clipboard.edges.forEach(e => state.edges.push({
      id: uid('e'), from: idmap.get(e.from) || e.from, to: idmap.get(e.to) || e.to, kind: e.kind
    }));
    /* 引用关系也要重新连线（引用对象可能没被一起复制） */
    created.forEach(d => {
      (d.refs || []).forEach(r => addEdge(r.id, d.id, 'ref', true));
    });
    selectMany(created.map(d => d.id));
    syncAll(); commit(); scheduleSave();
  }

  /* ============================================================ 右键菜单 */
  let ctxMenu = null;
  let addPoint = { x: 0, y: 0 };

  function ctxOpen(x, y, cfg) {
    ctxClose();
    const el = document.createElement('div');
    el.className = 'ctx' + (cfg.wide ? ' wide' : '');
    el.innerHTML =
      `<div class="chead"><span>${cfg.title || ''}</span><kbd>Esc</kbd></div>` +
      (cfg.search ? `<div class="csearch">${ICO.search}<input placeholder="搜索节点…" spellcheck="false"></div>` : '') +
      `<div class="clist"></div>` +
      (cfg.foot ? `<div class="cfoot">${cfg.foot}</div>` : '');
    document.body.appendChild(el);
    ctxMenu = { el, items: cfg.items.slice(), idx: 0, kw: '', shown: [], empty: cfg.empty || '' };
    if (cfg.search) {
      const inp = el.querySelector('.csearch input');
      inp.addEventListener('input', () => { ctxMenu.kw = inp.value; ctxMenu.idx = 0; ctxDraw(); });
      setTimeout(() => inp.focus(), 0);
    }
    ctxDraw();
    el.style.left = Math.max(8, Math.min(x, innerWidth - el.offsetWidth - 8)) + 'px';
    const top0 = cfg.place === 'above' ? y - el.offsetHeight - 12 : y;
    el.style.top = Math.max(8, Math.min(top0, innerHeight - el.offsetHeight - 8)) + 'px';
    document.addEventListener('mousedown', ctxOutside, true);
    document.addEventListener('keydown', ctxKeys, true);
    window.addEventListener('blur', ctxClose);
  }

  function ctxClose() {
    if (!ctxMenu) return;
    ctxMenu.el.remove();
    ctxMenu = null;
    document.removeEventListener('mousedown', ctxOutside, true);
    document.removeEventListener('keydown', ctxKeys, true);
    window.removeEventListener('blur', ctxClose);
  }

  function ctxOutside(e) {
    if (ctxMenu && !ctxMenu.el.contains(e.target)) ctxClose();
  }

  function ctxKeys(e) {
    if (!ctxMenu) return;
    if (e.isComposing) return;
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); ctxClose(); return; }
    if (e.key === 'ArrowDown') { e.preventDefault(); e.stopPropagation(); ctxMove(1); return; }
    if (e.key === 'ArrowUp') { e.preventDefault(); e.stopPropagation(); ctxMove(-1); return; }
    if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); ctxPick(ctxMenu.idx); return; }
  }

  function ctxMove(d) {
    if (!ctxMenu || !ctxMenu.shown.length) return;
    ctxMenu.idx = (ctxMenu.idx + d + ctxMenu.shown.length) % ctxMenu.shown.length;
    ctxHighlight();
  }

  function ctxHighlight() {
    if (!ctxMenu) return;
    ctxMenu.el.querySelectorAll('.ctxrow').forEach((r, i) => r.classList.toggle('on', i === ctxMenu.idx));
    const on = ctxMenu.el.querySelector('.ctxrow.on');
    if (on) on.scrollIntoView({ block: 'nearest' });
  }

  function ctxDraw() {
    if (!ctxMenu) return;
    const list = ctxMenu.el.querySelector('.clist');
    const kw = (ctxMenu.kw || '').trim().toLowerCase();
    const shown = ctxMenu.items.filter(it =>
      !kw || (it.label + ' ' + (it.sub || '') + ' ' + (it.kw || '')).toLowerCase().includes(kw));
    ctxMenu.shown = shown;
    list.innerHTML = '';
    if (!shown.length) { list.innerHTML = `<div class="cempty">${ctxMenu.empty || '没有匹配的节点'}</div>`; return; }
    ctxMenu.idx = clamp(ctxMenu.idx, 0, shown.length - 1);
    shown.forEach((it, i) => {
      const row = document.createElement('div');
      row.className = 'ctxrow';
      if (it.disabled) row.style.opacity = '.42';
      row.innerHTML = `<span class="ci">${ICO[it.icon] || ''}</span>` +
        `<span class="cl">${it.label}${it.sub ? `<small>${it.sub}</small>` : ''}</span>` +
        (it.tag ? `<span class="tag${it.beta ? ' beta' : ''}">${it.tag}</span>` : '');
      row.addEventListener('mouseenter', () => { ctxMenu.idx = i; ctxHighlight(); });
      row.addEventListener('mousedown', e => e.preventDefault());
      row.addEventListener('click', e => {
        e.stopPropagation();
        if (it.disabled) return;
        ctxPick(i);
      });
      list.appendChild(row);
    });
    ctxHighlight();
  }

  function ctxPick(i) {
    if (!ctxMenu) return;
    const it = ctxMenu.shown[i];
    if (!it || it.disabled) return;
    const fn = it.act;
    ctxClose();
    if (fn) fn();
  }

  /* 只放「从这里长出一个新节点」的动作。
     上传不在这里：拖文件进来、⌘V 粘贴、工具坞的上传键、空状态第一张卡都能传，
     菜单里再放一条只是把同一个动作抄了第五遍。
     分组框也不在这里：分组是「选中若干节点 → 打组」，先有内容才有框；
     从空菜单里插一个空框，是一次没有任何东西可框的操作。 */
  const ADD_ITEMS = [
    { icon: 'text', label: '文本', sub: '写描述、备注、分镜说明', kw: 'text note 便签 文字', act: () => addByKind('note') },
    { icon: 'script', label: '脚本', sub: '场景 · 时间 · 镜头 · 台词', kw: 'script 剧本 分镜', act: () => addByKind('script') },
    { icon: 'gen', label: '视频', sub: '生成视频的节点', tag: 'NEW', kw: 'gen video 生成 视频', act: () => addByKind('gen') },
    { icon: 'image', label: '图片', sub: '生成图片的节点', kw: 'image 图片 生成 生图', act: () => addByKind('genimg') }
  ];

  function openAddMenu(x, y) {
    ctxOpen(x, y, {
      title: '添加节点',
      search: true,
      wide: true,
      place: 'auto',
      items: ADD_ITEMS,
      empty: '没有这一项。上传：拖文件进画布；分组：选中节点后打组',
      foot: '拖文件进画布上传 · 选中多个节点可打组'
    });
  }

  /* ============================================================ 剧本 → 镜头表
     一键自动化的第一段：把一段文字拆成 N 个镜头节点，串成一条链。
     每张卡都带着原始 shot 结构，后面出图/出视频只读它，不再重新理解剧本。 */
  const splitting = new Set();

  async function doSplit(src) {
    if (splitting.has(src.id)) return;
    const text = String(src.text || '').trim();
    if (!text) {
      toast('这个节点还没写内容，先写几段剧本');
      const ta = $('textarea', src.el);
      if (ta) ta.focus();
      return;
    }
    splitting.add(src.id);
    src.el.classList.add('is-splitting');
    try {
      const r = await fetch('/api/split', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text })
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || '拆分失败');
      const shots = d.shots || [];
      if (!shots.length) throw new Error('没拆出镜头，剧本可能太短了');
      const made = layoutShotCards(src, shots);
      toast(d.note || ('拆出 ' + shots.length + ' 个镜头'));
      if (made.length) setTimeout(() => { const b = $('#btnFit'); if (b) b.click(); }, 80);
    } catch (e) {
      toast(String((e && e.message) || e));
    } finally {
      splitting.delete(src.id);
      src.el.classList.remove('is-splitting');
    }
  }

  /* 镜头题名：编号 + 中文短标题（"#3 林晚抬眼看向王振"），别只写「#3 中景」。
     优先模型给的中文 title，其次中文 desc，再次中文台词；
     英文 desc 不再硬截成「#2 Lin Wan d」这种碎词，干脆只留编号。 */
  const CJK_RE = /[一-鿿]/;
  function oneLine(txt) {
    return String(txt || '').split(String.fromCharCode(10)).join('。')
      .replace(/[（(][^）)]*[）)]/g, '').trim();
  }
  function cjkShort(txt, n) {
    const parts = oneLine(txt).split(/[。！？；，,]/).map(x => x.trim()).filter(Boolean);
    const cap = n || 12;
    let out = '';
    for (const p of parts) {
      if (!out) out = p;
      else if (out.length + 1 + p.length <= cap) out = out + '，' + p;
      else break;
      if (out.length >= cap - 2) break;
    }
    return out.slice(0, cap).replace(/^，+|，+$/g, '').trim();
  }
  function speechOf(txt) {
    return oneLine(txt).replace(/^[^：:]{1,24}[：:]/, '').trim();
  }
  function shotTitle(s, i) {
    const no = '#' + ((s && s.no) || i + 1);
    const t = cjkShort(s && s.title);
    if (t && CJK_RE.test(t)) return no + ' ' + t;
    const d = cjkShort(s && s.desc);
    if (d && CJK_RE.test(d)) return no + ' ' + d;
    const line = cjkShort(speechOf(s && s.dialogue));
    if (line && CJK_RE.test(line)) return no + ' ' + line;
    return no;
  }

  /* 图片区固定宽度；视频区永远在它右边，互不重叠。
     自动化（后端一键）也是同一套坐标：IMG_X → IMG_COLS → VIDEO_GAP。 */
  const IMG_X = 520, IMG_W = 560, IMG_GX = 40, IMG_COLS = 3, VIDEO_GAP = 240;
  const VIDEO_ZONE_X = IMG_X + IMG_COLS * (IMG_W + IMG_GX) - IMG_GX + VIDEO_GAP;
  function videoZoneX() {
    return VIDEO_ZONE_X;   /* 固定分区：图片永远占左边，视频永远在右边，绝不互压 */
  }

  function layoutShotCards(src, shots) {
    // 同一个剧本重复拆时，先收掉上一批（镜头 + 场次标题），别叠成两套
    const old = (src.splitIds || []).map(nodeById).filter(Boolean);
    if (old.length) {
      removeNodes(old.map(x => x.id));
      src.splitIds = [];
    }

    // gen 节点在 addNode 里被强制成 560×430；这里必须用真实尺寸，否则相邻列会重叠
    const CW = 560, CH = 430, GX = 60, GY = 72;
    const COLS = 2;          // 每场两列，画布不至于过宽
    const GROUP_GAP = 90;    // 场次之间留白，用间距分区，不再画横条
    const x0 = videoZoneX();  // 图片区右边，视频自己一块
    let y = Math.round(src.y);

    // 按 scene 分组，保持剧本里出现的顺序；没有场次名的归到「未分场」
    const groups = [], gmap = new Map();
    shots.forEach(s => {
      const key = (s.scene || '').trim() || '未分场';
      if (!gmap.has(key)) { const g = { scene: key, shots: [] }; gmap.set(key, g); groups.push(g); }
      gmap.get(key).shots.push(s);
    });

    const made = [];
    groups.forEach(g => {
      const gx = x0, gy = y;
      // 不生成任何场次标题条/组带：场次只体现在节点尾部留白和镜头的 scene 字段里
      g.shots.forEach((s, i) => {
        const col = i % COLS, row = (i / COLS) | 0;
        const n = addNode({
          type: 'gen',
          x: gx + col * (CW + GX),
          y: y + row * (CH + GY),
          w: CW, h: CH,
          name: shotTitle(s, i),
          prompt: s.prompt || s.desc || '',
          duration: clamp(s.dur || 6, 4, Number(s.dur_cap || 15)),
          prio: PRIOS.indexOf(String(s.prio || 'P1').toUpperCase()) >= 0
            ? String(s.prio).toUpperCase() : 'P1',
          core: s.core || '',
          style: s.style || '',
          scene_time: s.scene_time || '',
          dialogue_type: s.dialogue_type || '',
          beat: s.beat || '', axis: s.axis || '',
          screen_direction: s.screen_direction || '',
          transition: s.transition || '',
          ratio: s.ratio || '',
          lint: s.lint || [], needs_review: !!s.needs_review,
          shot: s
        }, { silent: true, noSelect: true });
        made.push(n);
        n.el.classList.add('shot');
        n.el.dataset.shot = String(s.no || i + 1);
        if (s.dialogue) n.el.dataset.dlg = s.dialogue;
        syncPrioUI(n);
      });

      const rowsOfGroup = Math.ceil(g.shots.length / COLS);
      y += rowsOfGroup * (CH + GY) - GY + GROUP_GAP;
    });

    // src → #1 → #2 → …：顺序一眼能看出来（场次不生成任何横条，只体现为节点尾部留白）
    let prev = src;
    made.forEach(n => { addEdge(prev.id, n.id, 'link', true); prev = n; });
    // 镜头都记进 splitIds：ser() 已支持，重复拆时会一起清掉
    src.splitIds = made.map(n => n.id);
    syncAll();
    commit();
    scheduleSave();
    return made;
  }

  function openNodeMenu(x, y, n) {
    const isMedia = ['image', 'video', 'audio'].includes(n.type);
    ctxOpen(x, y, {
      title: '节点',
      items: [
        { icon: 'edit', label: '重命名', sub: n.type === 'note' ? '改便签文字' : '改节点题名',
          act: () => renameNode(n) },
        n.type === 'note' ? {
          icon: 'spark', label: '拆成镜头表', sub: '按剧本自动分镜',
          kw: 'split 拆分 分镜 镜头 剧本 script',
          act: () => doSplit(n)
        } : null,
        { icon: 'copy', label: '复制节点', sub: 'Ctrl+D', kw: 'copy', act: () => duplicate([n.id]) },
        isMedia ? { icon: 'open', label: '打开原文件', kw: 'open', act: () => openOriginal(n) } : null,
        n.src ? { icon: 'save', label: '下载到本地', kw: 'save download 下载 另存', act: () => saveMedia(n) } : null,
        n.src ? { icon: 'folder', label: '在文件夹中显示', kw: 'folder 文件夹 目录 位置', act: () => revealMedia(n) } : null,
        {
          icon: 'frame', label: '质检这一镜',
          kw: 'qa 质检 检查 打分',
          sub: n.type === 'genimg' ? '只对视频有效'
            : (!n.src ? '还没有视频' : (n.qa ? ('上次：' + qaCn(n.qa.verdict)) : '抽三帧看画面')),
          disabled: n.type === 'genimg' || !n.src,
          act: () => qaNode(n)
        },
        { icon: 'trash', label: '删除节点', sub: 'Delete', kw: 'delete 删除', act: () => removeNodes([n.id]) }
      ].filter(Boolean)
    });
  }

  function addByKind(kind) {
    const p = addPoint;
    if (kind === 'note' || kind === 'script') {
      const script = kind === 'script';
      const n = addNode({
        type: 'note',
        x: Math.round(p.x - (script ? 170 : 140)),
        y: Math.round(p.y - (script ? 90 : 70)),
        w: script ? 340 : 280,
        h: script ? 220 : 150,
        ph: script ? '场景 / 时间 / 镜头 / 台词…' : '写点什么…'
      });
      const ta = $('textarea', n.el);
      if (ta) setTimeout(() => ta.focus(), 30);
    } else if (kind === 'gen' || kind === 'genimg') {
      addNode({ type: kind, x: Math.round(p.x - 280), y: Math.round(p.y - 215), w: 560, h: 430 });
    } else if (kind === 'frame') {
      const n = addNode({ type: 'frame', x: Math.round(p.x - 40), y: Math.round(p.y - 30), w: 460, h: 320, text: '分组' });
      if (n.tag) setTimeout(() => renameFrame(n, n.tag), 40);
    } else if (kind === 'upload') {
      pickerCtx = { at: { x: Math.round(p.x - 40), y: Math.round(p.y - 40) }, refFor: null };
      picker.accept = 'image/*,video/*,audio/*';
      picker.click();
    } else if (['image', 'video', 'audio'].includes(kind)) {
      pickerCtx = { at: { x: Math.round(p.x - 40), y: Math.round(p.y - 40) }, refFor: null };
      picker.accept = kind + '/*';
      picker.click();
    }
  }

  /* ============================================================ 主题 */
  const THEME_KEY = 'canvas.theme';
  function setTheme(t, persist = true) {
    const dark = t === 'dark';
    document.documentElement.dataset.theme = dark ? 'dark' : 'light';
    if (persist) { try { localStorage.setItem(THEME_KEY, dark ? 'dark' : 'light'); } catch (_) {} }
    const b = $('#btnTheme');
    if (b) {
      b.innerHTML = (dark ? ICO.sun : ICO.moon) + '<span class="rlab">主题</span>';
      b.dataset.tip = dark ? '浅色界面' : '深色界面';
      b.dataset.desc = dark ? '现在是深色，点一下切回浅色' : '现在是浅色，点一下切成深色';
    }
  }
  setTheme(document.documentElement.dataset.theme === 'light' ? 'light' : 'dark', false);
  $('#btnTheme').onclick = () =>
    setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');

  /* ============================================================ 顶栏 */
  $('#btnNote').onclick = () => {
    const p = centerWorld();
    addNode({ type: 'note', x: p.x, y: p.y, w: 280, h: 150 });
  };
  /* 顶栏不再放「分组」，改由框选后的工具条里「打组」创建 */
  const btnFrameEl = $('#btnFrame');
  if (btnFrameEl) btnFrameEl.onclick = () => {
    const p = centerWorld();
    const n = addNode({ type: 'frame', x: Math.round(p.x - 60), y: Math.round(p.y - 50), w: 460, h: 320, text: '分组' });
    if (n.tag) setTimeout(() => renameFrame(n, n.tag), 40);
  };
  $('#btnGen').onclick = () => {
    const p = centerWorld();
    addNode({ type: 'gen', x: p.x, y: p.y, w: 560, h: 430 });
  };
  $('#btnImg').onclick = () => {
    const p = centerWorld();
    addNode({ type: 'genimg', x: p.x, y: p.y, w: 560, h: 400 });
  };
  $('#btnUndo').onclick = undo;
  $('#btnRedo').onclick = redo;
  $('#btnFit').onclick = () => {
    if (!state.nodes.length) { view.x = 80; view.y = 90; view.k = 1; applyView(); return; }
    const pad = 90;
    let x1 = 1e9, y1 = 1e9, x2 = -1e9, y2 = -1e9;
    state.nodes.forEach(n => {
      x1 = Math.min(x1, n.x); y1 = Math.min(y1, n.y);
      x2 = Math.max(x2, n.x + n.w); y2 = Math.max(y2, n.y + n.h);
    });
    const k = clamp(Math.min((innerWidth - pad * 2) / (x2 - x1 || 1), (innerHeight - pad * 2 - 60) / (y2 - y1 || 1)), 0.08, 1.6);
    view.k = k;
    view.x = (innerWidth - (x2 - x1) * k) / 2 - x1 * k;
    view.y = (innerHeight - (y2 - y1) * k) / 2 - y1 * k + 20;
    applyView(); scheduleSave();
  };
  $('#btnReset').onclick = () => { const c = toWorld(innerWidth / 2, innerHeight / 2); view.k = 1; view.x = innerWidth / 2 - c.x; view.y = innerHeight / 2 - c.y; applyView(); scheduleSave(); };
  $('#zIn').onclick = () => zoomAt(innerWidth / 2, innerHeight / 2, 1.25);
  $('#zOut').onclick = () => zoomAt(innerWidth / 2, innerHeight / 2, 0.8);

  /* ---- 大视图 / 大编辑 / 自动成片：开关与快捷键 ---- */
  $('#bigvClose').onclick = () => closeBig();
  $('#bigView').querySelector('[data-bv="close"]').onclick = () => closeBig();
  $('#bigvDl').onclick = () => {
    const n = BIG.n; if (!n) return;
    const keep = n.src;
    if (BIG.src && BIG.src !== n.src) {
      /* 下载的是屏幕上这一版，不是节点当前那一版 —— 临时换过去再换回来 */
      n.src = BIG.src;
      saveMedia(n).finally(() => { n.src = keep; });
    } else saveMedia(n);
  };
  $('#bigvHist').onclick = () => {
    if (!BIG.n) return;
    BIG.hist = !BIG.hist;
    $('#bigvHist').classList.toggle('on', BIG.hist);
    bigHistDrawer(BIG.hist);
    renderBigHist(BIG.n, BIG.src);
  };

  $('#beClose').onclick = () => closeBigEdit(true);
  $('#beCancel').onclick = () => closeBigEdit(false);
  $('#beOk').onclick = () => closeBigEdit(true);
  $('#bigEdit').querySelector('[data-be="close"]').onclick = () => closeBigEdit(true);
  $('#beEd').addEventListener('wheel', e => e.stopPropagation(), { passive: true });
  $('#beEd').addEventListener('keydown', e => {
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); closeBigEdit(true); }
  });

  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    if ($('#bigEdit').classList.contains('on')) { closeBigEdit(true); return; }
    if ($('#bigView').classList.contains('on')) { closeBig(); return; }
    if ($('#autoWiz').classList.contains('on')) { awClose(); return; }
    if (homeOn) { e.stopPropagation(); setHome(false); return; }
  }, true);

  /* 选择 / 抓手 已从竖条撤掉：默认就是选择态，按住空格临时抓手。
     按钮节点可能不存在，所以两处都要判空 —— 直接 querySelector(...).onclick 会在初始化时就抛。 */
  const toolSelBtn = $('#toolSelect'), toolHandBtn = $('#toolHand');
  if (toolSelBtn) toolSelBtn.onclick = () => setTool('select');
  if (toolHandBtn) toolHandBtn.onclick = () => setTool('hand');
  function setTool(t) {
    state.tool = t;
    applyHandCursor();
    if (toolSelBtn) toolSelBtn.classList.toggle('on', t === 'select');
    if (toolHandBtn) toolHandBtn.classList.toggle('on', t === 'hand');
  }
  /* 按住空格＝临时抓手，松开＝回到选择（切抓手只在按住期间生效） */
  function setSpace(on) {
    if (state.space === on) return;
    state.space = on;
    applyHandCursor();
    if (toolHandBtn) toolHandBtn.classList.toggle('tmp', on && state.tool !== 'hand');
    if (on) closeMention();
  }
  function applyHandCursor() {
    canvas.classList.toggle('hand', state.space || state.tool === 'hand');
  }
  applyView();

  /* ============================================================ 键盘 */
  window.addEventListener('keydown', e => {
    const ae = document.activeElement;
    const tag = (ae || {}).tagName;
    /* 主页不是画布：空格、删除、撤销这些一概不接（Esc 退出走上面的捕获层） */
    if (homeOn) return;
    /* 生成节点里的描述框是 contentEditable 的 DIV：tagName 不是 INPUT，
       所以必须单独判断 isContentEditable，否则退格会被当成「删除节点」 */
    const editing = !!(ae && (ae.isContentEditable ||
      (ae.closest && ae.closest('[contenteditable="true"]'))));
    const typing = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || editing;
    const meta = e.metaKey || e.ctrlKey;

    /* Ctrl+K 放在 meta 声明之后：早于它访问会触发暂时性死区 */
    if (meta && e.key.toLowerCase() === 'k') { e.preventDefault(); openFind(); return; }

    if (e.code === 'Space' && !typing) {
      e.preventDefault();
      if (!e.repeat) setSpace(true);
    }
    /* 文字编辑状态下的退格/撤销交给浏览器自己处理，这是原生行为 */
    if (editing && (e.key === 'Backspace' || e.key === 'Delete')) return;
    if (editing && meta && e.key.toLowerCase() === 'z') return;

    if (meta && e.key.toLowerCase() === 'z') {
      e.preventDefault();
      e.shiftKey ? redo() : undo();
      return;
    }
    if (meta && e.key.toLowerCase() === 'y') { e.preventDefault(); redo(); return; }
    if (meta && e.key.toLowerCase() === 'a' && !typing) {
      e.preventDefault(); selectMany(state.nodes.map(n => n.id)); return;
    }
    if (meta && e.key.toLowerCase() === 'd' && state.sel.size) {
      e.preventDefault(); duplicate([...state.sel]); return;
    }
    if (meta && e.key.toLowerCase() === 'c' && state.sel.size && !typing) {
      e.preventDefault(); copySel(); return;
    }
    if (meta && e.key.toLowerCase() === 'v' && clipboard && !typing) {
      e.preventDefault(); pasteClip(); return;
    }
    if (meta && e.key.toLowerCase() === 's') { e.preventDefault(); saveNow(); return; }

    if ((e.key === 'Delete' || e.key === 'Backspace') && (state.sel.size || state.selEdge) && !typing) {
      e.preventDefault();
      if (state.selEdge) removeEdge(state.selEdge);
      else removeNodes([...state.sel]);
      return;
    }
    if (e.key === 'Escape') {
      if (findMask.classList.contains('on')) { closeFind(); return; }
      if (libEl.classList.contains('on')) { closeLib(); return; }
      if (relink) { cancelRelink(); return; }
      closeMention(); selectOnly(null); state.selEdge = null; state.edges.forEach(updateEdge); setTool('select'); return;
    }
    if (typing) return;
    if (e.key.toLowerCase() === 'v') setTool('select');
    if (e.key.toLowerCase() === 'h') setTool('hand');
    if (e.key.toLowerCase() === 'n') $('#btnNote').click();
    if (e.key.toLowerCase() === 'g') { const bf = $('#btnFrame'); if (bf) bf.click(); }
    if (e.key.toLowerCase() === 'f') $('#btnFit').click();
    if (e.key === '0') $('#btnReset').click();
  });
  window.addEventListener('keyup', e => {
    if (e.code === 'Space') setSpace(false);
  });
  /* 切窗口/失焦时松开空格，避免一直卡在抓手状态 */
  window.addEventListener('blur', () => setSpace(false));

  /* 生成中的计时：每秒走一格 */
  setInterval(() => {
    state.nodes.forEach(n => { if (isGen(n.type) && n.status === 'run') paintTimer(n); });
  }, 1000);

  /* ============================================================ 画板切换 */
  const boardPick = $('#boardPick');
  const boardMenu = $('#boardMenu');
  const boardListEl = $('#boardList');
  const boardNameEl = $('#boardName');
  const zipPicker = $('#zipPicker');
  const pad2 = v => String(v).padStart(2, '0');

  function fmtDate(t) {
    if (!t) return '';
    const d = new Date(t * 1000), now = new Date();
    const hm = pad2(d.getHours()) + ':' + pad2(d.getMinutes());
    if (d.toDateString() === now.toDateString()) return '今天 ' + hm;
    if (d.toDateString() === new Date(now.getTime() - 86400000).toDateString()) return '昨天 ' + hm;
    return (d.getMonth() + 1) + '月' + d.getDate() + '日 ' + hm;
  }

  const closeBoardMenu = () => boardMenu.classList.remove('on');

  async function loadBoards() {
    let r;
    try { r = await fetch('/api/boards').then(x => x.json()); } catch (_) { return; }
    const cur = boardId || r.active || '';
    if (!boardId && r.active) setBoardId(r.active);
    const mine = (r.boards || []).find(b => b.id === cur);
    boardNameEl.textContent = (mine && mine.name) || '我的画板';
    boardNameEl.title = boardNameEl.textContent;
    boardListEl.innerHTML = '';
    (r.boards || []).forEach(b => {
      const it = document.createElement('div');
      it.className = 'bitem' + (b.id === cur ? ' cur' : '');
      it.dataset.id = b.id;
      it.innerHTML = `
        <div class="bmain">
          <div class="bn">${esc(b.name)}</div>
          <div class="bm">${b.count} 个节点 · ${fmtDate(b.updated)}</div>
        </div>
        <div class="bact">
          <button class="rn" title="重命名">改名</button>
          <button class="del" title="删除这块画板（不删素材文件）">删除</button>
        </div>`;
      boardListEl.appendChild(it);
    });
  }

  async function boardApi(payload) {
    return fetch('/api/boards', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    }).then(r => r.json());
  }

  /* ============================================================ 画板历史版本
     服务端每次覆盖前都会留一份旧内容（board_hist，最近 16 份），
     以前只有接口没有入口。这里把列表和恢复接到画板菜单上。 */
  const histMask = $('#histMask'), histListEl = $('#histList');
  let histBusy = false;
  let histRestoring = false;   // saveNow() 在恢复中途直接跳过
  /* 回滚期间暂时压住「服务端比本地多就补齐」的轮询：
     那步如果读到回滚前的旧节点，会把刚恢复的画板重新填满。 */
  let histGuardUntil = 0;

  const histClose = () => histMask.classList.remove('on');
  function histStamp(name) {
    const m = /-(\d{10})-[0-9a-f]+/.exec(name || '');
    return m ? Number(m[1]) : 0;
  }
  function histTag(name) {
    const m = /-(\d{10})-[0-9a-f]+(?:-(.+))?\.json$/.exec(name || '');
    return (m && m[2]) || '';
  }
  function histSize(n) {
    return n < 1024 ? n + ' B' : n < 1048576 ? (n / 1024).toFixed(1) + ' KB'
      : (n / 1048576).toFixed(1) + ' MB';
  }
  function histTime(t) {
    const base = fmtDate(t);
    const sec = String(new Date(t * 1000).getSeconds()).padStart(2, '0');
    return base.replace(/(\d\d:\d\d)$/, '$1:' + sec);
  }

  async function openHist() {
    closeBoardMenu();
    histMask.classList.add('on');
    histListEl.innerHTML = '<div class="hist-empty">读取中…</div>';
    $('#histCount').textContent = '';
    try {
      const j = await fetch('/api/board/hist' + boardQuery()).then(r => r.json());
      const rows = (j.versions || []).slice().sort((a, b) => histStamp(b.name) - histStamp(a.name));
      const cur = '<div class="histrow cur">'
        + '<span class="hl-i">现在</span>'
        + '<div class="hl-main"><div class="hl-t">当前画板</div>'
        + '<div class="hl-m">' + state.nodes.length + ' 个节点 · ' + state.edges.length + ' 条连线</div></div>'
        + '<span class="hl-now">正在使用</span></div>';
      if (!rows.length) {
        histListEl.innerHTML = cur + '<div class="hist-empty">还没有历史版本<br>改动画板后会自动留档</div>';
        $('#histCount').textContent = '共 1 项';
        return;
      }
      histListEl.innerHTML = cur + rows.map((v, i) => {
        const t = histStamp(v.name) || v.ts || 0;
        const tag = histTag(v.name) === 'before-restore'
          ? '<span class="hl-tag">回滚前留档</span>' : '';
        return '<div class="histrow">'
          + '<span class="hl-i">' + (i + 1) + '</span>'
          + '<div class="hl-main"><div class="hl-t">' + esc(histTime(t)) + tag + '</div>'
          + '<div class="hl-m">' + (v.nodes || 0) + ' 个节点 · ' + (v.edges || 0) + ' 条连线 · '
          + histSize(v.size || 0) + '</div></div>'
          + '<button class="hl-go" data-restore="' + esc(v.name) + '">恢复</button></div>';
      }).join('');
      $('#histCount').textContent = '共 ' + (rows.length + 1) + ' 项';
    } catch (e) {
      histListEl.innerHTML = '<div class="hist-empty">读取失败：' + esc(e.message || e) + '</div>';
    }
  }

  async function histRestore(name) {
    if (histBusy) return;
    histBusy = true;
    histGuardUntil = Date.now() + 6000;
    try {
      /* 先把当前内容存住：服务端会为它留一份历史，同时撤掉 700ms 的延迟存盘，
         不然那个定时器会在回滚后把旧内容盖回去。 */
      clearTimeout(saveTimer);
      await saveNow();
      histRestoring = true;          // 从这里起，任何存盘都不能再写旧内容
      const r = await fetch('/api/board/hist' + boardQuery(), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ b: boardId, name })
      }).then(x => x.json()).catch(() => ({}));
      if (!r.ok) { toast('恢复失败：' + (r.error || '服务没响应')); return; }
      const b = await fetch('/api/board' + boardQuery()).then(x => x.json()).catch(() => null);
      if (!b || !Array.isArray(b.nodes)) { toast('恢复成功，请刷新页面查看'); histClose(); return; }
      applySnapshot(JSON.stringify({ nodes: b.nodes || [], edges: b.edges || [] }));
      if (b.view) { Object.assign(view, b.view); applyView(); }
      clearTimeout(saveTimer);
      setSave('saved');
      loadBoards();
      histClose();
      toast('已恢复到该版本，可再用「历史」找回现在的内容');
    } finally {
      histRestoring = false;
      histBusy = false;
    }
  }

  $('#btnBoardHist').onclick = e => { e.stopPropagation(); openHist(); };
  $('#histClose').onclick = histClose;
  $('#histCancel').onclick = histClose;
  histMask.addEventListener('click', e => { if (e.target === histMask) histClose(); });
  histListEl.addEventListener('click', e => {
    const btn = e.target.closest('[data-restore]');
    if (!btn || histBusy) return;
    if (!confirm('恢复到这个版本？\n\n当前画板会先自动存成一份新历史，再被这个版本替换。\n恢复后仍可从「历史」找回现在的内容。')) return;
    btn.disabled = true;
    histRestore(btn.dataset.restore).then(() => { btn.disabled = false; });
  });

  /* ============================================================ Ctrl+K 节点搜索
     镜号 / 台词 / 模型 / 节点名都能搜；回车定位并选中，不离开画布。 */
  const findMask = $('#findMask'), findInput = $('#findInput'), findListEl = $('#findList');
  let findRows = [], findSel = 0;
  const NODE_CN = { gen: '视频', genimg: '图片', image: '图片', video: '视频',
    audio: '音频', note: '文本', frame: '分组框' };

  function findText(n) {
    const a = [];
    const no = n.shot && n.shot.no;
    if (no != null && no !== '') a.push('镜' + no, String(no));
    if (n.shot && n.shot.dialogue) a.push(n.shot.dialogue);
    if (n.name) a.push(n.name);
    if (n.text) a.push(n.text);
    if (n.prompt) a.push(n.prompt);
    [n.model, n.imgModel, n.prov].forEach(v => { if (v) a.push(String(v)); });
    a.push(NODE_CN[n.type] || n.type || '');
    return a.join(' ').toLowerCase();
  }
  function findTitle(n) {
    const d = (n.shot && n.shot.dialogue) || n.name || n.text || n.prompt;
    return String(d || NODE_CN[n.type] || n.type || '未命名节点').replace(/\s+/g, ' ').slice(0, 70);
  }
  function renderFind(q) {
    const kw = String(q || '').trim().toLowerCase();
    findRows = state.nodes.filter(n => !kw || findText(n).includes(kw)).slice(0, 60);
    if (findSel >= findRows.length) findSel = 0;
    $('#findCount').textContent = findRows.length + ' 个结果';
    if (!findRows.length) {
      findListEl.innerHTML = '<div class="fempty">' + (kw
        ? '没找到匹配的节点<br>换个镜号、台词片段或模型名试试' : '这块画板还没有节点') + '</div>';
      return;
    }
    findListEl.innerHTML = findRows.map((n, i) => {
      const no = n.shot && n.shot.no;
      const meta = [NODE_CN[n.type] || n.type, n.model || n.imgModel].filter(Boolean).join(' · ');
      return '<div class="frow' + (i === findSel ? ' on' : '') + '" data-i="' + i + '">'
        + '<span class="fno">' + esc(no != null && no !== '' ? '镜' + no : (NODE_CN[n.type] || '节点')) + '</span>'
        + '<div class="fmain"><div class="ft">' + esc(findTitle(n)) + '</div>'
        + '<div class="fm">' + esc(meta) + '</div></div>'
        + '<span class="fpos">' + Math.round(n.x) + ',' + Math.round(n.y) + '</span></div>';
    }).join('');
  }
  function closeFind() { findMask.classList.remove('on'); }
  function openFind() {
    findMask.classList.add('on');
    findInput.value = '';
    findSel = 0;
    renderFind('');
    setTimeout(() => { findInput.focus(); findInput.select(); }, 20);
  }
  function findPick(i) {
    const n = findRows[i];
    if (!n) return;
    closeFind();
    if (homeOn) setHome(false);
    focusNode(n.id);
  }
  if (findInput) {
    findInput.addEventListener('input', () => { findSel = 0; renderFind(findInput.value); });
    findInput.addEventListener('keydown', e => {
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        if (findRows.length) { findSel = (findSel + 1) % findRows.length; renderFind(findInput.value); }
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        if (findRows.length) { findSel = (findSel - 1 + findRows.length) % findRows.length; renderFind(findInput.value); }
      } else if (e.key === 'Enter') {
        e.preventDefault(); findPick(findSel);
      } else if (e.key === 'Escape') {
        e.preventDefault(); closeFind();
      }
    });
  }
  if (findListEl) findListEl.addEventListener('click', e => {
    const row = e.target.closest('[data-i]');
    if (row) findPick(Number(row.dataset.i));
  });
  if (findMask) findMask.addEventListener('click', e => { if (e.target === findMask) closeFind(); });

  $('#btnBoard').onclick = e => {
    e.stopPropagation();
    const on = boardMenu.classList.toggle('on');
    if (on) loadBoards();
  };
  document.addEventListener('click', e => {
    if (!boardPick.contains(e.target)) closeBoardMenu();
  });
  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    closeBoardMenu();
    histClose();
  });

  boardListEl.addEventListener('click', async e => {
    const item = e.target.closest('.bitem');
    if (!item) return;
    const id = item.dataset.id;
    const name = $('.bn', item).textContent;

    if (e.target.closest('.rn')) {
      e.stopPropagation();
      const nv = prompt('画板名称', name);
      if (!nv || !nv.trim()) return;
      const r = await boardApi({ action: 'rename', id, name: nv.trim() });
      if (r.error) { alert(r.error); return; }
      await loadBoards();
      return;
    }
    if (e.target.closest('.del')) {
      e.stopPropagation();
      if (!confirm('删除画板「' + name + '」？\n\n这块画板上的节点和连线会一起删掉，素材文件（media/）不会被删。')) return;
      const r = await boardApi({ action: 'delete', id });
      if (r.error) { alert(r.error); return; }
      if (id === boardId) { location.href = '?b=' + encodeURIComponent(r.active); }
      else await loadBoards();
      return;
    }
    if (id === boardId) { closeBoardMenu(); return; }
    closeBoardMenu();
    await saveNow();                       // 先把当前这块存住再跳
    location.href = '?b=' + encodeURIComponent(id);
  });

  $('#btnNewBoard').onclick = async e => {
    e.stopPropagation();
    const r = await boardApi({ action: 'new' });
    if (!r.id) { alert(r.error || '新建失败'); return; }
    await saveNow();
    location.href = '?b=' + encodeURIComponent(r.id);
  };

  $('#btnExport').onclick = e => {
    e.stopPropagation();
    closeBoardMenu();
    const a = document.createElement('a');
    a.href = '/api/export' + boardQuery();
    a.download = '';
    document.body.appendChild(a);
    a.click();
    a.remove();
  };

  $('#btnImport').onclick = e => {
    e.stopPropagation();
    closeBoardMenu();
    zipPicker.click();
  };

  zipPicker.onchange = async () => {
    const f = zipPicker.files[0];
    zipPicker.value = '';
    if (!f) return;
    setSave('saving');
    try {
      const r = await fetch('/api/import', {
        method: 'POST', headers: { 'Content-Type': 'application/zip' }, body: f
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
      await saveNow();
      location.href = '?b=' + encodeURIComponent(j.id);
    } catch (err) {
      setSave('saved');
      alert('导入失败：' + (err.message || err));
    }
  };

  /* ============================================================ 跑片队列
     真正干活的是服务端线程（jobs.py）：浏览器只负责「排进去」和「看进度」。
     页面关掉任务照样跑，重新打开时结果已经合到节点上了（读画板时服务端合过）。 */
  const RUN = { timer: 0, data: null, jobs: [], tab: 'jobs', qa: null };
  const JOB_CN = { PENDING: '排队中', RUN: '生成中', OK: '完成', FAIL: '失败', CANCEL: '已取消' };

  const jobTitle = j => j.title || j.name || ('镜头 ' + (j.node || ''));
  const jobPct = j => {
    const p = parseInt(String(j.progress || '').replace('%', ''), 10);
    if (j.status === 'PENDING') return 3;
    if (j.status === 'OK') return 100;
    return isNaN(p) ? 12 : Math.max(6, Math.min(96, p));
  };

  function fmtEst(sec) {
    const s = Math.max(0, Math.round(sec || 0));
    if (s < 90) return s + ' 秒';
    return Math.round(s / 60) + ' 分钟';
  }

  async function loadJobs() {
    try {
      const r = await fetch('/api/jobs' + boardQuery());
      const d = await r.json();
      RUN.data = d;
      applyJobs(d.jobs || []);
      renderJobs(d);
      return d;
    } catch (e) {
      return { jobs: [], stats: {} };
    }
  }

  /* 队列有结果就回填节点；已经在本地成片的节点不覆盖，免得把用户手动换过的画面冲掉 */
  function applyJobs(jobs) {
    let dirty = false;
    (jobs || []).forEach(j => {
      const n = nodeById(j.node);
      if (!n || !isGen(n.type)) return;
      if (j.status === 'OK' && j.local) {
        const url = '/media/' + encodeURIComponent(j.local);
        /* 关键镜有多版候选：src 归用户挑的那一版管，
           这里只补候选清单，别每次轮询都把用户选的那版换掉。 */
        if (n.cands && n.cands.length) {
          if (!n.cands.some(c => c.src === url)) {
            n.cands.push({ src: url, cand: j.cand || 0, job: j.id,
                           prio: j.prio || 1, at: j.ended || j.at || 0 });
            n.cands.sort((a, b) => (a.cand || 0) - (b.cand || 0));
            n.candCount = n.cands.length;
            syncCands(n);
            dirty = true;
          }
          return;
        }
        if (n.src !== url) {
          n.src = url; n.status = 'ok'; n.progress = ''; n.error = '';
          n.name = n.name || j.local;
          n.taskId = j.task_id || n.taskId;
          if (!n.elapsed && j.started && j.ended) n.elapsed = Math.max(1, j.ended - j.started);
          pushHistory(n);
          fillContent(n, $('.box', n.el));
          dirty = true;
        }
      } else if (j.status === 'RUN' || j.status === 'PENDING') {
        if (n.status !== 'ok') {
          n.status = 'run'; n.progress = j.progress || '';
          n.warn = j.status === 'PENDING' ? '在队列里等着' : '';
          refreshGen(n);
        }
      } else if (j.status === 'FAIL') {
        if (n.status !== 'ok') {
          n.status = 'err'; n.error = j.err || '生成失败';
          refreshGen(n);
        }
      }
    });
    if (dirty) { commit(); scheduleSave(); }
  }

  let jobFilter = 'all';          /* 队列面板的分类筛选：all/image/video/fail/... */

  /* 素材库开着的时候，队列里一出片就自动把新文件接进来，
     不用用户关掉再打开（多选状态保留，勾选不丢） */
  let libOkSeen = -1;
  function libAutoRefresh(ok) {
    if (typeof ok !== 'number') return;
    if (libOkSeen < 0) { libOkSeen = ok; return; }
    if (ok < libOkSeen) { libOkSeen = ok; return; }   /* 换板 / 清过队列 */
    if (ok === libOkSeen) return;
    libOkSeen = ok;
    if (libEl.classList.contains('on')) loadLib();
  }

  /* ---------------- 跑片队列三分栏：任务 / 生成报告 / 补拍不合格 ---------------- */
  const QA_TAG = { unchecked: '未自检', reject: '需重拍', retry: '需返工', unknown: '待确认', pass: '合格' };
  let qaBusy = false;

  function runTabSet(name) {
    RUN.tab = (name === 'report' || name === 'retake') ? name : 'jobs';
    document.querySelectorAll('#runTabs .rtab').forEach(b => {
      b.classList.toggle('on', b.dataset.rt === RUN.tab);
    });
    const panes = { jobs: '#runPaneJobs', report: '#runPaneReport', retake: '#runPaneRetake' };
    Object.keys(panes).forEach(k => {
      const el = $(panes[k]);
      if (el) el.hidden = (k !== RUN.tab);
    });
    if (RUN.tab !== 'jobs') loadQaPanes();
  }

  async function loadQaPanes() {
    if (qaBusy) return;
    qaBusy = true;
    try {
      const d = await fetch('/api/qa/report' + boardQuery()).then(r => r.json());
      RUN.qa = d;
      paintQaPanes();
    } catch (e) {
      const msg = '<div class="qempty">报告拉不下来：' + esc(String((e && e.message) || e)) + '</div>';
      const a = $('#qaList'); if (a) a.innerHTML = msg;
      const b = $('#qaRetakeList'); if (b) b.innerHTML = msg;
    } finally { qaBusy = false; }
  }

  function qaRowHtml(x, withRetake) {
    const tag = QA_TAG[x.verdict] || '待确认';
    const hasFrames = ((x.frames || []).length > 0);
    return '<div class="qarow" data-qid="' + esc(String(x.id || '')) + '">'
      + '<div class="qah"><b>镜 ' + esc(String(x.no || '?')) + '</b>'
      + '<span class="qatag ' + esc(String(x.verdict || '')) + '">' + tag + '</span>'
      + (x.avg ? '<span class="qaavg">均分 ' + esc(String(x.avg)) + '</span>' : '')
      + '<span class="qatitle">' + esc(String(x.title || '')) + '</span></div>'
      + '<div class="qawhy">' + esc(String(x.why || '——')) + '</div>'
      + '<div class="qabtns">'
      + (hasFrames ? '<button type="button" data-qframes="1">看三帧</button>' : '')
      + (withRetake ? '<button type="button" class="prim" data-qretake="1">补拍这一条</button>' : '')
      + '</div></div>';
  }

  function paintQaPanes() {
    const d = RUN.qa || {};
    const bad = d.bad || [];
    const c = d.counts || {};
    const sum = '合格 ' + (c.pass || 0) + ' / 共 ' + (c.total || 0) + ' 镜'
      + ' · 返工 ' + (c.retry || 0) + ' · 重拍 ' + (c.reject || 0) + ' · 未检 ' + (c.unchecked || 0);
    const s1 = $('#qaSum'); if (s1) s1.textContent = sum;
    const s2 = $('#qaRetakeSum');
    if (s2) s2.textContent = bad.length ? ('待补 ' + bad.length + ' 镜 · ' + sum) : ('没有要补的镜头 · ' + sum);
    const l1 = $('#qaList');
    if (l1) l1.innerHTML = bad.length
      ? bad.map(x => qaRowHtml(x, false)).join('')
      : '<div class="qempty">全部合格，没有要返工的镜头。合格镜头不会被重排。</div>';
    const l2 = $('#qaRetakeList');
    if (l2) l2.innerHTML = bad.length
      ? bad.map(x => qaRowHtml(x, true)).join('')
      : '<div class="qempty">没有不合格镜头，不需要补拍。</div>';
    const badge = $('#rtBadge');
    if (badge) badge.textContent = bad.length ? String(bad.length) : '';
  }

  function qaItemOf(id) {
    return (((RUN.qa || {}).bad) || []).find(x => String(x.id) === String(id)) || null;
  }

  function renderJobs(d) {
    const list = $('#jobList');
    libAutoRefresh(((d && d.stats) || {}).ok || 0);
    RUN.jobs = (d && d.jobs) || [];
    if (!list) return;
    const st = d.stats || {};
    const bk = st.byKind || {};
    const bs = st.byStatus || {};
    const stat = $('#runStat');
    if (stat) {
      if (d.queue === false) {
        stat.textContent = '队列没启动：服务是用 --no-queue 起的';
      } else {
        const chips = [
          ['all', '全部', (st.total || 0)],
          ['image', '图片', (bk.image || 0)],
          ['video', '视频', (bk.video || 0)],
          ['PENDING', '排队', (bs.PENDING || 0)],
          ['RUN', '生成中', (bs.RUN || 0)],
          ['OK', '完成', (bs.OK || 0)],
          ['FAIL', '失败', (bs.FAIL || 0)]
        ];
        stat.innerHTML = chips.map(([k, t, n]) =>
          '<button type="button" class="jchip' + (jobFilter === k ? ' on' : '') +
          '" data-jfilter="' + k + '">' + t + ' <i>' + n + '</i></button>').join('')
          + '<span class="jconc">并发 ' + (st.concurrency || 2) + '</span>';
      }
    }
    const badge = $('#runBadge');
    if (badge) {
      const n = (st.pending || 0) + (st.running || 0);
      badge.textContent = n ? String(n) : '';
      badge.classList.toggle('on', !!n);
    }
    let jobs = (d.jobs || []).slice().reverse();
    if (jobFilter !== 'all') {
      const wantKind = jobFilter === 'image' || jobFilter === 'video';
      jobs = jobs.filter(j => wantKind ? (j.kind || 'video') === jobFilter
        : j.status === jobFilter);
    }
    if (!jobs.length) {
      list.innerHTML = '<div class="jempty">还没有任务。点上面的「跑全片」，' +
        '会按连线顺序把这一板的镜头排进队列，关掉页面也照跑。</div>';
      return;
    }
    list.innerHTML = jobs.map(j => {
      const on = j.status === 'RUN';
      const bad = j.status === 'FAIL';
      const note = bad ? (j.err || '') : (j.progress || '');
      const act = (j.status === 'FAIL' || j.status === 'CANCEL')
        ? '<button class="jbtn" data-jretry="' + j.id + '">重试</button>'
        : ((on || j.status === 'PENDING')
          ? '<button class="jbtn" data-jcancel="' + j.id + '">取消</button>' : '');
      const kindTag = (j.kind === 'image') ? '图' : '视频';
      const kindCls = (j.kind === 'image') ? ' kimg' : ' kvid';
      const retakeBtn = (j.kind !== 'image' && (bad || j.status === 'OK'))
        ? '<button class="jbtn" data-jretake="' + j.id + '" title="只补拍这一镜（合格的不重排）">补拍</button>'
        : '';
      return '<div class="jobrow' + (on ? ' run' : '') + (bad ? ' bad' : '') +
        (j.status === 'OK' ? ' done' : '') + '">' +
        '<span class="jdot"></span>' +
        '<div class="jmain"><b><em class="jk' + kindCls + '">' + kindTag + '</em>'
        + esc(jobTitle(j)) + '</b>' +
        '<span class="jmeta">' + (JOB_CN[j.status] || j.status) +
        (note ? ' · ' + esc(String(note).slice(0, 46)) : '') + '</span>' +
        ((on || j.status === 'PENDING')
          ? '<i class="jbar"><u style="width:' + jobPct(j) + '%"></u></i>' : '') +
        '</div>' + act + retakeBtn + '</div>';
    }).join('');
  }

  function startJobPoll() {
    if (RUN.timer) return;
    RUN.timer = setInterval(async () => {
      const d = await loadJobs();
      const s = (d && d.stats) || {};
      if (!s.pending && !s.running) {
        clearInterval(RUN.timer); RUN.timer = 0;
      }
    }, 2500);
  }

  async function runAll(force) {
    const btn = $('#runStart');
    if (btn) btn.disabled = true;
    try {
      const r = await fetch('/api/run', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ board: boardId, force: !!force })
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || '排队失败');
      if (!d.queued) {
        toast(d.skipped ? ('没有要跑的：' + (d.skipped_detail || [])
          .map(x => x.why).slice(0, 2).join('、')) : '这一板还没有可生成的镜头');
      } else {
        toast('已排 ' + d.queued + ' 个镜头' +
          (d.skipped ? '，跳过 ' + d.skipped + ' 个' : '') +
          ' · 预计 ' + fmtEst(d.estimate) + '（并发 ' + (d.concurrency || 2) + '）');
      }
      await loadJobs();
      startJobPoll();
    } catch (e) {
      toast(String((e && e.message) || e));
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  const runDrawer = $('#runDrawer');
  const runScrim = $('#runScrim');

  function openRun() {
    openDrawer(runDrawer, runScrim);
    runTabSet(RUN.tab || 'jobs');
    loadJobs().then(d => {
      const s = (d && d.stats) || {};
      if (s.pending || s.running) startJobPoll();
    });
  }
  const closeRun = () => closeDrawer(runDrawer, runScrim);

  if ($('#btnRun')) $('#btnRun').onclick = openRun;
  if ($('#runClose')) $('#runClose').onclick = closeRun;
  if (runScrim) runScrim.onclick = closeRun;
  if ($('#runStart')) $('#runStart').onclick = () => runAll($('#runForce') && $('#runForce').checked);
  if ($('#runClear')) $('#runClear').onclick = async () => {
    const r = await fetch('/api/jobs', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'clear', board: boardId })
    });
    const d = await r.json().catch(() => ({}));
    toast(r.ok ? ('清掉了 ' + (d.cleared || 0) + ' 条记录') : (d.error || '清空失败'));
    loadJobs();
  };
  if ($('#runTabs')) $('#runTabs').onclick = ev => {
    const b = ev.target.closest('.rtab');
    if (b) runTabSet(b.dataset.rt);
  };
  if ($('#qaGoRetake')) $('#qaGoRetake').onclick = () => runTabSet('retake');
  if ($('#qaList')) $('#qaList').onclick = ev => {
    if (!ev.target.closest('[data-qframes]')) return;
    const row = ev.target.closest('.qarow');
    const x = row && qaItemOf(row.dataset.qid);
    if (x) showQaFrames(x);
    else toast('这一条没有抽帧记录', 4000);
  };
  if ($('#qaRetakeList')) $('#qaRetakeList').onclick = async ev => {
    if (!ev.target.closest('[data-qretake]')) return;
    const row = ev.target.closest('.qarow');
    const x = row && qaItemOf(row.dataset.qid);
    if (!x) return;
    if (!confirm('补拍「镜 ' + (x.no || '?') + '」：会按当前提示词重新排一次队。继续吗？')) return;
    await retakeBad([x.id]);
  };
  if ($('#qaRetakeAll')) $('#qaRetakeAll').onclick = async () => {
    const n = (((RUN.qa || {}).bad) || []).length;
    if (!n) { toast('没有不合格镜头，不需要补拍', 4000); return; }
    if (!confirm('将补拍 ' + n + ' 个不合格镜头（合格的不重排）。继续吗？')) return;
    await retakeBad(null);
  };
  if ($('#runStat')) $('#runStat').onclick = ev => {
    const chip = ev.target.closest('[data-jfilter]');
    if (!chip) return;
    jobFilter = chip.dataset.jfilter || 'all';
    loadJobs();
  };
  if ($('#jobList')) $('#jobList').onclick = async ev => {
    const rk = ev.target.closest('[data-jretake]');
    if (rk) {
      /* 单条补拍：这条任务对应的镜头，交给 /api/qa/retake 去判断合不合格 */
      const id = rk.dataset.jretake;
      const j = (RUN.jobs || []).find(x => x.id === id);
      const nid = j && j.node;
      if (!nid) { toast('这条任务没有对应镜头', 4000); return; }
      await retakeBad([nid]);
      return;
    }
    const c = ev.target.closest('[data-jcancel]');
    const rt = ev.target.closest('[data-jretry]');
    if (!c && !rt) return;
    const body = c ? { action: 'cancel', id: c.dataset.jcancel }
      : { action: 'retry', id: rt.dataset.jretry };
    const r = await fetch('/api/jobs', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) toast(d.error || '操作失败');
    loadJobs();
    if (rt) startJobPoll();
  };

  /* ============================================================ 自动成片
     一个把「剧本 → 分镜 → 生成 → 成片」串起来的面板。
     关键不是按钮，而是提交前把账算清楚：几镜、多长、多少钱、缺什么。 */
  const AW = {
    step: 0, open: false, running: false, plan: null,
    mode: 'night', force: false, ratio: '', model: '', script: '',
    scriptFrom: null,                       /* 上传进来的文件信息：名称 / 字数 / 约几镜 */
    assets: null, roster: null, wb: null,   /* 资产清单 / 剧本清点结果 / WorkBuddy 设置 */
    prog: null, jobs: [],                   /* 出图进度与逐条任务状态（资产步自动刷新用） */
    assetKind: '角色', assetEngine: '', pickKinds: [],
    assetLoading: false, assetTried: false,
    assetTimer: null, imgReady: false,
    busy: false, retrying: false, timer: null, logs: [], hold: false, holdReason: '',
    touched: false, startedAt: 0,     /* 本次会话动没动过（决定要不要恢复档案）*/
    autoOpen: false,                  /* 一键全自动：快路配置折叠/展开（默认折叠） */
    autoPath: 'auto',                 /* 第一步二选一：auto=一键全自动 / manual=一步步来 */
    autoCfg: null,                    /* 生成配置（存 localStorage，参数步与全自动共用）*/
    imageModel: '',                   /* 生图模型：参数步选，手动与全自动共用 */
    splitModel: null,                 /* 第一步确认的拆镜文本模型 id（存 localStorage）*/
    splitModelTest: null,             /* 旧：单测拆镜的结果，已由下面的 modelTest 代替 */
    modelTest: null,                  /* {agent|image|video:{id,ok,skip,msg}} 一键测试三通道的结果 */
    autoRunId: null, autoProg: null,  /* 一键全自动：当前 run_id + 后端真实进度台账 */
    autoPollTimer: null,              /* 进度轮询定时器 */
    cancelSending: false, cancelDegraded: false,  /* 取消幂等 / 2s 未确认降级 */
    autoDegraded: false,              /* 服务重启后台账 404：轻量降级，不伪造取消/成功 */
    autoRetry: null,                  /* 限流退避：{timer,attempt,left,total} */
    autoHudStarted: false             /* 成功态已把后台任务栏接上，别重复轮询 */
  };
  const AUTO_CFG_KEY = 'canvas.autorun.cfg';
  const AUTO_RUN_KEY = 'canvas.autorun.runid';   /* 刷新后恢复进度面板用 */
  const SPLIT_MODEL_KEY = 'canvas.split.model';  /* 第一步确认的拆镜文本模型 */
  function splitModelId() {
    if (AW.splitModel) return AW.splitModel;
    try { return localStorage.getItem(SPLIT_MODEL_KEY) || ''; } catch (_) { return ''; }
  }
  function splitModelSave(id) {
    AW.splitModel = id || '';
    try { id ? localStorage.setItem(SPLIT_MODEL_KEY, id) : localStorage.removeItem(SPLIT_MODEL_KEY); } catch (_) {}
  }
  function splitModelName() {
    const d = PROV.data || {};
    const models = (d.items || []).filter(x => x.kind === 'agent' && x.enabled !== false);
    const cur = splitModelId();
    const def = (d.defaults || {}).agent || '';
    const effId = cur || def || (models[0] && models[0].id) || '';
    const m = models.find(x => x.id === (cur || effId));
    return m ? (m.name || m.model || m.id) : (cur ? cur : '文本模型');
  }
  const AUTO_PATH_KEY = 'canvas.aw.path';        /* A/B 路径选择，记住但不自动执行 */
  function awPathLoad() {
    try { return localStorage.getItem(AUTO_PATH_KEY) === 'manual' ? 'manual' : 'auto'; }
    catch (_) { return 'auto'; }
  }
  function awPathSave(v) {
    AW.autoPath = v === 'manual' ? 'manual' : 'auto';
    try { localStorage.setItem(AUTO_PATH_KEY, AW.autoPath); } catch (_) {}
  }
  const AUTO_RATIOS = ['16:9', '9:16', '1:1', '4:3'];
  function autoLoadCfg() {
    try {
      const d = JSON.parse(localStorage.getItem(AUTO_CFG_KEY) || '{}');
      return { imageModel: d.imageModel || '', videoModel: d.videoModel || '',
               ratio: RATIOS.indexOf(d.ratio) >= 0 ? d.ratio : '16:9' };
    } catch (_) { return { imageModel: '', videoModel: '', ratio: '16:9' }; }
  }
  function autoSaveCfg(cfg) {
    AW.autoCfg = cfg;
    try { localStorage.setItem(AUTO_CFG_KEY, JSON.stringify(cfg)); } catch (_) {}
  }
  AW.autoPath = awPathLoad();          /* 预选 A，但绝不自动启动 */
  const AW_STEPS = [
    { k: 'script', t: '剧本' },
    { k: 'assets', t: '资产' },
    { k: 'shots', t: '分镜' },
    { k: 'confirm', t: '确认' }
  ];
  const awBox = $('#autoWiz');

  async function awOpen() {
    if (!awBox) return;
    /* 模型配置本来是打开「设置」才懒加载的，直接进向导会拿到空 PROV.data，
       第一步的「确认拆镜文本模型」就误报没有模型。这里先同步一次。 */
    if (!PROV.data) {
      try { await loadProviders(); } catch (_) {}
    }
    AW.open = true;
    awBox.classList.add('on');
    awBox.setAttribute('aria-hidden', 'false');
    $('#awEntry').style.display = 'none';
    /* 本次会话还没动过向导 → 先看有没有上次留下的档案，有就接上 */
    if (!AW.touched) {
      await awRestoreProfile();
      AW.touched = true;
      if (AW.running) awPollStart();
    }
    if (!AW.running && !AW.script) {
      const notes = state.nodes.filter(n => n.type === 'note' && (n.text || '').trim());
      notes.sort((a, b) => (b.text || '').length - (a.text || '').length);
      if (notes[0]) AW.script = notes[0].text || '';
    }
    if (AW.autoRunId) {
      /* 刷新/关窗后还有 run_id：恢复进度面板并接着轮询真实台账 */
      if (!AW.autoPollTimer) autoProgStart(AW.autoRunId);
      else awRender();
    } else {
      awRender();
    }
    if (AW.running) awPollStart();
  }
  function awClose() {
    if (!awBox) return;
    AW.open = false;
    awBox.classList.remove('on');
    awBox.setAttribute('aria-hidden', 'true');
    $('#awEntry').style.display = '';
    /* 托管中关掉向导 ≠ 停止盯梢：后台任务栏（HUD）接着轮询 */
    if (AW.autoRunId) {
      autoProgStop();
      if (!AW.autoHudStarted) { AW.autoHudStarted = true; hudPollStart(); }
    } else if (!AW.running) awPollStop();
    awAssetPollStop();
  }

  /* ---------------- 成片档案：做到哪一步，存到哪一步 ----------------
     以前向导状态只活在内存里，刷新 / 下次打开都得从第一步重来。
     现在按画板存一份：剧本、步骤、参数，下次打开自动接上。 */
  let awSaveTm = 0;
  function awProfileBody(extra) {
    return Object.assign({
      b: boardId,
      flowV: 3,
      step: AW.running ? 3 : AW.step,
      script: AW.script || '',
      scriptFrom: AW.scriptFrom || null,
      mode: AW.mode || 'night',
      force: !!AW.force,
      ratio: AW.ratio || '',
      model: AW.model || '',
      assetKind: AW.assetKind || '角色',
      pickKinds: AW.pickKinds || [],
      running: !!AW.running,
      startedAt: AW.startedAt || 0
    }, extra || {});
  }
  function awSaveProfile(extra) {
    clearTimeout(awSaveTm);
    awSaveTm = setTimeout(() => {
      fetch('/api/aw/profile', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(awProfileBody(extra))
      }).catch(() => {});
    }, 600);
  }
  /* 收尾这一下要立刻落盘：HUD 说了「跑完了」，档案却还写着「在跑」的话，
     用户一关浏览器再打开，又被当成还在跑 —— 状态得先对上再报完成。 */
  function awSaveProfileNow(extra) {
    clearTimeout(awSaveTm);
    return fetch('/api/aw/profile', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(awProfileBody(extra))
    }).catch(() => {});
  }
  function awProfileReset() {
    clearTimeout(awSaveTm);
    fetch('/api/aw/profile', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ b: boardId, reset: true })
    }).catch(() => {});
  }

  async function awRestoreProfile() {
    try {
      const r = await fetch('/api/aw/profile' + boardQuery());
      const d = await r.json();
      const pf = d && d.profile;
      if (!pf || typeof pf !== 'object') return false;
      if (pf.script) AW.script = pf.script;
      if (pf.scriptFrom) AW.scriptFrom = pf.scriptFrom;
      if (pf.mode) AW.mode = pf.mode;
      AW.force = !!pf.force;
      if (pf.ratio) AW.ratio = pf.ratio;
      if (pf.model) AW.model = pf.model;
      if (pf.assetKind) AW.assetKind = pf.assetKind;
      if (Array.isArray(pf.pickKinds)) AW.pickKinds = pf.pickKinds;
      AW.startedAt = pf.startedAt || 0;
      const _raw = Math.max(0, Math.min(4, pf.step | 0));
      /* 旧档案迁移：v3 是新四步；v2 是旧五步（多一个「参数」）；v1 更早，本身就是四步 */
      if (pf.flowV >= 3) AW.step = Math.min(3, _raw);
      else if (pf.flowV === 2) AW.step = [0, 1, 2, 3, 3][Math.min(4, _raw)];
      else AW.step = Math.min(3, _raw);
      if (pf.running) { AW.running = true; AW.step = 3; }
      const at = pf.saved_at ? new Date(pf.saved_at * 1000) : null;
      toast(pf.running
        ? '已接上上次的成片任务（' + (at ? at.toLocaleDateString('zh-CN') : '更早') + '），在后台任务栏里盯着'
        : '已恢复上次的成片档案（' + (at ? at.toLocaleDateString('zh-CN') : '更早') + '），接着编辑就行');
      /* 档案停在「确认」这一步时，账是页面内存里的、刷新就没了：
         不补算一次，面板会永远停在「正在算账…」。 */
      if (!AW.running && AW.step >= 3 && !AW.plan) awPlan(false).catch(() => {});
      return true;
    } catch (_) { return false; }
  }

  /* ---------------- 素材自动连线：资产生成好了，自己挂到提到它的镜头上 ----------------
     依据是「资产规范名去前缀」后在镜头正文里出现过（人名 / 场景名由拆镜时保持原文）。
     只给还没有参考图的镜头补线，用户手动连过的一律不动。 */
  function _awAssetBase(a) {
    return String(a.assetLabel || a.name || '')
      .replace(/\.[a-z0-9]+$/i, '')
      .replace(/^(角色|群演|场景|道具)[_\-]/, '');
  }
  function _awIsScene(a) {
    return /场景/.test(String(a.assetType || '')) || /^场景[_-]/.test(String(a.assetLabel || a.name || ''));
  }
  function _awSceneScore(base, text) {
    return String(base || '').split(/[_\-·\s]+/).filter(t => t.length >= 2)
      .reduce((n, t) => n + (String(text || '').indexOf(t) >= 0 ? 1 : 0), 0);
  }

  function awAutoLinkAssets(force) {
    const assets = state.nodes.filter(n => isPic(n) && awKindOf(n) && (n.assetLabel || n.name));
    if (!assets.length) return 0;
    const shots = awShots().filter(n => force || !(n.refs || []).length);
    if (!shots.length) return 0;
    const scenes = assets.filter(_awIsScene), others = assets.filter(a => !_awIsScene(a));
    let linked = 0;
    shots.forEach(n => {
      const s = n.shot || {};
      const text = [s.scene, n.name, s.desc, s.dialogue, n.prompt].filter(Boolean).join(' ');
      const refs = [], seen = new Set();
      const add = a => {
        if (refs.length >= refCapOf(n) || seen.has(a.id)) return;   // 每镜参考图上限按模型走（HappyWan 50、其余 9）
        seen.add(a.id);
        refs.push({ id: a.id, name: a.name || _awAssetBase(a), type: a.assetType || '' });
      };
      if (force) { n.refs = []; }
      // ① 场景按场次先挂：办公区_白天 对 内景·办公区·白天，分词命中即可
      let best = null, score = 0;
      scenes.forEach(a => {
        const sc = _awSceneScore(_awAssetBase(a), text);
        if (sc > score) { best = a; score = sc; }
      });
      if (!best && scenes.length === 1) best = scenes[0];
      if (best) add(best);
      // ② 角色/道具按名字命中
      others.forEach(a => {
        const base = _awAssetBase(a);
        if (base && base.length >= 2 && text.indexOf(base) >= 0) add(a);
      });
      if (!refs.length) return;
      n.refs = refs;
      const prompt = String(n.prompt || '');
      if (prompt.indexOf('参考图 @图') < 0) {
        n.prompt = prompt.replace(/[，； ]+$/, '') + '；参考图 ' +
          refs.map((r, i) => '@图' + (i + 1) + '(' + r.name + ')').join(' ');
      }
      linked++;
    });
    if (linked) {
      commit(); scheduleSave();
      toast('已挂 ' + linked + ' 镜：每镜先锁场景图，再挂角色/道具（最多 9 张）');
    }
    return linked;
  }

  const awShots = () => state.nodes.filter(n => isGen(n.type));
  const awRefCount = () => state.nodes.reduce((k, n) =>
    k + (isGen(n.type) ? ((n.refs || []).length + (n.frameRef ? 1 : 0)) : 0), 0);

  function awRail() {
    /* 进度面板期间 R0 步骤条停在「剧本」，不被后台档案的 running 抢走 */
    const runningRail = AW.running && !AW.autoRunId;
    const steps = runningRail ? AW_STEPS.concat([{ k: 'run', t: '托管中' }]) : AW_STEPS;
    $('#awRail').innerHTML = steps.map((s, i) => {
      const cls = i === AW.step ? 'on' : (i < AW.step ? 'done' : '');
      return `<div class="aw-step ${cls}"><span class="n">${i < AW.step ? '✓' : (i + 1)}</span><span class="t">${s.t}</span></div>`;
    }).join('<div class="aw-sep"></div>');
  }

  /* 面板重绘会整块换 innerHTML，滚动位置会跟着归零——用户往下滑两行就被弹回顶部。
     重绘前记下各滚动容器的位置，重绘后原样还回去。 */
  function awSaveScroll(body) {
    const out = [];
    body.querySelectorAll('*').forEach(el => {
      if (!(el.scrollTop > 0 || el.scrollLeft > 0)) return;
      const cls = typeof el.className === 'string' ? el.className.trim().split(/\s+/)[0] : '';
      if (cls) out.push({ cls: cls, t: el.scrollTop, l: el.scrollLeft });
    });
    return out;
  }
  function awRestoreScroll(body, saved) {
    (saved || []).forEach(s => {
      const el = body.querySelector('[class~="' + s.cls + '"]');
      if (el) { el.scrollTop = s.t; el.scrollLeft = s.l; }
    });
  }

  function awRender() {
    if (!awBox) return;
    awRail();
    const body = $('#awBody');
    const savedScroll = awSaveScroll(body);
    /* run_id 在就一定渲染进度面板，哪怕后台档案已把 AW.running 置起来 */
    const step = AW.autoRunId ? 'script' : (AW.running ? 'run' : AW_STEPS[AW.step].k);
    if (step === 'script') body.innerHTML = awPaneScript();
    else if (step === 'assets') body.innerHTML = awPaneAssets();
    else if (step === 'shots') body.innerHTML = awPaneShots();
    else if (step === 'confirm') body.innerHTML = awPaneConfirm();
    else body.innerHTML = awPaneRun();
    awRestoreScroll(body, savedScroll);

    const inProgress = !!AW.autoRunId;
    const pgState = (AW.autoProg && AW.autoProg.state) || 'running';
    awSyncBar(inProgress, pgState);
    const shots = awShots().length;
    const note = inProgress ? '真实进度 · 已完成内容会保留'
      : (AW.running ? '任务在服务端跑，关掉页面也不影响'
      : (shots ? ('画布上已有 ' + shots + ' 个生成节点') : '画布上还没有镜头节点'));
    $('#awNote').textContent = note;
    if (step === 'script') {
      const ta = $('#awScript');
      if (ta) {
        ta.addEventListener('input', () => {
          AW.script = ta.value;
          AW.touched = true;
          awSaveProfile();
          const c = $('#awCount');
          if (c) c.textContent = awCountTx();
        });
      }
      const fi = $('#awFile');
      if (fi) fi.addEventListener('change', () => {
        const f = fi.files && fi.files[0];
        fi.value = '';                    /* 清掉，同一个文件再选一次也能触发 */
        if (f) awLoadScriptFile(f);
      });
      /* 一键全自动：两个模型下拉改了就记住，下次进来还是这个选择 */
      const ac = AW.autoCfg || (AW.autoCfg = autoLoadCfg());
      body.querySelectorAll('[data-awauto]').forEach(sel => {
        sel.value = ac[sel.dataset.awauto] || '';
        sel.addEventListener('change', () => {
          ac[sel.dataset.awauto] = sel.value;
          autoSaveCfg(ac);
        });
      });
      /* 三类模型都在第一步定：拆镜文本 / 生图 / 生视频 */
      const imgSel = body.querySelector('[data-aw="imgmodel"]');
      if (imgSel) imgSel.addEventListener('change', () => {
        AW.imageModel = imgSel.value;
        const ci = AW.autoCfg || (AW.autoCfg = autoLoadCfg());
        ci.imageModel = AW.imageModel;
        autoSaveCfg(ci);
        awSaveProfile();
        const opt = imgSel.options[imgSel.selectedIndex];
        toast('生图模型改为「' + ((opt && opt.text) || '模型默认') + '」');
      });
      const vidSel = body.querySelector('[data-aw="vidmodel"]');
      if (vidSel) vidSel.addEventListener('change', () => {
        AW.model = vidSel.value;
        const cv = AW.autoCfg || (AW.autoCfg = autoLoadCfg());
        cv.videoModel = AW.model;
        autoSaveCfg(cv);
        awSaveProfile();
        const opt = vidSel.options[vidSel.selectedIndex];
        toast('生视频模型改为「' + ((opt && opt.text) || '默认') + '」');
      });
      /* 拆镜文本模型：切换即记住，清掉上次测试结果（换模型要重测） */
      const smSel = body.querySelector('[data-aw="splitmodel"]');
      if (smSel) smSel.addEventListener('change', () => {
        splitModelSave(smSel.value);
        if (AW.modelTest) delete AW.modelTest.agent;
        awRender();
      });
    }

    if (step === 'assets') {
      if (!AW.assetTried) awLoadAssets();
      const af = $('#awAssetFile');
      if (af) af.addEventListener('change', () => {
        const files = [...af.files];
        af.value = '';
        if (files.length) awUploadAssets(files);
      });
      /* 这一步开着就每 3 秒对一次队列：进度条自己会动，出完的图自己贴回卡片。
         注意别在这里直接调 awLoadAssets —— 它结尾会 awRender，就成了死循环。 */
      awAssetPollStart();
    } else {
      awAssetPollStop();
    }
  }

  /* 底栏只有一个真值来源：进度中「取消任务」，终态「关闭面板/打开队列」。
     进度刷新只调这个函数，不整页 awRender，避免输入框/焦点被重建。 */
  function awSyncBar(inProgress, pgState) {
    const prev = $('#awPrev'), go = $('#awNext');
    if (!prev || !go) return;
    prev.classList.remove('danger');
    if (AW.autoDegraded) {
      /* 台账没了，取消语义不成立；只给关闭/打开队列 */
      prev.disabled = false;
      prev.textContent = '关闭面板';
      go.disabled = false;
      go.innerHTML = '<span>打开队列</span>';
    } else if (inProgress && pgState === 'running') {
      prev.disabled = !!AW.cancelSending;
      prev.textContent = AW.cancelSending ? '正在取消…' : '取消任务';
      prev.classList.add('danger');
      go.disabled = true;
      go.innerHTML = '<span>生成中…</span>';
    } else if (inProgress) {
      prev.disabled = false;
      prev.textContent = '关闭面板';
      go.disabled = false;
      go.innerHTML = '<span>' + (pgState === 'ok' ? '打开队列' : '重新运行') + '</span>';
    } else if (AW.running) {
      prev.disabled = true;
      prev.textContent = '上一步';
      go.disabled = false;
      go.innerHTML = '<span>打开队列</span>';
    } else {
      prev.disabled = AW.step === 0 ? false : AW.busy;
      prev.textContent = AW.step === 0 ? '关闭' : '上一步';
      if (AW.step === AW_STEPS.length - 1) {
        go.disabled = !(AW.plan && AW.plan.ready) || AW.busy;
        go.innerHTML = '<span>开始生成</span>';
      } else {
        go.disabled = AW.busy;
        go.innerHTML = '<span>下一步</span>';
      }
    }
  }

  const AW_MI = {
    text: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M13.4 5.2 18.8 10.6"/><path d="M4.6 19.4l1.1-4.2 8.9-8.9a1.7 1.7 0 0 1 2.4 0l1.7 1.7a1.7 1.7 0 0 1 0 2.4l-8.9 8.9-4.2 1.1z"/></svg>',
    image: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="3.6" y="4.8" width="16.8" height="14.4" rx="2.2"/><circle cx="8.8" cy="9.8" r="1.5"/><path d="M4.8 17.6 9.9 12l3.3 3.3 2.4-2.4 3.7 3.7"/></svg>',
    video: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="3.6" y="5.2" width="16.8" height="13.6" rx="2.4"/><path d="M10.2 9.4v5.2l4.4-2.6z"/></svg>'
  };
  /* 第一步「模型」表：拆镜 / 生图 / 生视频本来就是同一组配置，三行共用一套骨架
     （标签 + 下拉 + 右侧操作区），只有拆镜多一个「连通状态 + 测试」。
     右侧操作区定宽，三行下拉左右两端都对齐，不再是一张大卡配两个裸下拉。 */
  /* 下拉里存的是模型名 / 线路键，探活要的是线路 id：这里统一翻回去 */
  function modelLineFor(kind, val) {
    const d = PROV.data || {};
    const items = d.items || [];
    const def = (d.defaults || {})[kind] || '';
    if (kind === 'agent') {
      return val || def || ((items.find(x => x.kind === 'agent' && x.enabled !== false) || {}).id) || '';
    }
    if (kind === 'video') {
      const prov = String(val || '').split('|')[0];
      if (prov) return prov;
      if (def) return def;
      const it = items.find(x => x.kind === 'video' && x.enabled !== false);
      return (it && it.id) || '';
    }
    const name = String(val || '');
    if (name && name !== 'workbuddy') {
      const hit = items.find(x => x.kind === 'image' && x.enabled !== false &&
        (((x.models || []).includes(name)) || x.model === name));
      if (hit) return hit.id;
    }
    if (def) return def;
    const it = items.find(x => x.kind === 'image' && x.enabled !== false);
    return (it && it.id) || '';
  }

  /* 第一步「模型」表：三行同一套骨架，右侧只留一个状态点。
     测试改成一次打三条线路（右上角「一键测试」），行内不再各挂按钮。 */
  function splitModelBarHtml() {
    const d = PROV.data || {};
    const models = (d.items || []).filter(x => x.kind === 'agent' && x.enabled !== false);
    const cur = splitModelId();
    const def = (d.defaults || {}).agent || '';
    const effId = cur || def || (models[0] && models[0].id) || '';
    const opts = models.map(m =>
      `<option value="${esc(m.id)}" ${m.id === effId ? 'selected' : ''}>${esc(m.name || m.model || m.id)}${m.id === def ? '（默认）' : ''}</option>`
    ).join('') || '<option value="">（设置里还没有文本模型）</option>';
    /* 生图 / 生视频当前选中的 key：口径跟参数步一致 */
    const cfg0 = AW.autoCfg || autoLoadCfg();
    const imgCur = AW.imageModel || cfg0.imageModel || '';
    const vidCur = AW.model || cfg0.videoModel || '';
    /* 已测结果：只认「测的就是这条线路」的那份，换线路自动回到未测试 */
    const st = AW.modelTest || {};
    const curLine = {
      agent: modelLineFor('agent', effId),
      image: imgCur === 'workbuddy' ? 'workbuddy' : modelLineFor('image', imgCur),
      video: modelLineFor('video', vidCur)
    };
    const NAME = { agent: '拆镜', image: '生图', video: '生视频' };
    const badge = kind => {
      const r = st[kind];
      if (!r) return { cls: '', txt: '未测试', msg: '还没测过：点右上角「一键测试」' };
      if (r.skip) return { cls: 'ok', txt: '无需测试', msg: r.msg || '' };
      if (!curLine[kind] || r.id !== curLine[kind]) return { cls: '', txt: '未测试', msg: '换了线路，要重新测' };
      return { cls: r.ok ? 'ok' : 'bad', txt: r.ok ? '连通' : '失败', msg: r.msg || '' };
    };
    const cell = kind => {
      const x = badge(kind);
      return `<span class="aw-mb ${x.cls}" data-role="mb-${kind}" title="${esc(x.msg)}">${x.txt}</span>`;
    };
    const bads = ['agent', 'image', 'video'].filter(k => {
      const r = st[k];
      return r && !r.ok && !r.skip && curLine[k] && r.id === curLine[k];
    });
    const msg = bads.length
      ? `<div class="aw-mmsg bad" data-role="mtest-msg">${bads.map(k => esc(NAME[k] + '：' + (st[k].msg || '未通过'))).join(' · ')}</div>`
      : '';
    return `<div class="aw-mtab" role="group" aria-label="模型">
      <div class="aw-mr">
        <span class="aw-mk"><span class="aw-mi" aria-hidden="true">${AW_MI.text}</span>拆镜</span>
        <span class="aw-sb">
          <select class="aw-sel" data-aw="splitmodel" aria-label="拆镜文本模型" title="换一条就换拆镜用的模型">${opts}</select>
        </span>
        <span class="aw-ma">${cell('agent')}</span>
      </div>
      <div class="aw-mr">
        <span class="aw-mk"><span class="aw-mi" aria-hidden="true">${AW_MI.image}</span>生图</span>
        <span class="aw-sb">
          <select class="aw-sel" data-aw="imgmodel" aria-label="生图模型" title="换一条就换生图用的模型">${IMG_MODELS.map(m =>
            `<option value="${esc(m.id)}"${m.id === imgCur ? ' selected' : ''}>${esc(m.label)}</option>`).join('')}</select>
        </span>
        <span class="aw-ma">${cell('image')}</span>
      </div>
      <div class="aw-mr">
        <span class="aw-mk"><span class="aw-mi" aria-hidden="true">${AW_MI.video}</span>生视频</span>
        <span class="aw-sb">
          <select class="aw-sel" data-aw="vidmodel" aria-label="生视频模型" title="换一条就换生视频用的模型">${VID_MODELS.filter(m => m.key && !m.bad).map(m =>
            `<option value="${esc(m.key)}"${m.key === vidCur ? ' selected' : ''}>${esc(m.label)}</option>`).join('')}</select>
        </span>
        <span class="aw-ma">${cell('video')}</span>
      </div>
    </div>${msg}`;
  }


  function awPaneScript() {
    const shots = awShots().length;
    const f = AW.scriptFrom;
    const ratioCur = AW.ratio || (awShots()[0] && awShots()[0].ratio) || '16:9';
    const cfg0 = AW.autoCfg || autoLoadCfg();
    const imgCur = AW.imageModel || cfg0.imageModel || '';
    const vidCur = AW.model || cfg0.videoModel || '';
    /* R4：有 run_id 时「替换」快路，不是把它插到同一屏里 —— 慢路整串一起隐藏。
       剧本是 A/B 共用基座，进度中只留一行只读摘要，不再渲染 130px textarea。 */
    if (AW.autoRunId) {
      const firstLine = String(AW.script || '').split('\n').map(s => s.trim()).find(Boolean) || '未填写剧本';
      const brief = firstLine.length > 46 ? firstLine.slice(0, 46) + '…' : firstLine;
      return `<div class="aw-pane mode-progress">
        <div class="aw-script-compact" title="${esc(firstLine)}">
          <span class="k">剧本</span><span class="v">${esc(brief)}</span><span class="ro">只读</span>
        </div>
        <div id="awAutoProgHost" aria-live="polite" aria-atomic="true">${autoProgHtml(AW.autoProg)}</div>
      </div>`;
    }

    return `<div class="aw-pane">
      <p class="aw-lead">手写 / 粘贴 / 拖文件都行 · 系统按连线顺序一镜一镜跑</p>

      <section class="aw-script" aria-label="剧本">
        <input type="file" id="awFile" hidden accept=".txt,.text,.md,.markdown,.fountain,.spmd,.fdx,.rtf,.docx,.srt,.vtt,.csv">
        <div class="aw-src-grid">
          <div class="aw-drop aw-src" id="awDrop" data-aw="pick" title="点这里选文件，也可以直接把文件拖进来">
            <span class="aw-drop-ic">
              <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
                <path d="M12 16.5V4.6"/><path d="M7.6 9 12 4.6 16.4 9"/><path d="M4.6 15.4v2.8a1.8 1.8 0 0 0 1.8 1.8h11.2a1.8 1.8 0 0 0 1.8-1.8v-2.8"/>
              </svg>
            </span>
            <div class="aw-drop-tx">
              <b>上传剧本文件</b>
              <i>点这里选，或直接拖进来 · txt / md / docx / fdx / rtf / srt · 16MB 以内</i>
            </div>
          </div>
          <button type="button" class="aw-drop aw-src" data-aw="fromCanvas" title="取画布上最长的一段文字当剧本">
            <span class="aw-drop-ic">
              <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
                <rect x="4" y="4.5" width="16" height="15" rx="2"/><path d="M8 9h8M8 12.5h8M8 16h5"/>
              </svg>
            </span>
            <div class="aw-drop-tx">
              <b>从画布读取剧本</b>
              <i>用画布上最长的一段文字，省得重新粘一遍</i>
            </div>
          </button>
        </div>
        ${f ? `<div class="aw-file">
          <span class="aw-file-ic">▤</span>
          <span class="aw-file-nm" title="${esc(f.name)}">${esc(f.name)}</span>
          <span class="aw-file-mt">${esc(f.fmt || '')} · ${f.chars || 0} 字 · 约 ${f.beats || 0} 镜</span>
          <button class="aw-file-x" data-aw="clearFile" title="移除这个文件">移除</button>
        </div>` : ''}
        <div class="aw-field">
          <div class="aw-lab">剧本 / 分镜提示词 <em>一行一镜最好拆</em>
            <span class="aw-count" id="awCount">${awCountTx()}</span></div>
          <textarea class="aw-ta" id="awScript" placeholder="例：&#10;镜头1：雨夜，少年推开木门，门轴吱呀&#10;镜头2：屋内一盏油灯，火苗被风压低&#10;镜头3：他从怀里掏出一枚铜钱，放在桌上">${esc(AW.script)}</textarea>
        </div>
      </section>

      <div class="aw-field aw-models">
        <div class="aw-lab">模型 <em>拆镜 / 生图 / 生视频，都在这里定</em>
          <button class="aw-mtest" data-aw="mtestall" type="button" title="拆镜、生图、生视频三条线路一起探活">一键测试</button>
        </div>
        ${splitModelBarHtml()}
      </div>

      <div class="aw-field">
        <div class="aw-lab">画幅 <em>批量出片统一用这个比例</em></div>
        <div class="aw-row" data-role="ratio-row">${RATIOS.map(r =>
          `<button class="aw-chip ${r === ratioCur ? 'on' : ''}" data-aw="ratio" data-v="${r}">${r}</button>`).join('')}</div>
      </div>
      <div class="aw-hr"></div>
      <div class="aw-list">
        <div class="aw-li ${shots ? 'ok' : 'warn'}"><span class="ic">${shots ? '✓' : '○'}</span>
          <span>${shots ? ('画布上已有 <b>' + shots + '</b> 个生成节点，可以直接继续') : '画布上还没有生成节点，去「分镜」拆一次'}</span></div>
      </div>
      <div class="aw-field">
        <div class="aw-lab">执行方式 <em>只决定要不要逐步停，不改变跑什么</em></div>
        <div class="aw-pick">
          <div class="aw-card2 ${AW.autoPath !== 'manual' ? 'on' : ''}" data-aw="awpath" data-v="auto">
            <span class="tg">推荐</span>
            <div class="h">全自动托管</div>
            <div class="d">拆镜 → 补资产 → 排产 → 开跑一路到底，确认后不用再点</div>
          </div>
          <div class="aw-card2 ${AW.autoPath === 'manual' ? 'on' : ''}" data-aw="awpath" data-v="manual">
            <div class="h">逐步确认</div>
            <div class="d">每步停下等你点，资产和分镜先自己过一遍</div>
          </div>
        </div>
      </div>
      <div class="aw-reset-row">
        <button class="aw-link" data-aw="awreset" title="清空这块画板的成片档案，从第一步重来">从头开始</button>
      </div>
    </div>`;
  }

  /* 字数提示：剧本框下面那行小字，随手更新，不重绘面板 */
  function awCountTx() {
    const n = (AW.script || '').replace(/\s/g, '').length;
    const l = (AW.script || '').split('\n').filter(s => s.trim()).length;
    return n ? (n + ' 字 · ' + l + ' 行') : '还没内容';
  }

  /* ============================================================ 资产步
     资产 = 画布上的图片节点。这里干三件事：
     1) 有图就传、命名不合规就改成「类型_名称_视角」，文件也跟着改；
     2) 没图就按剧本清点：主角 / 配角 / 群演 / 场景 / 道具，一个不漏；
     3) 缺的按清单建卡片，再出图（走设置的默认引擎：WorkBuddy 派单 或 本地图片模型）。 */
  const AW_KINDS = ['角色', '群演', '场景', '道具'];

  function awPaneAssets() {
    const a = AW.assets;
    const st = a ? a.stats : null;
    const by = (st && st.byType) || {};
    const cnt = lab => by[lab] || { total: 0, ok: 0 };
    const items = (a && a.items) || [];
    const bad = items.filter(x => !x.ok && !x.pending);
    const pend = items.filter(x => x.pending);
    const roster = AW.roster;
    const plan = (roster && roster.plan) || [];
    const need = plan.filter(x => !x.exists);
    const eng = awEngine();
    const wbOff = AW.wb && AW.wb.settings && !AW.wb.settings.enabled;
    const autoLocal = !AW.wb || !AW.wb.settings || AW.wb.settings.autoLocal !== false;
    const autoAfter = (AW.wb && AW.wb.settings && AW.wb.settings.autoAfter) || 45;
    const shots = awShots().length;
    const withRef = awShots().filter(n => (n.refs || []).length || n.frameRef).length;
    const prog = AW.prog || null;
    const jobs = AW.jobs || [];
    /* 没出成的（含本地出图失败）：进度条下面给一份可点重试的清单 */
    const fails = awFailedCards();
    /* 原因只留前半句（接口给的那串「（提示：…）」太长，一行放不下），全文放在 title 里 */
    const whyShort = s => {
      const t = String(s || '').replace(/（提示[^）]*）/g, '').replace(/\s+/g, ' ').trim();
      return t.length > 34 ? t.slice(0, 34) + '…' : t;
    };
    /* 这一批还在跑就别把主按钮画成一张空卡片：用户会以为点漏了，再点一次就重复扣积分 */
    const flying = awGenInFlight();

    /* 清单里每一项现在到底什么状态：以队列为准，比 plan 里的快照准 */
    const jobOf = x => jobs.find(j => j.label === x.label && j.b === boardId);
    const stateOf = x => {
      const j = jobOf(x);
      if (j) return { s: j.status === 'done' ? 'done' : j.status === 'running' ? 'running'
                        : j.status === 'failed' ? 'failed' : 'wait',
                   t: j.status === 'done' ? '已完成' : j.status === 'running' ? '生成中'
                        : j.status === 'failed' ? '失败' : '排队中' };
      if (x.exists) return { s: 'have', t: '已有' };
      if (x.queued) return { s: 'wait', t: eng === 'api' ? '生成中' : '已派单' };
      return { s: 'miss', t: '缺' };
    };
    const grp = t => plan.filter(x => x.type === t);

    return `<div class="aw-pane">
      <div class="aw-astbar">
        ${AW_KINDS.map(t => `<span class="aw-ac ${cnt(t).total ? (cnt(t).ok === cnt(t).total ? 'ok' : 'warn') : ''}">${t}<b>${cnt(t).ok}</b>/${cnt(t).total}</span>`).join('')}
        ${pend.length ? `<span class="aw-ac wait">待生成<b>${pend.length}</b></span>` : ''}
      </div>

      <!-- ① 主操作：一屏只有一个主角按钮 -->
      <div class="aw-hero ${roster ? (need.length ? (flying ? 'flying' : '') : 'done') : ''}">
        <div class="aw-hero-hd">
          <b>${roster ? (flying ? '正在生成 ' + flying.left + ' 张，别重复点'
                               : (need.length ? '还缺 ' + need.length + ' 张资产' : '资产齐了，可以往下走'))
                      : (awAssetCards().length ? '画布上已有 ' + awAssetCards().length + ' 张资产'
                                               : '先从剧本清点资产')}</b>
          <i>${roster ? esc(roster.note || '')
                      : (awAssetCards().length
                          ? '要看还缺哪几个角色 / 场景就再清点一次；已经出好的图不会被替换'
                          : '读透剧本：主角、配角、群演、每个场景、关键道具，一个不漏')}</i>
        </div>
        <div class="aw-row">
          ${roster
            ? (flying
                ? `<button class="aw-big flying" data-aw="genMissing" title="已经在生成，再点只会提示，不会重复提交">生成中 · ${flying.left} 张</button>
                   <button class="aw-chip" data-aw="roster">重新清点</button>`
                : `<button class="aw-big" data-aw="genMissing" ${need.length ? '' : 'disabled'}>${need.length ? '生成这 ' + need.length + ' 张' : '没有缺的'}</button>
                   <button class="aw-chip" data-aw="roster">重新清点</button>`)
            : `<button class="aw-big" data-aw="roster">按剧本清点</button>`}
        </div>
      </div>

      <!-- ①.5 只查某一类：缺什么就补什么，不用每次全量重读剧本 -->
      <div class="aw-tools">
        <span class="aw-tools-k">筛选</span>
        ${AW_KINDS.map(t => `<button class="aw-chip ${AW.pickKinds.indexOf(t) >= 0 ? 'on' : ''}" data-aw="rk" data-v="${t}">${t}</button>`).join('')}
        <button class="aw-chip ${AW.pickKinds.length ? 'on' : ''}" data-aw="rcheck">${AW.pickKinds.length ? '检索缺的' + AW.pickKinds.join('、') : '检索（不选=全查）'}</button>
      </div>

      <!-- ② 进度：派单之后最该看到的东西 -->
      ${prog && prog.total ? `<div class="aw-prog ${prog.left ? 'run' : 'done'}">
        <div class="aw-prog-hd">
          <b>${prog.done}/${prog.total}</b>
          <span>${prog.left
            ? (prog.running ? prog.running + ' 张生成中' : '等待取单') + (prog.pending ? ' · ' + prog.pending + ' 张排队' : '')
            : (prog.failed ? prog.failed + ' 张失败，往下点重试' : '全部出完了，回画布看片')}</span>
          <em>${prog.left ? '自动进行，不用再操作' : ''}</em>
        </div>
        <div class="aw-prog-bar"><i style="width:${Math.max(2, prog.percent)}%"></i></div>
        ${prog.left && eng === 'workbuddy' ? `<div class="aw-row" style="gap:6px">
          ${AW.imgReady ? `<button class="aw-chip" data-aw="runLocal">不等了，用本地模型出这 ${prog.pending || prog.left} 张</button>` : ''}
        </div>
        ${autoLocal && AW.imgReady ? `<div class="aw-li"><span class="ic">○</span><span>${autoAfter} 秒还没人取单，
          会自动改用本地图片模型出图 —— 关掉窗口也不影响，不用守着</span></div>`
          : (AW.imgReady ? '' : `<div class="aw-li"><span class="ic">○</span><span>本地还没有能出图的接口，
          这批不会自动改道，会一直等 WorkBuddy 取单（想要自动兜底就去「接口」里添一条图片线路）</span></div>`)}` : ''}
      </div>` : ''}

      <!-- ②.5 没出成的：一条一条写清原因，一个按钮重来 -->
      ${fails.length ? `<div class="aw-fail">
        <div class="aw-fail-hd">
          <b>${fails.length} 张没出成</b>
          <i>看下面的原因；提示词改好后点重试，按最新的提示词重跑，不用重新清点</i>
        </div>
        <div class="aw-fail-list">
          ${fails.map(f => `<div class="aw-fail-row" title="${esc(f.why)}">
            ${f.kind ? `<span class="k">${esc(f.kind)}</span>` : ''}
            <span class="n">${esc(f.label || '未命名')}</span>
            <span class="w" title="${esc(f.why)}">${esc(whyShort(f.why))}</span>
          </div>`).join('')}
        </div>
        <div class="aw-row">
          <button class="aw-chip warn" data-aw="retryFailed" title="按画板上现在的提示词，把这 ${fails.length} 张重新派一遍">
            重试这 ${fails.length} 张
          </button>
        </div>
      </div>` : ''}

      <!-- ③ 清点结果，按类型分组，每行带一句「凭什么是这个人」 -->
      ${roster ? `<div class="aw-ros">
        <div class="aw-ros-h">剧本清点
          <em>角色 ${grp('角色').length} · 群演 ${grp('群演').length} · 场景 ${grp('场景').length} · 道具 ${grp('道具').length}</em></div>
        ${plan.length ? AW_KINDS.map(t => {
            const rows = grp(t);
            if (!rows.length) return '';
            return `<div class="aw-grp">
              <div class="aw-grp-h">${t}<b>${rows.length}</b></div>
              ${rows.map(x => {
                const s = stateOf(x);
                return `<div class="aw-ros-row ${s.s}">
                  <span class="n">${esc(x.name || x.label)}${x.view ? `<u>${esc(x.view)}</u>` : ''}
                    <i>${esc(x.desc || (x.type === '场景' ? '剧本没写陈设，出图会比较空' : '剧本里没写外形，出图会比较笼统'))}</i></span>
                  <span class="s">${s.t}</span>
                </div>`;
              }).join('')}
            </div>`;
          }).join('')
          : '<div class="aw-ros-row"><span class="n">剧本里没读出角色或场景 —— 补一段有人物、有场次的文字再清点</span></div>'}
      </div>` : ''}

      <!-- ④ 次要工具：上传 / 改名，收成一行 -->
      <div class="aw-tools">
        <span class="aw-tools-k">批量</span>
        <input type="file" id="awAssetFile" hidden multiple accept="image/*">
        ${bad.length ? `<button class="aw-chip warn" data-aw="fixAll">修正 ${bad.length} 张命名</button>` : ''}
        ${awAssetCards().length ? `<button class="aw-chip" data-aw="relayout" title="按角色 / 群演 / 场景 / 道具分块，等距摆好；同时清掉旧场次横条">重排成整齐的块 · ${awAssetCards().length}</button>` : ''}
        ${(awAssetCards().length && awShots().length) ? `<button class="aw-chip" data-aw="relink" title="按场次重新挂场景图，再挂角色/道具，最多9张">重新挂场景图</button>` : ''}
        <span class="aw-tools-k">归类</span>
        ${AW_KINDS.map(t => `<button class="aw-chip ${AW.assetKind === t ? 'on' : ''}" data-aw="akind" data-v="${t}">${t}</button>`).join('')}
        <span class="aw-tools-k">拖进来按这个类型改名</span>
      </div>
      <div class="aw-drop" id="awAssetDrop" data-aw="pickAsset" title="点这里选图片，也可以直接把图拖进来">
        <span class="aw-drop-ic">
          <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
            <rect x="3.4" y="4.6" width="17.2" height="14.8" rx="2.2"/><circle cx="8.6" cy="9.6" r="1.5"/><path d="M4 17.4l4.6-4.2 3.4 3 3-2.6 4 3.8"/>
          </svg>
        </span>
        <div class="aw-drop-tx">
          <b>上传资产图</b>
          <i>可多选 / 拖进来 · png jpg webp · 自动改成「${AW.assetKind}_名称」</i>
        </div>
        <div class="aw-drop-btns">
          <button type="button" class="aw-drop-go solid" data-aw="pickAsset">本地上传</button>
          <button type="button" class="aw-drop-go" data-aw="pickLib" title="从已经生成 / 上传过的素材里挑">素材库</button>
        </div>
      </div>

      ${wbOff && eng === 'workbuddy' ? '<div class="aw-li warn"><span class="ic">!</span><span>WorkBuddy 接入是关着的（设置 → WorkBuddy 里打开），现在派单会被拒</span></div>' : ''}

      <!-- ⑤.5 画布上已有的资产：常显，不做折叠 —— 以前整行是可点的 summary，
           想点名字改名却先把整块收起来了，看着像「一点就自动收回」的 bug -->
      ${items.length ? `<div class="aw-fold">
        <div class="aw-fold-h">画布上的资产 ${items.length} 张 <em>点名字就能改，改完文件也跟着改名</em></div>
        <div class="aw-astlist">
          ${items.map(x => `<div class="aw-ast ${x.ok ? '' : 'bad'} ${x.pending ? 'wait' : ''}">
            <span class="th">${x.src ? `<img src="${esc(x.src)}" alt="">` : ''}</span>
            <input class="aw-ast-in" value="${esc(x.label || x.name || '')}" data-asset="${esc(x.id)}"
                   title="${x.ok ? esc(x.name || '') : ('建议改成：' + esc(x.suggest || ''))}">
            <span class="st">${x.pending ? '待生成' : (x.ok ? '✓' : '不合规')}</span>
          </div>`).join('')}
        </div>
      </div>` : ''}

      <div class="aw-list">
        <div class="aw-li ${withRef ? 'ok' : 'warn'}"><span class="ic">${withRef ? '●' : '○'}</span>
          <span>${shots ? (`${withRef}/${shots} 个镜头挂了参考图；每镜最多 9 张，按 <b>图1 图2</b> 对应正文引用`) : '画布上还没有镜头节点'}</span></div>
      </div>
    </div>`;
  }

  function awEngine() {
    /* 只在设置里定（设置 → WorkBuddy → 默认生图引擎）；资产步不再有这个选择器 */
    const s = (AW.wb && AW.wb.settings) || {};
    if (s.engineSet) return s.engine === 'api' ? 'api' : 'workbuddy';
    /* 没手动选过：画布自己能出图就直接出，不让人排队等取单 */
    return AW.imgReady ? 'api' : 'workbuddy';
  }

  async function awLoadAssets() {
    if (AW.assetLoading) return;
    AW.assetLoading = true;
    AW.assetTried = true;
    try {
      const [a, w, j] = await Promise.all([
        fetch('/api/assets' + boardQuery()).then(r => r.json()),
        fetch('/api/wb' + boardQuery()).then(r => r.json()).catch(() => null),
        fetch('/api/wb/jobs' + boardQuery()).then(r => r.json()).catch(() => null)
      ]);
      if (a && a.items) AW.assets = a;
      if (w && w.settings) { AW.wb = w; AW.imgReady = !!w.imageReady; }
      if (j) { AW.prog = j.progress || null; AW.jobs = j.items || []; }
    } catch (_) { /* 读不到就保持上一次的，不打断操作 */ }
    AW.assetLoading = false;
    if (AW.open && !AW.running && AW_STEPS[AW.step] && AW_STEPS[AW.step].k === 'assets') awRender();
  }

  /* 出图是「别的进程」在跑：服务端把图写回画板文件，浏览器这边不会自动知道。
     所以轮询时顺手把远端结果捞到卡片上，否则用户永远看到「生成中」的空卡。 */
  async function syncGenFromServer() {
    let d = null;
    try { d = await fetch('/api/board' + boardQuery()).then(r => r.json()); } catch (_) { return 0; }
    let hits = 0;
    (d.nodes || []).forEach(x => {
      const cur = nodeById(x.id);
      if (!cur) return;
      const dirty = (x.src && x.src !== cur.src) || (x.status && x.status !== cur.status) ||
                    (x.name && x.name !== cur.name);
      if (!dirty) return;
      if (x.src) cur.src = x.src;
      if (x.name) cur.name = x.name;
      if (x.assetLabel) cur.assetLabel = x.assetLabel;
      if (x.status) cur.status = x.status;
      if ('error' in x) cur.error = x.error || '';
      try { renderPrev(cur); refreshGen(cur); } catch (_) {}
      hits++;
    });
    if (hits) { commit(); }
    return hits;
  }

  /* 资产步的自动刷新：派单之后进度条要自己动，人不用盯着点 */
  function awAssetPollStart() {
    if (AW.assetTimer) return;
    AW.assetTimer = setInterval(() => {
      if (!AW.open || AW.running) return;
      if (!AW_STEPS[AW.step] || AW_STEPS[AW.step].k !== 'assets') return;
      const ae = document.activeElement;
      // 正在改名就别重绘，会把输入框顶掉
      if (ae && ae.tagName === 'INPUT' && ae.closest && ae.closest('#awBody')) return;
      syncGenFromServer().then(h => {
        if (h) toast('有 ' + h + ' 张图回来了，卡片已更新');
        awLoadAssets();
        /* 资产图陆续回来：出一张挂一张，提到它的镜头自动接上参考图 */
        if (h) try { awAutoLinkAssets(); } catch (_) {}
      });
    }, 3000);
  }
  function awAssetPollStop() {
    if (AW.assetTimer) clearInterval(AW.assetTimer);
    AW.assetTimer = null;
  }

  /* ---------------- 资产卡片排版 ----------------
     卡片固定 560×400。以前按 380 的列距摆，卡片本来就比列距宽，出来必然互相压着，
     用户看到的就是「堆在一起、还分不清哪张是哪类」。
     这里改成按类分块：一块一类，块上挂类别标题，块内等距，块与块之间留走廊。 */
  const AW_LAY = { cardW: 560, cardH: 400, colGap: 60, rowGap: 60, cols: 3, pad: 40, blockGap: 160 };
  const AW_AUTO_FRAME = /^(角色|群演|场景|道具|其他资产) · \d+$/;

  /* 卡片属于哪一类：优先看节点记的 assetType，其次从规范名里读前缀 */
  function awKindOf(n) {
    const t = String((n && n.assetType) || '').trim();
    if (t) return t;
    const m = String((n && (n.assetLabel || n.name)) || '').match(/^(角色|群演|场景|道具)[_\-]/);
    return m ? m[1] : '';
  }

  /* 画布上所有资产卡（不含自动生成的类别框） */
  function awAssetCards() {
    return state.nodes.filter(n => n.type !== 'frame' && awKindOf(n));
  }

  /* 没出成、等着重来的资产：队列里 failed 的 + 卡片上红了字的。
     两种失败来源不同 —— 派给 WorkBuddy 的记在队列里，本地出图失败只记在卡片上，
     界面上得合成一份，不然「重试」会漏掉一半。 */
  function awFailedCards() {
    const out = [], seen = new Set();
    (AW.jobs || []).forEach(j => {
      if (j.b !== boardId || j.status !== 'failed') return;
      const n = nodeById(j.node);
      if (!n || seen.has(n.id)) return;
      seen.add(n.id);
      out.push({ id: n.id, label: j.label || n.assetLabel || n.name || '',
                 /* 卡片上的错才是真原因（接口到底说了什么）；队列里那句只是「谁超时了」 */
                 why: String(n.error || j.error || 'WorkBuddy 没出成').trim(),
                 kind: awKindOf(n) });
    });
    state.nodes.forEach(n => {
      if (n.type !== 'genimg' || seen.has(n.id)) return;
      if (!awKindOf(n) || n.status !== 'err') return;
      seen.add(n.id);
      out.push({ id: n.id, label: n.assetLabel || n.name || '',
                 why: String(n.error || '生成失败').trim(), kind: awKindOf(n) });
    });
    return out;
  }

  /* 空位：现有内容的下方，绝不把新卡片盖在别人身上；exclude 里的节点不参与占位 */
  function awFreeOrigin(exclude) {
    const skip = new Set((exclude || []).map(n => n.id));
    const live = state.nodes.filter(n => n.type !== 'frame' && !skip.has(n.id));
    if (!live.length) {
      const c = centerWorld();
      return { x: Math.round(c.x), y: Math.round(c.y) };
    }
    let minX = Infinity, maxY = -Infinity;
    live.forEach(n => {
      minX = Math.min(minX, n.x);
      maxY = Math.max(maxY, n.y + n.h);
    });
    return { x: Math.round(minX), y: Math.round(maxY + 180) };
  }

  /* 清掉上一轮自动排出来的类别框，重排才不至于越叠越多 */
  function awDropFrames() {
    const gone = state.nodes.filter(n => n.type === 'frame' && AW_AUTO_FRAME.test(String(n.text || '')));
    gone.forEach(n => {
      n.el.remove();
      if (n.tag) n.tag.remove();
      dom.delete(n.id);
      state.sel.delete(n.id);
    });
    if (gone.length) state.nodes = state.nodes.filter(n => gone.indexOf(n) < 0);
  }

  /* 按类别摆好一批卡片，返回这次排出来的范围（给 fit 用） */
  function awArrange(cards, opt) {
    const L = AW_LAY;
    const kinds = ['角色', '群演', '场景', '道具'];
    const list = (cards || []).filter(n => n && n.el);
    const groups = [];
    kinds.forEach(t => {
      const g = list.filter(n => awKindOf(n) === t);
      if (g.length) groups.push({ t: t, list: g });
    });
    const rest = list.filter(n => kinds.indexOf(awKindOf(n)) < 0);
    if (rest.length) groups.push({ t: '其他资产', list: rest });
    if (!groups.length) return null;

    const o = (opt && opt.origin) || awFreeOrigin(list);
    const colStep = L.cardW + L.colGap;
    const rowStep = L.cardH + L.rowGap;
    const blockW = (L.cols - 1) * colStep + L.cardW + L.pad * 2;
    let top = o.y;
    let right = o.x;
    groups.forEach(g => {
      const rows = Math.ceil(g.list.length / L.cols);
      const blockH = (rows - 1) * rowStep + L.cardH + L.pad * 2;
      g.list.forEach((n, i) => {
        n.x = Math.round(o.x + L.pad + (i % L.cols) * colStep);
        n.y = Math.round(top + L.pad + Math.floor(i / L.cols) * rowStep);
        n.w = L.cardW;
        n.h = L.cardH;
        n.el.style.left = n.x + 'px';
        n.el.style.top = n.y + 'px';
        n.el.style.width = n.w + 'px';
        n.el.style.height = n.h + 'px';
        if (n.tag) syncTag(n);
      });
      addNode({ type: 'frame', x: o.x, y: top, w: blockW, h: blockH,
                text: g.t + ' · ' + g.list.length }, { silent: true });
      right = Math.max(right, o.x + blockW);
      top += blockH + L.blockGap;
    });
    return { x1: o.x, y1: o.y, x2: right, y2: top - L.blockGap, count: list.length };
  }

  /* 整批重排：画布上所有资产卡一起排，同类永远待在同一个块里 */
  function awRelayoutAll(opt) {
    const cards = awAssetCards();
    if (!cards.length) return null;
    awDropFrames();
    const box = awArrange(cards, { origin: awFreeOrigin(cards) });
    if (box && !(opt && opt.silent)) {
      commit();
      scheduleSave();
      fitToBox(box.x1 - 60, box.y1 - 90, box.x2 + 60, box.y2 + 60);
    }
    return box;
  }

  /* 旧画板补救：把已经存在的图片/视频整体挪进两个不重叠的分区。
     已经是新布局的画板调用它也不会改坏——只是把各自归位。 */
  function arrangeVideoZone(vids, ox, oy) {
    if (!vids.length) return null;
    const CW = 560, CH = 430, GX = 60, GY = 72, COLS = 2;
    const groups = [], gmap = new Map();
    vids.forEach(n => {
      const key = String((n.shot && n.shot.scene) || '未分场');
      if (!gmap.has(key)) { const g = { scene: key, list: [] }; gmap.set(key, g); groups.push(g); }
      gmap.get(key).list.push(n);
    });
    let y = oy, x2 = ox;
    groups.forEach(g => {
      // 不再画组带：场次之间只用间距分隔
      g.list.forEach((n, i) => {
        n.x = ox + (i % COLS) * (CW + GX);
        n.y = y + Math.floor(i / COLS) * (CH + GY);
        n.w = CW; n.h = CH;
        n.el.style.cssText = 'left:' + n.x + 'px;top:' + n.y + 'px;width:' + n.w + 'px;height:' + n.h + 'px';
        if (!n.name) n.name = shotTitle(n.shot || {}, i);
        const gh = $('.gh-name', n.el); if (gh) gh.textContent = n.name;
      });
      y += Math.ceil(g.list.length / COLS) * (CH + GY) - GY + 90;
      x2 = Math.max(x2, ox + (COLS - 1) * (CW + GX) + CW);
    });
    return { x1: ox, y1: oy, x2: x2, y2: y - 90 };
  }

  function autoZoneLayout(opt) {
    const imgs = state.nodes.filter(n => n && n.type === 'genimg');
    const vids = state.nodes.filter(n => n && n.type === 'gen');
    if (!imgs.length && !vids.length) return null;
    const notes = state.nodes.filter(n => n && n.type === 'note' &&
      !String(n.text || '').trim().startsWith('▍'));
    notes.sort((a, b) => String(b.text || '').length - String(a.text || '').length);
    const baseX = notes.length ? Math.round(notes[0].x + notes[0].w + 80) : IMG_X;
    const baseY = notes.length ? Math.round(notes[0].y) : 90;
    awDropFrames();
    const bands = state.nodes.filter(n => n.type === 'note' &&
      String(n.text || '').trim().startsWith('▍'));
    if (bands.length) removeNodes(bands.map(n => n.id));
    imgs.forEach(n => {
      if (!n.name && n.assetLabel) {
        n.name = String(n.assetLabel).replace(/^(角色|群演|场景|道具)[_-]/, '') + '.png';
      }
    });
    const ibox = imgs.length ? awArrange(imgs, { origin: { x: baseX, y: baseY } }) : null;
    const vbox = arrangeVideoZone(vids, videoZoneX(), baseY);
    syncAll(); commit(); scheduleSave();
    const box = {
      x1: baseX, y1: baseY,
      x2: Math.max(ibox ? ibox.x2 : baseX, vbox ? vbox.x2 : baseX),
      y2: Math.max(ibox ? ibox.y2 : baseY, vbox ? vbox.y2 : baseY)
    };
    if (!(opt && opt.silent)) {
      fitToBox(box.x1 - 60, box.y1 - 90, box.x2 + 60, box.y2 + 60);
      toast('已分区：图片在左、视频在右，旧横条已清理');
    }
    return box;
  }

  /* 把视图对准一个世界坐标范围（生成完立刻看到整片排好的卡片） */
  function fitToBox(x1, y1, x2, y2, pad) {
    pad = pad || 100;
    const k = clamp(Math.min((innerWidth - pad * 2) / (x2 - x1 || 1),
                             (innerHeight - pad * 2 - 60) / (y2 - y1 || 1)), 0.08, 1.2);
    view.k = k;
    view.x = (innerWidth - (x2 - x1) * k) / 2 - x1 * k;
    view.y = (innerHeight - (y2 - y1) * k) / 2 - y1 * k + 20;
    applyView();
  }

  /* 只查某一类时把中文标签转成后端认的键；空 = 全查 */
  const KIND_KEY = { '角色': 'roles', '群演': 'extras', '场景': 'scenes', '道具': 'props' };
  async function awRoster(pick) {
    if (AW.busy) return;
    AW.busy = true;
    const kinds = (pick || []).map(x => KIND_KEY[x]).filter(Boolean);
    const scope = kinds.length ? (pick.length === 1 ? '只查「' + pick[0] + '」' : '只查 ' + pick.join('、')) : '全量';
    $('#awNote').textContent = '正在' + scope + '读剧本…（模型要通读一遍，约 30 秒）';
    try {
      const r = await fetch('/api/assets/roster', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ b: boardId, text: AW.script || '', style: '', kinds: kinds })
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || '清点失败');
      AW.roster = d;
      AW.busy = false;
      awRender();
      const c = d.counts || {};
      const who = d.model ? ('用「' + d.model + '」读的') : '本地规则';
      const list = Object.keys(c).filter(k => c[k]).map(k =>
        ({ roles: '角色', extras: '群演', scenes: '场景', props: '道具' })[k] + ' ' + c[k]).join(' · ');
      toast(scope + '清点完成：' + (list || '没读出东西') + '（' + who + '）');
    } catch (e) {
      AW.busy = false;
      awRender();
      toast(String((e && e.message) || e));
    }
  }

  /* 已经派出去、还没出完的卡片。再点一次不会更快，只会重复扣积分 */
  function awGenInFlight() {
    const p = AW.prog || null;
    if (p && p.left > 0) return { left: p.left, total: p.total };
    /* 队列里已经标失败的，就算卡片上的状态还没同步过来，也不能算成「正在生成」 */
    const bad = new Set((AW.jobs || []).filter(j => j.b === boardId && j.status === 'failed')
      .map(j => j.node));
    const cards = awAssetCards().filter(n => !n.src && !bad.has(n.id) &&
      ['waiting', 'running', 'run'].indexOf(String(n.status || '')) >= 0);
    return cards.length ? { left: cards.length, total: cards.length } : null;
  }

  async function awGenMissing() {
    const plan = ((AW.roster && AW.roster.plan) || []).filter(x => !x.exists);
    /* 已经在跑就别再排一次：同一批资产重复提交＝重复扣积分 */
    const flying = awGenInFlight();
    if (flying) {
      const shown = awPopOnce('正在生成，请勿反复提交',
        '还有 ' + flying.left + ' 张在排队 / 出图中，再点不会更快，只会重复扣积分。' +
        '出好会自动贴到卡片上，进度在下面那条里。');
      if (!shown) toast('还在生成中（' + flying.left + ' 张），别重复提交', 2400);
      return;
    }
    if (!plan.length) { toast('清单里没有缺的资产'); return; }
    const eng = awEngine();
    if (eng === 'workbuddy' && AW.wb && AW.wb.settings && !AW.wb.settings.enabled) {
      toast('WorkBuddy 接入是关着的，先去「设置 → WorkBuddy」打开'); return;
    }
    if (AW.busy) return;
    AW.busy = true;
    /* 按钮立刻改成「正在建卡片」，手指还没离开就知道点到了，不会以为自己没点上 */
    const bigBtn = $('#awBody') && $('#awBody').querySelector('[data-aw="genMissing"]');
    if (bigBtn) { bigBtn.disabled = true; bigBtn.textContent = '正在建卡片…'; }
    $('#awNote').textContent = '正在建卡片 ' + plan.length + ' 张…';
    /* 卡片先建出来（不落位），再按类别一次排好：同类挨在一起、卡片不互相压。
       排完把视图对准这一片，人一眼就能看到整整齐齐的一大块，而不是散落一堆。 */
    const made = [];
    plan.forEach(x => {
      made.push(addNode({
        type: 'genimg', x: 0, y: 0,
        prompt: x.prompt, name: x.label + '.png',
        assetLabel: x.label, assetType: x.type,
        ratio: x.ratio, quality: '1K', refs: []
      }, { silent: true }));
    });
    awDropFrames();
    const box = awArrange(awAssetCards(), { origin: awFreeOrigin(awAssetCards()) });
    if (box) fitToBox(box.x1 - 60, box.y1 - 100, box.x2 + 60, box.y2 + 60);
    commit();
    await saveNow();
    try {
      if (eng === 'workbuddy') {
        await wbEnqueue(made);
        made.forEach(n => {
          const p = plan.find(x => x.label === n.assetLabel);
          if (p) { p.queued = true; p.exists = false; }
        });
        commit(); scheduleSave();
        toast('已派单 ' + made.length + ' 张，WorkBuddy 会自动取单出图');
        awLoadAssets();
        awAssetPollStart();
      } else {
        toast('开始生成 ' + made.length + ' 张（本地图片模型）');
        made.forEach(n => { n.imgModel = n.imgModel === 'workbuddy' ? '' : n.imgModel; runGen(n); });
        plan.forEach(x => { x.queued = true; });
      }
      AW.busy = false;
      awRender();
      setTimeout(awLoadAssets, 900);
    } catch (e) {
      AW.busy = false;
      awRender();
      toast(String((e && e.message) || e));
    }
  }

  /* 没出成的重来一次：用画板上现在的提示词，不再新建单、也不重复扣积分 */
  async function awRetryFailed() {
    const fails = awFailedCards();
    if (!fails.length) { toast('没有要重试的资产'); return; }
    if (AW.retrying) { toast('正在重试，稍等一下'); return; }
    const eng = awEngine();
    /* 选了本地模型但本地没有能出图的线路：退回 WorkBuddy，别把活扔进没有出口的地方 */
    const useWb = eng === 'workbuddy' || !AW.imgReady;
    if (useWb && AW.wb && AW.wb.settings && !AW.wb.settings.enabled) {
      toast('WorkBuddy 接入是关着的：去「设置 → WorkBuddy」打开，或在「设置 → 模型 → 图片生成」配一条本地线路');
      return;
    }
    const nodes = fails.map(f => nodeById(f.id)).filter(Boolean);
    if (!nodes.length) { toast('这些卡片已经不在画布上了'); return; }
    AW.retrying = true;
    try {
      const r = await fetch('/api/wb/retry', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ b: boardId, nodes: nodes.map(n => n.id), drop: !useWb })
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.error || '重试失败');
      /* 服务端已经把它们放回排队了（或者本来就在排队）—— 重试复用同一条任务，
         所以连点也不会多花积分，这里只要把卡片改成「等取单」就行 */
      if (!d.count) {
        toast('这些已经在排队 / 出图了，别重复提交');
        awLoadAssets();
        return;
      }
      nodes.forEach(n => {
        n.error = ''; n.warn = '';
        n.status = useWb ? 'waiting' : 'idle';
        if (useWb) { n.imgModel = 'workbuddy'; }
        else if (n.imgModel === 'workbuddy') { n.imgModel = ''; n.wbJob = ''; }
        try { refreshGen(n); } catch (_) {}
      });
      commit();
      await saveNow();
      if (useWb) {
        toast('已重新派单 ' + nodes.length + ' 张，图出来会贴回卡片');
        awAssetPollStart();
      } else {
        toast('用本地图片模型重出 ' + nodes.length + ' 张');
        nodes.forEach(n => runGen(n));
      }
      setTimeout(awLoadAssets, 700);
    } catch (e) {
      toast(String((e && e.message) || e));
    } finally {
      AW.retrying = false;
      awLoadAssets();
    }
  }

  /* 排队等不来就自己出：把还在排的任务撤掉，改用画布里的图片模型直接跑 */
  async function awRunLocal() {
    if (!AW.imgReady) {
      toast('本地还没有能出图的接口 —— 去右上角「接口」里添一条图片线路');
      return;
    }
    const jobs = (AW.jobs || []).filter(j => j.b === boardId && j.status === 'pending');
    const nodes = jobs.map(j => nodeById(j.node)).filter(Boolean);
    if (!nodes.length) { toast('没有还在排队的任务'); return; }
    try {
      await fetch('/api/wb/cancel', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids: jobs.map(j => j.id) })
      });
    } catch (_) {}
    nodes.forEach(n => {
      n.status = 'idle'; n.error = ''; n.wbJob = '';
      if (n.imgModel === 'workbuddy') n.imgModel = '';
      try { refreshGen(n); } catch (_) {}
    });
    commit();
    toast('改用本地图片模型出图：' + nodes.length + ' 张');
    nodes.forEach(n => runGen(n));
    awLoadAssets();
  }

  async function awUploadAssets(files) {
    const imgs = [...(files || [])].filter(f => String(f.type || '').startsWith('image/'));
    if (!imgs.length) { toast('这里只收图片；剧本文件拖到第一步「剧本」'); return; }
    if (AW.busy) return;
    AW.busy = true;
    $('#awNote').textContent = '正在上传 ' + imgs.length + ' 张…';
    try {
      const made = await uploadFiles(imgs, centerWorld());
      const pics = made.filter(m => m.type === 'image');
      if (!pics.length) { AW.busy = false; awRender(); return; }
      pics.forEach(m => { m.assetType = AW.assetKind; });
      commit();
      await saveNow();
      /* 命名的规矩在服务端，传完立刻改成规范名（文件也跟着改） */
      for (const m of pics) {
        try {
          const r = await fetch('/api/assets/rename', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ b: boardId, id: m.id, name: '' })
          });
          const d = await r.json();
          if (r.ok) { m.name = d.name; m.src = d.src || m.src; m.assetLabel = d.label; }
        } catch (_) {}
      }
      commit();
      await saveNow();
      /* 传进来的也按类别摆进对应的块里，别散落在画布中间 */
      awRelayoutAll();
      AW.busy = false;
      toast('已上传 ' + pics.length + ' 张，命名按「' + AW.assetKind + '_名称」改好了');
      awLoadAssets();
    } catch (e) {
      AW.busy = false;
      awRender();
      toast(String((e && e.message) || e));
    }
  }

  /* 从素材库挑图当资产：挑完由服务端复制成规范名，再按类别摆好。
     素材库里同一张图可能被别的画板引用着，所以是「复制一份」而不是把原文件改名。 */
  function awPickFromLib() {
    openLib({
      pick: {
        tip: '只显示图片 · 单击多选，双击直接加入',
        onDone: items => awAddLibAssets(items)
      }
    });
  }

  async function awAddLibAssets(items) {
    const pics = (items || []).filter(x => x && x.type === 'image');
    if (!pics.length) return;
    if (AW.busy) return;
    AW.busy = true;
    $('#awNote').textContent = '正在把 ' + pics.length + ' 张素材加进资产…';
    try {
      const made = pics.map(it => addNode({
        type: 'image', x: 0, y: 0, w: 560, h: 400,
        src: it.url, name: it.name, size: it.size, assetType: AW.assetKind
      }, { silent: true }));
      awDropFrames();
      awArrange(awAssetCards(), { origin: awFreeOrigin(awAssetCards()) });
      commit();
      await saveNow();
      let done = 0;
      for (const m of made) {
        try {
          const r = await fetch('/api/assets/adopt', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ b: boardId, id: m.id })
          });
          const d = await r.json();
          if (r.ok) { m.name = d.name; m.assetLabel = d.label; m.src = d.src || m.src; done++; }
        } catch (_) {}
      }
      commit();
      await saveNow();
      awRelayoutAll();
      AW.busy = false;
      toast('从素材库加入 ' + made.length + ' 张' +
            (done ? '，命名按「' + AW.assetKind + '_名称」改好了' : ''));
      awLoadAssets();
    } catch (e) {
      AW.busy = false;
      awRender();
      toast(String((e && e.message) || e));
    }
  }

  async function awRenameAsset(id, name) {
    try {      const r = await fetch('/api/assets/rename', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ b: boardId, id, name: name || '' })
      });
      const d = await r.json();
      if (!r.ok) { toast(d.error || '改名失败'); awLoadAssets(); return; }
      const n = nodeById(id);
      if (n) {
        n.name = d.name;
        n.assetLabel = d.label;
        if (d.src) n.src = d.src;
        if (n.el) refreshGen(n);
        commit(); scheduleSave();
      }
      toast('已改名：' + d.name);
      awLoadAssets();
    } catch (e) { toast(String((e && e.message) || e)); }
  }

  async function awFixAll() {
    const bad = ((AW.assets && AW.assets.items) || []).filter(x => !x.ok && !x.pending);
    if (!bad.length) return;
    let done = 0;
    for (const x of bad) {
      await awRenameAsset(x.id, x.suggest || '');
      done++;
    }
    toast('改名完成：' + done + ' 张');
    await awLoadAssets();
  }

  /* 生成完把文件名收成规范名（生图落盘会带时间戳，检索时碍事） */
  async function assetNameBack(n) {
    if (!n || !n.assetLabel) return;
    try {
      const r = await fetch('/api/assets/rename', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ b: boardId, id: n.id, name: n.assetLabel })
      });
      const d = await r.json();
      if (r.ok) {
        n.name = d.name;
        if (d.src) n.src = d.src;
        if (n.el) refreshGen(n);
        commit(); scheduleSave();
      }
    } catch (_) {}
  }

  /* 第三步：分镜。资产图先就位，再把剧本拆成镜头；拆完自动把资产图挂到镜头 refs。 */
  function awPaneShots() {
    const shots = awShots();
    const pics = state.nodes.filter(n => isPic(n));
    const linked = shots.filter(s => (s.refs || []).length).length;
    const rows = shots.slice(0, 24).map(s => {
      const no = (s.shot && s.shot.no) || '';
      const refs = (s.refs || []).length;
      return `<div class="aw-li ok"><span class="ic">●</span><span>#${esc(String(no))} ${esc(s.name || '')}
        ${refs ? ('· 已挂 ' + refs + ' 张资产图') : '· 没挂参考图'}</span></div>`;
    }).join('');
    return `<div class="aw-pane">
      <p class="aw-lead">资产图已经就位，现在把剧本拆成分镜。拆完会自动把角色/场景/道具图挂到对应镜头，视频节点才有图可参考。</p>
      <p class="aw-note-line">拆镜模型：<b>${esc(splitModelName() || '默认文本模型')}</b> · 要换模型去第一步「剧本」</p>
      <div class="aw-actions aw-row">
        <button class="aw-big" data-aw="split">拆成镜头并排到画布</button>
        ${(pics.length && shots.length) ? '<button class="aw-chip" data-aw="relink" title="按场次重新挂场景图，再挂角色/道具，最多9张">重新挂资产图</button>' : ''}
      </div>
      <div class="aw-list">
        <div class="aw-li ${shots.length ? 'ok' : 'warn'}"><span class="ic">${shots.length ? '✓' : '○'}</span>
          <span>${shots.length ? ('已有 <b>' + shots.length + '</b> 个镜头，<b>' + linked + '</b> 个挂了参考图') : '还没有镜头，先点上面的「拆成镜头并排到画布」'}</span></div>
        <div class="aw-li ${pics.length ? 'ok' : 'warn'}"><span class="ic">${pics.length ? '✓' : '!'}</span>
          <span>${pics.length ? ('画布上已有 <b>' + pics.length + '</b> 张资产图') : '还没有资产图：可以回上一步生成，镜头也能先拆，只是暂时没有参考图'}</span></div>
        ${rows}
      </div>
    </div>`;
  }

  function awPaneConfirm() {
    const p = AW.plan;
    if (!p) {
      /* 只有真在请求时才说「正在算账」；请求失败/被跳过要给出重算入口，
         不然面板会一直停在「正在算账…」，看不出是卡住了还是没算。 */
      if (AW.busy) return '<div class="aw-pane"><p class="aw-lead">正在算账…</p></div>';
      return `<div class="aw-pane">
        <p class="aw-lead">账还没算出来 —— 可能是队列或接口临时没响应。</p>
        <div class="aw-field"><div class="aw-row">
          <button class="aw-chip on" data-aw="plan">重新算账</button>
        </div></div></div>`;
    }
    const s = p.count || {};
    const bad = (p.issues || []).filter(x => x.level === 'bad').length;
    const t = p.tiers || {};
    const bp = t.byPrio || {};
    /* 分级统计：关键镜多少、过场镜多少，一眼看出资源投在哪 */
    const tierSum = (bp.P0 || 0) + (bp.P1 || 0) + (bp.P2 || 0);
    const tierBox = tierSum ? `
      <div class="aw-field">
        <div class="aw-lab">镜头分级 <em>P0 关键 ${bp.P0 || 0} · P1 常规 ${bp.P1 || 0} · P2 过场 ${bp.P2 || 0}</em></div>
        <div class="aw-list">
          <div class="aw-li ok"><span class="ic">●</span><span>
            <span class="tier-tag p0">P0</span> 关键剧情镜 <b>${bp.P0 || 0}</b> 个 —— 优先跑、走高配线路
            ${t.p0Name ? '（' + esc(t.p0Name) + '）' : ''}，每镜出 <b>${t.candsP0 || 2}</b> 版候选，失败多试几次</span></div>
          <div class="aw-li ok"><span class="ic">●</span><span>
            <span class="tier-tag p1">P1</span> 常规叙事镜 <b>${bp.P1 || 0}</b> 个 —— 默认线路，每镜 1 版</span></div>
          <div class="aw-li ok"><span class="ic">●</span><span>
            <span class="tier-tag p2">P2</span> 过场空镜 <b>${bp.P2 || 0}</b> 个 —— 走省成本线路
            ${t.p2Name ? '（' + esc(t.p2Name) + '）' : ''}，每镜 1 版，默认不质检</span></div>
          <div class="aw-li ${t.chain === 'off' ? 'warn' : 'ok'}"><span class="ic">${t.chain === 'off' ? '!' : '●'}</span><span>
            尾帧衔接：<b>${t.chain === 'off' ? '不接（全部并行，最快）'
              : (t.chain === 'all' ? '全片逐镜衔接' : '同一场次内衔接')}</b>
            ${t.chain === 'off' ? '——镜头之间可能跳画面' : '——上一镜的尾帧自动接下一镜的首帧'}</span></div>
          ${t.extraJobs ? `<div class="aw-li warn"><span class="ic">!</span><span>
            关键镜要多出 <b>${t.extraJobs}</b> 条候选任务，费用和耗时会往上走</span></div>` : ''}
        </div>
      </div>` : '';
    return `<div class="aw-pane">
      <div class="aw-metrics">
        <div class="aw-metric"><div class="k">要跑镜头</div><div class="v">${s.todo || 0}<small>/ ${s.total || 0}</small></div>
          <i>已完成 ${s.done || 0} 镜</i></div>
        <div class="aw-metric"><div class="k">成片时长</div><div class="v">${p.seconds_all || 0}<small>秒</small></div>
          <i>待跑 ${p.seconds || 0} 秒</i></div>
        <div class="aw-metric"><div class="k">预估费用</div><div class="v">${p.token_billed ? '≈¥' : '¥'}${(p.cost_all || 0).toFixed(2)}</div>
          <i>本次待付 ${p.token_billed ? '≈¥' : '¥'}${(p.cost || 0).toFixed(2)}${(p.unknown_price || []).length ? ' · 含未知单价' : ''}${p.token_billed ? ' · Seedance 按 token 计费，仅为参考估价' : ''}</i></div>
        <div class="aw-metric ${(p.estimate || 0) > 1800 ? 'warn' : ''}"><div class="k">预计耗时</div><div class="v">${fmtEst(p.estimate_all || 0)}</div>
          <i>整片估算 · 待跑 ${fmtEst(p.estimate || 0)}</i></div>
      </div>

      <div class="aw-field">
        <div class="aw-lab">托管方式 <em>半夜报错时会不会停下，就看这里</em></div>
        <div class="aw-pick aw-pick-lg">
          <div class="aw-card2 ${AW.mode === 'night' ? 'on' : ''}" data-aw="mode" data-v="night">
            <span class="tg">已选</span>
            <div class="h">${ICO.moon}夜间无人托管</div>
            <div class="d">任何失败都自动重试、跳过、继续下一镜，一直跑到结束。睡前挂上，早上收片。</div>
          </div>
          <div class="aw-card2 ${AW.mode === 'day' ? 'on' : ''}" data-aw="mode" data-v="day">
            <span class="tg">已选</span>
            <div class="h">${ICO.sun}白天辅助托管</div>
            <div class="d">遇到硬错误立刻暂停队列并提示，处理完点「继续」。适合有人在电脑前。</div>
          </div>
        </div>
      </div>

      <div class="aw-list">
        ${(p.issues || []).map(it => `<div class="aw-li ${it.level === 'bad' ? 'bad' : it.level === 'warn' ? 'warn' : 'ok'}">
          <span class="ic">${it.level === 'bad' ? '×' : it.level === 'warn' ? '!' : '●'}</span>
          <span>${esc(it.text)}</span></div>`).join('')}
      </div>

      ${tierBox}

      <div class="aw-field">
        <div class="aw-lab">镜头清单 <em>${s.video || 0} 视频 · ${s.image || 0} 图片</em></div>
        <div class="aw-shots">
          ${(p.shots || []).map(x => `<div class="aw-shot ${x.has ? '' : ''}">
            <span class="no">${x.no}</span>
            <span class="tx">${esc(x.title || '(空)')}</span>
            <span class="du">${x.kind === 'image' ? '图片' : (x.dur + 's')}${x.has ? ' · 已有' : ''}</span>
            ${x.kind === 'video' && x.prio ? `<span class="tier-tag ${x.prio.toLowerCase()}" title="镜头分级">${x.prio}</span>` : ''}
          </div>`).join('') || '<div class="aw-shot"><span class="tx">还没有镜头</span></div>'}
        </div>
      </div>

      <label class="runchk" style="margin-top:2px">
        <input type="checkbox" id="awForce" ${AW.force ? 'checked' : ''}>
        <span>连已有结果一起重跑（默认跳过已生成的镜头）</span>
      </label>

      <div class="aw-li ${AW.mode === 'day' ? 'warn' : 'ok'}" style="background:var(--field)">
        <span class="ic">${AW.mode === 'day' ? '!' : '●'}</span>
        <span>并发 ${p.concurrency || 2} 路 · ${bad ? ('还有 <b>' + bad + '</b> 项必须修掉') : '可以开跑'}</span>
      </div>
    </div>`;
  }

  function awPaneRun() {
    const p = AW.plan || { count: {} };
    const total = Math.max(1, (p.count && p.count.todo) || 1);
    const done = AW.done || 0;
    const pct = Math.min(100, Math.round(done / total * 100));
    return `<div class="aw-pane aw-run">
      <p class="aw-lead">任务已经交给服务端，<b>关掉页面也会继续跑</b>。
        出错的镜头会按托管方式处理，跑完回到画布就能看到结果。</p>
      <div class="aw-runbar"><i style="width:${pct}%"></i></div>
      <div class="aw-metrics" style="grid-template-columns:repeat(3,1fr)">
        <div class="aw-metric"><div class="k">完成</div><div class="v">${done}<small>/ ${total}</small></div></div>
        <div class="aw-metric"><div class="k">运行中</div><div class="v">${AW.running_n || 0}</div></div>
        <div class="aw-metric ${AW.failed ? 'bad' : ''}"><div class="k">失败</div><div class="v">${AW.failed || 0}</div></div>
      </div>
      ${AW.hold ? `<div class="aw-li bad"><span class="ic">×</span><span>队列已暂停：${esc(AW.holdReason || '有镜头失败')}
        <button class="aw-chip" data-aw="resume" style="margin-left:8px;height:24px">继续跑</button></span></div>` : ''}
      <div class="aw-live-log">${AW.logs.length ? AW.logs.slice(-12).map(l =>
        `<div><time>${esc(l.t)}</time><span>${esc(l.m)}</span></div>`).join('') : '<div><span>等待队列接手…</span></div>'}</div>
    </div>`;
  }

  async function awPlan(force) {
    if (AW.busy) return;
    AW.busy = true;
    awRender();
    try {
      const r = await fetch('/api/plan' + boardQuery() + (AW.force ? '&force=1' : ''));
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || '算不出来');
      AW.plan = d;
      if (!AW.ratio) AW.ratio = d.shots[0] ? (d.shots[0].ratio || '') : '';
    } catch (e) {
      AW.plan = null;
      toast(String((e && e.message) || e));
    } finally {
      AW.busy = false;
      awRender();
      if (force) $('#awBody').scrollTop = 0;
    }
  }

  async function awApplyParams() {
    /* 第 3 步选的画幅/模型，落到每个生成节点上 —— 不然只是界面上写着好看 */
    const targets = awShots().filter(n => !n.src);
    if (!targets.length) return 0;
    targets.forEach(n => {
      if (AW.ratio) n.ratio = AW.ratio;
      const imgWant = AW.imageModel || (AW.autoCfg || {}).imageModel || '';
      if (imgWant && n.type === 'genimg') n.imgModel = imgWant;
      if (AW.model && n.type === 'gen') {
        const v = vidSplit(AW.model);       /* 「线路id|模型名」，两样一起落到节点上 */
        n.prov = v.prov; n.model = v.model;
      }
      if (n.el && $('.cbar', n.el)) {
        const sel = $('.cbar select[data-f="ratio"]', n.el);
        if (sel && AW.ratio) sel.value = AW.ratio;
        const sm = $('.cbar select[data-f="model"]', n.el);
        if (sm && AW.model && n.type === 'gen') sm.value = AW.model;
      }
      if (n.el) syncCost(n);
    });
    commit(); scheduleSave();
    return targets.length;
  }

  /* 上传剧本：docx/fdx/rtf 这些前端解不动，交给服务端抽文字再填进剧本框。
     只读文字不存文件 —— 拆完镜正文会写进画布上的文字节点，母版不用留副本。 */
  const AW_SCRIPT_MAX = 16 * 1024 * 1024;
  async function awLoadScriptFile(file) {
    if (!file) return;
    if (AW.busy) { toast('等手上这一步跑完再传'); return; }
    if (file.size > AW_SCRIPT_MAX) { toast('文件超过 16MB，先精简一下再传'); return; }
    AW.busy = true;
    const note = $('#awNote');
    if (note) note.textContent = '正在读「' + file.name + '」…';
    const drop = $('#awDrop');
    if (drop) drop.classList.add('busy');
    try {
      const r = await fetch('/api/script?name=' + encodeURIComponent(file.name), {
        method: 'POST',
        headers: { 'Content-Type': 'application/octet-stream' },
        body: file
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
      AW.script = d.text || '';
      AW.scriptFrom = { name: d.name, fmt: d.fmt, chars: d.chars, beats: d.beats };
      AW.busy = false;
      awRender();
      toast(d.note || ('已读入「' + d.name + '」' + d.chars + ' 字，约 ' + d.beats + ' 镜'));
    } catch (e) {
      AW.busy = false;
      awRender();                       /* 重绘一次，「正在读…」才不会挂在底栏 */
      toast(String((e && e.message) || e));
    }
  }

  /* 一键全自动：后端把拆镜/补资产/排产/开跑一次串完，这里只管发一段剧本 + 选好的配置。
     跑了就不在本面板等结果 —— HUD（后台任务栏）接手盯梢，关掉页面照样跑。 */
  /* 一键全自动进度面板：只渲染后端真实上报的阶段，pct 由完成步数算，不用定时器假进度。 */
  function autoProgHtml(p) {
    p = p || {};
    const pct = Math.max(0, Math.min(100, p.pct || 0));
    const state = p.state || 'running';
    const steps = p.steps || [];
    /* 错误既兼容老的字符串，也读新的 {code,source,message,at} 限流结构 */
    const eobj = (p.error && typeof p.error === 'object') ? p.error : null;
    const emsg = String(eobj ? (eobj.message || eobj.error || '') : (p.error || '')) || '未知原因';
    const rate = state === 'error' && (Number(eobj && eobj.code) === 429 ||
      /429|rate\s*limit|too\s*many\s*requests|速率限制|限流/i.test(emsg));
    const rateSrc = eobj ? String(eobj.source || '第三方线路')
      : (/lk888/i.test(emsg) ? 'api.lk888.ai' : '第三方线路');
    const rateAt = eobj && eobj.at ? String(eobj.at) : '';
    /* job_stat 是唯一真值：没拿到就宁可不显示，绝不前端编造取消计数 */
    const stat = (p.job_stat && typeof p.job_stat === 'object') ? p.job_stat : {};
    const cancelCount = Math.max(0, Number(stat.cancel || 0));
    const runCountOf = cr => Array.isArray(cr.still_running)
      ? cr.still_running.length
      : Math.max(0, Number(cr.still_running_n || cr.still_running || 0));
    const firstOpen = steps.findIndex(s => s.s !== 'done');
    const rows = steps.map((s, i) => {
      let mark, cls = '';
      if (s.s === 'done') { mark = '✓'; cls = 'done'; }
      else if (s.s === 'run') {
        /* 转圈 + 隐藏的 ⟳：形状/符号不只靠颜色传达 */
        mark = '<span class="aw-pg-spin" aria-hidden="true"></span><span class="aw-sr">⟳</span>';
        cls = state === 'cancelled' ? 'cancel' : (state === 'error' ? 'fail' : 'run');
      } else if (state === 'error' && i === firstOpen) { mark = '✕'; cls = 'fail'; }
      else if (state === 'cancelled' && i === firstOpen) { mark = '⊘'; cls = 'cancel'; }
      else mark = String(i + 1);
      const label = cls === 'fail' ? '失败' : (cls === 'cancel' ? '已取消' : (cls === 'run' ? '进行中' : ''));
      const detail = s.d ? `<em>${esc(s.d)}</em>` : '';
      return `<li class="aw-pg-step ${cls}"${label ? ` aria-label="${label}"` : ''}>` +
             `<span class="aw-pg-mark">${mark}</span>` +
             `<span class="aw-pg-name">${esc(s.t || '')}${detail}</span></li>`;
    }).join('');

    /* 服务重启后台账 404：不算新主状态，running 的轻量降级变体。
       不显示 0% 进度条、不标 cancelled/ok，也不提供 run 级取消。 */
    if (p.degraded) {
      return `<div class="aw-autoprog aw-pg-running aw-pg-degraded">
        <div class="aw-pg-head">进度台账已重置</div>
        ${steps.length ? `<ol class="aw-pg-steps">${rows}</ol>` : ''}
        <div class="aw-pg-foot" role="status">
          <span class="aw-pg-hint">服务重启后进度台账清空，已完成画面仍保留在画布 · 右下角任务栏继续跟踪</span>
          <button class="aw-chip on" data-aw="autoqueue">打开队列</button>
          <button class="aw-chip" data-aw="autodismiss">关闭面板</button>
        </div>
      </div>`;
    }

    const head = state === 'error'
      ? (rate
        ? `<div class="aw-pg-head bad" role="alert">✕ 生成线路暂时受限</div>`
        : `<div class="aw-pg-head bad" role="alert">✕ 失败了 · ${esc(emsg)}</div>`)
      : (state === 'cancelled'
        ? `<div class="aw-pg-head stopped" role="status">⊘ 已停止后续生成</div>`
        : (state === 'ok'
          ? `<div class="aw-pg-head good" role="status">✓ 全部就绪，已开跑</div>`
          : `<div class="aw-pg-head">${esc(p.cur || '正在处理…')}` +
            `${(p.detail || cancelCount) ? `<span class="aw-pg-detail">` +
              `${p.detail ? esc(p.detail) : ''}` +
              `${(p.detail && cancelCount) ? ' · ' : ''}` +
              `${cancelCount ? `<span class="aw-pg-cancel-note" title="单项取消只作用于该镜头，不影响整条 run">${cancelCount} 个镜头已取消</span>` : ''}` +
              `</span>` : ''}</div>`));

    let foot;
    if (state === 'running') {
      if (p.cancel_ui === 'sending') {
        foot = `<div class="aw-pg-foot"><button class="aw-chip danger" disabled>正在取消…</button>` +
               `<span class="aw-pg-hint">已发出的请求不会重复提交</span></div>`;
      } else if (p.cancel_ui === 'degraded') {
        foot = `<div class="aw-pg-foot" role="status"><span>取消请求已发出，等待确认…</span>` +
               `<button class="aw-chip" data-aw="autodismiss">关闭面板</button></div>`;
      } else {
        /* detail 是独占槽位，foot 不再重复解释；job 级取消只改 detail */
        foot = `<div class="aw-pg-foot"><button class="aw-chip danger" data-aw="autocancel">✕ 取消任务</button></div>`;
      }
    } else if (state === 'error' && rate) {
      const attempt = Math.max(0, Number(p.retry_attempt || 0));
      const left = Math.max(0, Number(p.retry_left || 0));
      /* 复用既有 autoretry：等待期按钮直接显示「重试 Ns」，accent 描边 */
      const retryTx = attempt >= 3 ? '已重试 3/3'
        : `重试 ${left}s · ${attempt + 1}/3`;
      const cr = p.cancel_result || {};
      const crRun = runCountOf(cr);
      const extra = (cr.cancelled_pending || crRun)
        ? `<p class="aw-pg-meta">另有 ${cr.cancelled_pending || 0} 个待生成已撤销、` +
          `${crRun} 个已提交任务可能仍会完成。</p>` : '';
      foot = `<div class="aw-pg-rate" role="alert">
        <p>第三方生图线路（TT Image 2.6）请求过于频繁，暂时限流。这不是你的账户积分或额度问题，已完成的内容已保留。</p>
        ${extra}
        <details class="aw-pg-detailbox"><summary>错误码 429 · 来自 ${esc(rateSrc)}${rateAt ? ' · 时间 ' + esc(rateAt) : ''}</summary>
          <pre>${esc(emsg)}</pre></details>
        <div class="aw-pg-acts">
          <button class="aw-chip on" data-aw="autoretry" ${attempt >= 3 ? 'disabled' : ''}>${retryTx}</button>
          <button class="aw-chip" data-aw="autoconc">降低并发后重试（2→1）</button>
          <button class="aw-chip" data-aw="autoprov">更换线路</button>
          <button class="aw-chip" data-aw="autocopyerr">复制错误信息</button>
          <button class="aw-chip" data-aw="autodismiss">关闭</button>
        </div>
      </div>`;
    } else if (state === 'error') {
      foot = `<div class="aw-pg-foot"><button class="aw-chip" data-aw="autodismiss">关闭</button>` +
             `<button class="aw-chip on" data-aw="autoretry">重试</button></div>`;
    } else if (state === 'cancelled') {
      const cr = p.cancel_result || {};
      const pendingN = Number(cr.cancelled_pending || 0);
      const runN = runCountOf(cr);
      const detail = (pendingN || runN)
        ? `${pendingN} 个待生成任务已撤销，未提交不产生费用。` +
          (runN ? `${runN} 个已提交任务无法撤回，完成后会出现在画布上（可能仍会计次）。` : '')
        : '';
      foot = `<div class="aw-pg-cancelled-note" role="status">
        <p>已停止后续生成。已完成内容已保留在画布上；第三方已接收的任务可能仍会完成。</p>
        ${detail ? `<p class="aw-pg-meta">${detail}</p>` : ''}
      </div>
      <div class="aw-pg-foot">
        <button class="aw-chip" data-aw="autodismiss">关闭面板</button>
        <button class="aw-chip on" data-aw="autorestart">重新运行</button>
      </div>`;
    } else {
      foot = `<div class="aw-pg-foot"><span>后台队列已接手，可以关掉页面</span>
        <button class="aw-chip" data-aw="autoqueue">打开队列</button>
        <button class="aw-chip" data-aw="autodismiss">关闭面板</button></div>`;
    }
    return `<div class="aw-autoprog aw-pg-${state}">
      ${head}
      <div class="aw-pg-bar"><i style="width:${pct}%"></i><b>${pct}%</b></div>
      <ol class="aw-pg-steps">${rows}</ol>
      ${foot}
    </div>`;
  }

  /* 局部刷新进度面板：只换这一段 DOM，不整页 awRender（避免滚动跳、输入丢）。 */
  function autoRetryClear() {
    if (AW.autoRetry && AW.autoRetry.timer) clearInterval(AW.autoRetry.timer);
    AW.autoRetry = null;
  }

  function autoProgPaint(p) {
    AW.autoProg = p || {};
    const view = Object.assign({}, AW.autoProg);
    if (AW.autoDegraded) view.degraded = true;
    if (AW.cancelSending) view.cancel_ui = 'sending';
    else if (AW.cancelDegraded) view.cancel_ui = 'degraded';
    if (AW.autoRetry && view.state === 'error') {
      view.retry_attempt = Number(AW.autoRetry.attempt || 0);
      view.retry_left = Number(AW.autoRetry.left || 0);
    }
    const host = $('#awAutoProgHost');
    if (host) host.innerHTML = autoProgHtml(view);
    awSyncBar(!!AW.autoRunId, view.state || 'running');
  }

  function autoProgStop() {
    if (AW.autoPollTimer) { clearInterval(AW.autoPollTimer); AW.autoPollTimer = null; }
  }

  /* 关掉进度面板：成功态把托管中/HUD 接回来，取消/失败回到第一步配置。 */
  function awDismissAuto(toConfig) {
    const wasOk = !!(AW.autoProg && AW.autoProg.state === 'ok');
    const wasDegraded = !!AW.autoDegraded;
    autoProgStop();
    autoRetryClear();
    AW.cancelSending = false; AW.cancelDegraded = false; AW.autoDegraded = false;
    AW.autoRunId = null; AW.autoProg = null; AW.busy = false;
    try { localStorage.removeItem(AUTO_RUN_KEY); } catch (_) {}
    if (toConfig) { AW.autoPath = 'auto'; AW.autoOpen = true; awPathSave('auto'); }
    if (wasOk || wasDegraded) {
      AW.running = true; AW.step = 3; AW.startedAt = Date.now();
      AW.plan = AW.plan || {}; AW.plan.count = AW.plan.count || {};
      AW.plan.count.todo = 1; AW.assetTried = false;
      if (!AW.autoHudStarted) { AW.autoHudStarted = true; hudPollStart(); }
    }
    awRender();
  }

  /* 重新运行 = 重新提交；后端 run_auto_jobs 遇到已有 src 的节点自动 skip。 */
  function awRestartAuto() {
    const done = Number((AW.autoProg && (AW.autoProg.completed ||
      (AW.autoProg.result && AW.autoProg.result.completed))) || 0);
    awDismissAuto(false);
    AW.running = false; AW.step = 0; AW.force = false; AW.busy = false;
    if (done) toast('重新运行：已出片的 ' + done + ' 个镜头会自动跳过，不重复扣费');
    awAutoRun();
  }

  function autoProgStart(rid) {
    AW.autoRunId = rid;
    try { localStorage.setItem(AUTO_RUN_KEY, rid); } catch (_) {}
    AW.autoOpen = false;
    AW.cancelSending = false; AW.cancelDegraded = false;
    autoProgStop();
    awRender();                       /* mode-progress 真正替换掉慢路，不是插进去 */
    if (AW.autoDegraded) {            /* 降级态已被用户重新打开：不复活轮询 */
      autoProgPaint(AW.autoProg || { state: 'running', degraded: true });
      return;
    }
    const poll = async () => {
      if (!AW.autoRunId) return;
      let p;
      try {
        const r = await fetch('/api/autorun/progress?run_id=' + encodeURIComponent(AW.autoRunId));
        if (r.status === 404) {         /* 服务重启后台账清空：降级但绝不伪造 cancelled/ok */
          autoProgStop();
          autoRetryClear();
          AW.cancelSending = false; AW.cancelDegraded = false;
          const last = AW.autoProg || {};
          const firstTime = !AW.autoDegraded;
          AW.autoDegraded = true;
          autoProgPaint(Object.assign({}, last, {
            state: 'running', degraded: true, cur: '进度台账已重置',
            detail: '', pct: 0, job_stat: last.job_stat || { cancel: 0 }
          }));
          if (!AW.autoHudStarted) { AW.autoHudStarted = true; hudPollStart(); }
          if (firstTime) toast('服务重启后进度台账清空，已完成画面仍保留在画布 · 右下角任务栏继续跟踪');
          return;
        }
        p = await r.json();
      } catch (_) { return; }          /* 网络抖动，下一轮再拉，别打断 */
      if (!AW.autoRunId) return;
      autoProgPaint(p);
      if (p.state === 'ok' || p.state === 'error' || p.state === 'cancelled') {
        autoProgStop();
        try { localStorage.removeItem(AUTO_RUN_KEY); } catch (_) {}
        AW.busy = false;
        if (p.state === 'ok') {
toast('一键成片已开跑：' + ((p.result && p.result.note) || '后台队列接手'));
          /* 后端刚把镜头/资产建好，页面必须补一次，否则用户看到的还是空画板 */
          boardSyncFromServer().then(n => {
            if (n) toast('画布已补出 ' + n + ' 个节点（镜头与资产图）');
          });
          AW.touched = true;
          AW.plan = AW.plan || {}; AW.plan.count = AW.plan.count || {};
          AW.plan.count.todo = (p.result && p.result.queued) || 1;
          AW.assetTried = false;
          if (!AW.autoHudStarted) { AW.autoHudStarted = true; hudPollStart(); }
          autoRetryClear();
        } else if (p.state === 'cancelled') {
          AW.cancelSending = false; AW.cancelDegraded = false;
          autoRetryClear();
        }
      }
    };
    poll();
    AW.autoPollTimer = setInterval(poll, 1200);
  }

  /* 二次确认：拆镜中无 job 不打断；PENDING 轻确认；RUNNING 强确认。 */
  function awConfirmDialog(title, body, secondary) {
    return new Promise(resolve => {
      const host = document.createElement('div');
      host.className = 'aw-dialog-host';
      host.innerHTML = `<div class="aw-dialog" role="alertdialog" aria-modal="true" aria-labelledby="awDlgTitle">
        <div class="aw-dialog-bd" role="alert">
          <b id="awDlgTitle">${esc(title)}</b>
          <p>${esc(body)}</p>
        </div>
        <div class="aw-dialog-ft">
          <button class="aw-chip" data-r="no">${esc(secondary)}</button>
          <button class="aw-chip primary" data-r="yes">继续生成</button>
        </div>
      </div>`;
      document.body.appendChild(host);
      const done = v => {
        document.removeEventListener('keydown', onKey);
        if (host.parentNode) host.parentNode.removeChild(host);
        resolve(v);
      };
      const onKey = e => { if (e.key === 'Escape') done(false); };
      host.addEventListener('click', e => {
        const b = e.target.closest('[data-r]');
        if (b) done(b.dataset.r === 'yes');
      });
      document.addEventListener('keydown', onKey);
      const primary = host.querySelector('[data-r="yes"]');
      if (primary) primary.focus();
    });
  }

  /* 三处取消入口共用这一个流程；幂等锁防止重复 POST。 */
  async function awCancelFlow() {
    if (!AW.autoRunId || AW.autoDegraded || AW.cancelSending) return;
    const rid = AW.autoRunId;
    let p = AW.autoProg;
    try {
      const r = await fetch('/api/autorun/progress?run_id=' + encodeURIComponent(rid));
      if (r.ok) p = await r.json();
    } catch (_) {}
    if (AW.autoRunId !== rid) return;
    autoProgPaint(p || {});
    const pending = Number((p && p.pending) || 0);
    const running = Number((p && p.running) || 0);
    if (pending || running) {
      const keep = running
        ? await awConfirmDialog('已有 ' + running + ' 个画面正在生成',
            '第三方已接收的任务无法撤回，会继续跑完并照常扣次；取消只会停止后续镜头派发。确定继续？',
            '仍要取消')
        : await awConfirmDialog('停止这次全自动生成？',
            '已排产 ' + pending + ' 个镜头。取消后未提交的任务将不再生成；已提交的任务会继续跑完。',
            '取消任务');
      if (!keep) return;              /* 主按钮「继续生成」= 什么都不做 */
    }
    AW.cancelSending = true; AW.cancelDegraded = false;
    autoProgPaint(AW.autoProg || { state: 'running' });
    let res;
    try {
      const r = await fetch('/api/autorun/cancel', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ run_id: rid, reason: '用户在进度面板取消' })
      });
      res = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(res.error || '取消请求失败');
    } catch (e) {
      AW.cancelSending = false;
      autoProgPaint(AW.autoProg || {});
      toast(String((e && e.message) || e));
      return;
    }
    AW.cancelSending = false;
    autoProgPaint(Object.assign({}, AW.autoProg || {}, { state: 'cancelled', cancel_result: res }));
    /* 立刻合一次队列 + 刷 HUD，不等 3s 常规轮询，保证 2s 内右下角同步 */
    loadJobs().then(() => hudTick()).catch(() => {});
    setTimeout(() => {
      if (AW.autoRunId === rid && !(AW.autoProg && AW.autoProg.state === 'cancelled')) {
        AW.cancelDegraded = true;
        autoProgPaint(AW.autoProg || {});
      }
    }, 2000);
    const pend = Number(res.cancelled_pending || 0);
    const run = Number(res.still_running_n ||
      (Array.isArray(res.still_running) ? res.still_running.length : res.still_running) || 0);
    if (pend) toast(pend + ' 个待生成任务已撤销，未提交不产生费用');
    if (run) toast(run + ' 个已提交任务无法撤回，完成后会出现在画布上（可能仍会计次）');
    if (!pend && !run) toast('已停止后续生成，画布上已完成的内容都保留着');
  }

  /* 限流退避：5 / 10 / 20 秒，最多 3 次；每次都重新提交，跳过已出片镜头。 */
  function autoRetryStart(kind) {
    if (!AW.autoProg || AW.autoProg.state !== 'error') return;
    if (!AW.autoRetry) AW.autoRetry = { attempt: 0, left: 5, timer: null, concurrency: 0 };
    if (AW.autoRetry.attempt >= 3) return;
    if (kind === 'conc') AW.autoRetry.concurrency = 1;
    if (AW.autoRetry.timer) clearInterval(AW.autoRetry.timer);
    const delays = [5, 10, 20];
    const tick = () => {
      if (!AW.autoRetry) return;
      AW.autoRetry.left--;
      autoProgPaint(AW.autoProg);
      if (AW.autoRetry.left > 0) return;
      clearInterval(AW.autoRetry.timer);
      const next = Number(AW.autoRetry.attempt || 0) + 1;
      const conc = AW.autoRetry.concurrency;
      AW.autoRetry = { attempt: next, left: delays[Math.min(next, 2)],
                       timer: null, concurrency: conc };
      AW.autoRunId = null; AW.autoProg = null; AW.busy = false;
      try { localStorage.removeItem(AUTO_RUN_KEY); } catch (_) {}
      awAutoRun({ concurrency: conc, silent: true });
    };
    AW.autoRetry.timer = setInterval(tick, 1000);
    autoProgPaint(AW.autoProg);
    toast('已安排 ' + AW.autoRetry.left + ' 秒后自动重试（退避 5/10/20，最多 3 次）');
  }

  async function awAutoRun(opts) {
    opts = opts || {};
    const txt = (AW.script || '').trim();
    if (!txt) { toast('先写剧本，再一键成片'); return; }
    if (AW.busy) return;
    /* 参数步改过的模型/画幅优先：两处配置合流成一份，别各存各的 */
    const cfg = Object.assign({}, autoLoadCfg(), AW.autoCfg || {});
    if (AW.ratio) cfg.ratio = AW.ratio;
    if (AW.model) cfg.videoModel = AW.model;
    if (AW.imageModel) cfg.imageModel = AW.imageModel;
    autoSaveCfg(cfg);
    AW.busy = true;
    awRender();
    try {
      const r = await fetch('/api/autorun', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          b: boardId, script: txt, ratio: cfg.ratio || '16:9',
          imageModel: (cfg.imageModel === 'workbuddy') ? '' : (cfg.imageModel || ''),
          videoModel: cfg.videoModel || '',
          splitModelId: splitModelId(),
          mode: AW.mode || 'night', force: !!AW.force,
          concurrency: Number(opts.concurrency || 0)
        })
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || '一键成片提交失败');
      if (opts.concurrency) toast('已按 1 路并发重试，降低第三方限流风险');
      autoProgStart(d.run_id);         /* 立即切到进度面板并开始轮询真实进度 */
    } catch (e) {
      toast(String((e && e.message) || e));
      AW.busy = false;
      awRender();
    }
  }

  async function awSplit() {
    const txt = (AW.script || '').trim();
    if (!txt) { toast('先写点剧本，再拆镜头'); return; }
    if (AW.busy) return;
    AW.busy = true;
    const mname = (splitModelName() || '文本模型');
    const t0 = Date.now();
    const tick = setInterval(() => {
      const el = $('#awNote');
      if (el) el.textContent = '「' + mname + '」正在拆镜，已等待 ' + Math.round((Date.now() - t0) / 1000) + ' 秒（模型较慢，通常 1-4 分钟）…';
    }, 1000);
    $('#awNote').textContent = '「' + mname + '」正在拆镜（这步最慢，请稍候）…';
    try {
      const r = await fetch('/api/split', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: txt, model_id: splitModelId() })
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || '拆分失败');
      const shots = d.shots || [];
      if (!shots.length) throw new Error('没拆出镜头：检查第一步的「拆镜文本模型」是否连通，或剧本太短');
      /* 明确告诉用户这次用哪条模型拆的；退回本地规则要警告，避免"以为用了模型其实没用" */
const mu = d.model_used || {};
      /* 哪几块模型没拆成、为什么，必须让人看见：以前只在 note 里写一句「N 块失败」， */
      /* 用户根本不知道是超时还是 JSON 坏了，也不知道自己拿到的是本地规则的产物。 */
      const fd = Array.isArray(d.failed_detail) ? d.failed_detail : [];
      const fdTxt = fd.length
        ? ('；第' + fd.map(x => x.block).join('、') + '块模型失败（'
           + String((fd[0] && fd[0].why) || '').slice(0, 40) + '）已用本地补')
        : '';
      if (d.fell_back || d.engine === 'rule') {
        toast('拆出 ' + shots.length + ' 镜（模型不可用，已退回本地规则：' + (mu.name || '默认') + '）' + fdTxt);
      } else if (fd.length) {
        toast('用「' + (mu.name || '文本模型') + '」拆出 ' + shots.length + ' 镜' + fdTxt);
      } else {
        toast('用「' + (mu.name || '文本模型') + '」拆出 ' + shots.length + ' 镜');
      }
      const x = Math.round(view.x / view.k) + 60;
      const y = Math.round(view.y / view.k) + 60;
      const note = addNode({ type: 'note', x, y, w: 320, h: 220, text: txt });
      layoutShotCards(note, shots);
      /* 新拆出来的镜头也统一画幅 */
      await awApplyParams();
      /* 资产图已经在画布上的，顺手挂到提到它们的镜头上（大多时候资产还没生成，后面出完图再挂） */
      awAutoLinkAssets();
      AW.touched = true;
      awSaveProfile();
      AW.step = 2;
      awRender();
    } catch (e) {
      toast(String((e && e.message) || e));
      awRender();
    } finally {
      clearInterval(tick);
      AW.busy = false;
    }
  }

  async function awStart() {
    if (AW.busy) return;
    /* 第四步选的执行方式：全自动托管直接交给 /api/autorun，逐步确认走原来的人工链路。
       两条路共用同一份参数，只是「要不要停下来确认」不同。 */
    if (AW.autoPath !== 'manual') { await awAutoRun(); return; }
    const p = AW.plan;
    if (!p || !p.ready) { toast('还有必须修掉的项，看上面的红条'); return; }
    AW.busy = true;
    awRender();
    try {
      await awApplyParams();
      /* 开跑前最后过一遍：漏连的参考图现在补上（资产这会儿才全出完的情况很常见） */
      awAutoLinkAssets();
      const r = await fetch('/api/run', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ board: boardId, force: !!AW.force, mode: AW.mode })
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || '排队失败');
      AW.running = true;
      AW.step = 3;
      AW.startedAt = Date.now();
      AW.done = 0; AW.failed = 0; AW.logs = [];
      AW.touched = true;
      awSaveProfile({ running: true, startedAt: AW.startedAt });
      AW.logs.push({ t: nowT(), m: '已排 ' + (d.queued || 0) + ' 个镜头，预计 ' + fmtEst(d.estimate || 0) });
      if (!d.queued) toast('没有要跑的镜头' + (d.skipped ? '（都已有结果）' : ''));
      /* 确认之后向导就功成身退：活交给服务端，进度看右下角的后台任务栏 */
      awClose();
      hudPollStart();
    } catch (e) {
      toast(String((e && e.message) || e));
    } finally {
      AW.busy = false;
      if (AW.open) awRender();
    }
  }

  const nowT = () => new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' });

  /* 托管中：每 3 秒看一次队列，把「跑起来之后」变成看得见的东西 */
  async function awPoll() {
    if (!AW.running) return;
    try {
      const [r, w] = await Promise.all([
        fetch('/api/jobs' + boardQuery()),
        fetch('/api/wb/jobs' + boardQuery()).then(x => x.json()).catch(() => null)
      ]);
      const d = await r.json();
      if (!r.ok) return;
      const s = d.stats || {};
      const jobs = d.jobs || [];
      AW.done = (s.ok || 0) + (s.fail || 0) + (s.cancel || 0);
      AW.failed = s.fail || 0;
      AW.running_n = s.running || 0;
      AW.pending_n = (s.pending || 0) + (s.queue || 0);
      AW.total_n = (s.total || 0);
      if (w && w.progress) AW.wbProg = w.progress;
      AW.hold = !!d.hold;
      AW.holdReason = d.hold_reason || '';
      const tail = jobs.slice(-14).reverse();
      AW.logs = tail.map(j => ({
        t: j.status === 'RUN' ? '运行' : j.status === 'OK' ? '完成' : j.status === 'FAIL' ? '失败' : '待跑',
        m: (j.title || j.name || j.id) + (j.err ? (' —— ' + String(j.err).slice(0, 60)) : '')
      })).reverse();
      AW.recent = jobs.slice(-8).reverse();
      HUD.stats = s;
      HUD.jobs = AW.recent;
      HUD.wb = (w && w.progress) || null;
      if (AW.open) awRender();
      hudRender();
      if (AW.done >= (AW.plan && AW.plan.count ? AW.plan.count.todo : 1) && !AW.running_n) {
        AW.running = false;
        /* 档案先落盘，再让 HUD 报「跑完了」—— 顺序反了的话，
           界面上说完了、档案里还写着在跑，用户重开又以为没跑完。 */
        await awSaveProfileNow({ running: false });
        if (AW.open) awRender();
        toast(AW.failed ? ('跑完了，' + AW.failed + ' 镜失败，去队列里重试') : '全部跑完了，回画布收片');
        loadJobs();
        awPollStop();
        hudFinish();
        return;
      }
      loadJobs();
    } catch (_) {}
  }
  function awPollStart() {
    hudPollStart();
  }
  function awPollStop() {
    hudPollStop();
  }

  /* ---------------- 后台任务栏（HUD）：第四步确认后向导退场，这里接着盯 ----------------
     右下角常驻：运行 / 排队 / 完成 / 失败（视频队列 + WorkBuddy 图片派单一起算）。
     点开看最近任务，跑完保持 20 秒「跑完了」再自己收起来。 */
  const HUD = { timer: 0, open: false, stats: null, wb: null, jobs: [], doneTm: 0, wasActive: false };

  function hudPollStart() {
    if (HUD.timer) return;
    hudTick();
    HUD.timer = setInterval(hudTick, 3000);
  }
  function hudPollStop() {
    if (HUD.timer) clearInterval(HUD.timer);
    HUD.timer = 0;
  }

  async function hudTick() {
    try {
      if (AW.running) { await awPoll(); return; }   /* 托管中：awPoll 全量更新，HUD 顺带刷 */
      const d = await fetch('/api/jobs' + boardQuery()).then(r => r.json());
      const w = await fetch('/api/wb/jobs' + boardQuery()).then(r => r.json()).catch(() => null);
      HUD.stats = (d && d.stats) || {};
      HUD.jobs = ((d && d.jobs) || []).slice(-8).reverse();
      HUD.wb = (w && w.progress) || null;
      hudRender();
      const st = HUD.stats;
      const active = ((st.running || 0) + (st.pending || 0) + (st.queue || 0)) > 0 ||
        (HUD.wb && HUD.wb.left > 0);
      const warm = HUD.doneTm && (Date.now() - HUD.doneTm < 20000);
      if (!active && !warm) hudPollStop();        /* 没活也没余温：停表，别空转 */
    } catch (_) {}
  }

  function hudFinish() {
    HUD.doneTm = Date.now();
    HUD.wasActive = false;
    hudRender();
  }

  function hudRender() {
    const box = $('#awHud');
    if (!box) return;
    const st = HUD.stats || {};
    const run = st.running || 0;
    const pend = (st.pending || 0) + (st.queue || 0);
    const ok = st.ok || 0, fail = st.fail || 0, total = st.total || 0;
    const wbLeft = (HUD.wb && HUD.wb.left) || 0;
    const active = AW.running || run > 0 || pend > 0 || wbLeft > 0;
    if (HUD.wasActive && !active) { HUD.doneTm = Date.now(); HUD.wasActive = false; }
    if (active) HUD.wasActive = true;
    const warm = HUD.doneTm && (Date.now() - HUD.doneTm < 20000);
    if (!active && !warm) { box.classList.remove('on'); box.innerHTML = ''; return; }
    box.classList.add('on');
    const pct = total ? Math.round(ok / Math.max(1, ok + fail + pend + run) * 100) : 0;
    const bp = (st.byPrio || {});
    const p0n = bp['0'] || 0, p1n = bp['1'] || 0, p2n = bp['2'] || 0;
    const tierPill = (p0n || p1n || p2n)
      ? `<span class="tiers">${p0n ? `<b class="p0">P0 ${p0n}</b>` : ''}${p1n ? `<b class="p1">P1 ${p1n}</b>` : ''}${p2n ? `<b class="p2">P2 ${p2n}</b>` : ''}</span>`
      : '';
    const pill = `<div class="aw-hud-pill" data-hud="toggle" title="点开看明细">
      <i class="aw-hud-dot ${active ? '' : 'done'}"></i>
      <b>后台生成</b>
      ${active
        ? `<span>运行 ${run} · 排队 ${pend}${wbLeft ? ' · 图片 ' + wbLeft : ''}</span>`
        : '<span class="fin">跑完了</span>'}
      ${fail ? `<em class="bad">失败 ${fail}</em>` : ''}
      ${total ? `<span class="pct">${ok}/${total} · ${pct}%</span>` : ''}
      ${tierPill}
      <i class="aw-hud-arw">${HUD.open ? '▾' : '▴'}</i>
    </div>`;
    let panel = '';
    if (HUD.open) {
      const rows = (HUD.jobs || []).map(j =>
        `<div class="aw-hud-row ${j.status === 'FAIL' ? 'bad' : j.status === 'OK' ? 'ok' : ''}">
          <span class="st">${j.status === 'RUN' ? '运行' : j.status === 'OK' ? '完成' : j.status === 'FAIL' ? '失败' : '待跑'}</span>
          <span class="tx">${esc(String(j.title || j.name || j.id || ''))}${j.err ? (' —— ' + esc(String(j.err).slice(0, 40))) : ''}</span>
        </div>`).join('');
      panel = `<div class="aw-hud-panel">
        <div class="aw-hud-hd"><span>最近任务</span><button class="aw-hud-x" data-hud="close" title="收起明细">×</button></div>
        ${rows || '<div class="aw-hud-row"><span class="tx">还没有任务记录</span></div>'}
        <div class="aw-hud-ft">
          <button data-hud="queue">打开队列</button>
          ${AW.running || AW.touched ? '<button data-hud="wiz">打开向导</button>' : ''}
        </div>
      </div>`;
    }
    box.innerHTML = pill + panel;
  }

  if ($('#awHud')) {
    $('#awHud').addEventListener('click', e => {
      const b = e.target.closest('[data-hud]');
      if (!b) return;
      const act = b.dataset.hud;
      if (act === 'toggle') { HUD.open = !HUD.open; hudRender(); }
      else if (act === 'close') { HUD.open = false; hudRender(); }
      else if (act === 'queue') { openRun(); }
      else if (act === 'wiz') { awOpen(); }
    });
  }

  /* 面板里所有点击走一条委托，省得每次重绘都要重新绑 */
  if (awBox) {
    $('#awEntry').onclick = awOpen;
    $('#awClose').onclick = awClose;
    awBox.querySelector('[data-aw="mask"]').onclick = awClose;

    $('#awPrev').onclick = async () => {
      if (AW.autoRunId) {
        if (AW.autoDegraded) { awDismissAuto(false); return; }
        const st = (AW.autoProg && AW.autoProg.state) || 'running';
        if (st === 'running') await awCancelFlow();
        else awDismissAuto(false);
        return;
      }
      if (AW.running) return;
      if (AW.step === 0) { awClose(); return; }
      AW.step--;
      if (AW.step < 3) AW.plan = null;
      AW.touched = true;
      awSaveProfile();
      awRender();
    };
    $('#awNext').onclick = async () => {
      if (AW.autoRunId) {
        if (AW.autoDegraded) { openRun(); return; }
        const st = (AW.autoProg && AW.autoProg.state) || 'running';
        if (st === 'ok' || st === 'running') openRun();
        else if (st === 'cancelled') awRestartAuto();
        else if (st === 'error') awDismissAuto(true);
        return;                       /* running 态按钮是禁用，直接忽略误点 */
      }
      if (AW.running) { openRun(); return; }
      if (AW.step === 2 && !awShots().length) {
        toast('先把剧本拆成分镜，再往参数走', 4500);
        return;
      }
      if (AW.step < AW_STEPS.length - 1) {
        AW.step++;
        AW.touched = true;
        awSaveProfile();
        awRender();
        if (AW.step === 3) await awPlan(true);
        return;
      }
      awStart();
    };

    $('#awBody').addEventListener('click', async e => {
      const b = e.target.closest('[data-aw]');
      if (!b) return;
      const act = b.dataset.aw;
      if (act === 'plan') {
        awPlan(true);
      } else if (act === 'fromCanvas') {
        const notes = state.nodes.filter(n => n.type === 'note' && (n.text || '').trim());
        notes.sort((a, b2) => (b2.text || '').length - (a.text || '').length);
        if (!notes[0]) { toast('画布上没有文字节点'); return; }
        AW.script = notes[0].text;
        const ta = $('#awScript');
        if (ta) ta.value = AW.script;
        toast('已取画布上最长的一段文字');
      } else if (act === 'pick') {
        const fi = $('#awFile');
        if (fi) fi.click();
      } else if (act === 'clearFile') {
        AW.scriptFrom = null;
        awRender();
        toast('已移除文件，文字还留在下面的框里');
      } else if (act === 'pickAsset') {
        const af = $('#awAssetFile');
        if (af) af.click();
      } else if (act === 'pickLib') {
        awPickFromLib();
      } else if (act === 'akind') {
        AW.assetKind = b.dataset.v;
        awRender();
      } else if (act === 'rk') {
        /* 补检范围：可以多选，比如只查「场景」和「群演」 */
        const v = b.dataset.v;
        const i = AW.pickKinds.indexOf(v);
        if (i >= 0) AW.pickKinds.splice(i, 1); else AW.pickKinds.push(v);
        awRender();
      } else if (act === 'rcheck') {
        await awRoster(AW.pickKinds.slice());
      } else if (act === 'roster') {
        AW.pickKinds = [];
        await awRoster([]);
      } else if (act === 'genMissing') {
        await awGenMissing();
      } else if (act === 'retryFailed') {
        await awRetryFailed();
      } else if (act === 'runLocal') {
        await awRunLocal();
      } else if (act === 'fixAll') {
        await awFixAll();
      } else if (act === 'relayout') {
        const imgs = state.nodes.filter(n => n && n.type === 'genimg').length;
        const box = autoZoneLayout();
        if (!box) { toast('画布上还没有资产卡或镜头卡'); return; }
        awAutoLinkAssets(true);   // 重排时顺手把场景图补挂回去，旧横条也在 autoZoneLayout 里清掉
        await saveNow();
        toast('已分区：' + imgs + ' 张图片在左、镜头在右；组标和节点都能双击改名');
      } else if (act === 'relink') {
        const n = awAutoLinkAssets(true);
        if (!n) { toast('没有可挂的镜头或资产'); return; }
        await saveNow();
      } else if (act === 'mtestall') {
        /* 三条线路一起探活：互不等待，一遍下来三行状态同时有结果 */
        const btn = document.querySelector('[data-aw="mtestall"]');
        if (btn) { btn.disabled = true; btn.textContent = '测试中…'; }
        const pick = q => { const el = document.querySelector('[data-aw="' + q + '"]'); return el ? el.value : ''; };
        const ac = AW.autoCfg || (AW.autoCfg = autoLoadCfg());
        const runs = [
          { k: 'agent', val: pick('splitmodel') || splitModelId() },
          { k: 'image', val: pick('imgmodel') || AW.imageModel || ac.imageModel || '' },
          { k: 'video', val: pick('vidmodel') || AW.model || ac.videoModel || '' }
        ];
        const out = {};
        await Promise.all(runs.map(async it => {
          if (it.k === 'image' && it.val === 'workbuddy') {
            out[it.k] = { id: 'workbuddy', ok: true, skip: true, msg: 'WorkBuddy 派单，不走 Key' };
            return;
          }
          const id = modelLineFor(it.k, it.val);
          if (!id) { out[it.k] = { id: it.val || '', ok: false, msg: '没找到这条线路（可能已停用或删掉）' }; return; }
          try {
            const r = await fetch('/api/providers', {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ action: 'test', id: id })
            });
            const res = await r.json();
            out[it.k] = { id: id, ok: !!(res && res.ok), msg: (res && res.msg) || '测试完成' };
            if (res && res.state) { applyProviderState(res.state); }
          } catch (e) {
            out[it.k] = { id: id, ok: false, msg: String((e && e.message) || e) };
          }
        }));
        AW.modelTest = out;
        const bad = ['agent', 'image', 'video'].filter(k => out[k] && !out[k].ok && !out[k].skip);
        const nm = { agent: '拆镜', image: '生图', video: '生视频' };
        toast(bad.length ? (bad.map(k => nm[k]).join('、') + ' 没通过，看行尾状态') : '三条线路都连通');
        awRender();
      } else if (act === 'awpath') {
        const was = AW.autoPath;
        awPathSave(b.dataset.v);
        if (AW.autoPath === 'auto' && was !== 'auto') AW.autoOpen = true;
        if (AW.autoPath === 'manual') AW.autoOpen = false;
        awRender();
      } else if (act === 'autocfg' || act === 'autoopen') {
        AW.autoOpen = !AW.autoOpen;
        awRender();
      } else if (act === 'autocfgclose') {
        AW.autoOpen = false;
        awRender();
      } else if (act === 'autoratio') {
        const cfg = AW.autoCfg || (AW.autoCfg = autoLoadCfg());
        cfg.ratio = b.dataset.v;
        autoSaveCfg(cfg);
        awRender();
      } else if (act === 'autorun') {
        await awAutoRun();
      } else if (act === 'autocancel') {
        await awCancelFlow();
      } else if (act === 'autoret') {
        autoRetryStart('auto');
      } else if (act === 'autoconc') {
        autoRetryStart('conc');
      } else if (act === 'autoprov') {
        awDismissAuto(true);
        toast('在快路配置里换个生图模型，或到设置里切换线路');
        const q = $('#awBody .aw-quick');
        if (q && q.scrollIntoView) q.scrollIntoView({ block: 'nearest' });
      } else if (act === 'autocopyerr') {
        const ep = AW.autoProg || {};
        const eo = (ep.error && typeof ep.error === 'object') ? ep.error : null;
        const text = eo ? (eo.message || JSON.stringify(eo)) : String(ep.error || '');
        const fallback = () => {
          const ta = document.createElement('textarea');
          ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
          document.body.appendChild(ta); ta.select();
          try { document.execCommand('copy'); toast('错误信息已复制'); }
          catch (_) { toast('复制失败，请展开详情手动选择'); }
          document.body.removeChild(ta);
        };
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(() => toast('错误信息已复制')).catch(fallback);
        } else fallback();
      } else if (act === 'autorestart') {
        awRestartAuto();
      } else if (act === 'autoqueue') {
        openRun();
      } else if (act === 'autoretry') {
        awDismissAuto(true);
      } else if (act === 'autodismiss') {
        awDismissAuto(false);
      } else if (act === 'split') {
        await awSplit();
      } else if (act === 'ratio') {
        AW.ratio = b.dataset.v;
        const c0 = AW.autoCfg || (AW.autoCfg = autoLoadCfg());
        c0.ratio = AW.ratio;
        autoSaveCfg(c0);
        AW.touched = true;
        awSaveProfile();
        awRender();
      } else if (act === 'model') {
        AW.model = b.dataset.v;
        const c1 = AW.autoCfg || (AW.autoCfg = autoLoadCfg());
        c1.videoModel = AW.model;
        autoSaveCfg(c1);
        AW.touched = true;
        awSaveProfile();
        awRender();
      } else if (act === 'mode') {
        AW.mode = b.dataset.v;
        AW.touched = true;
        awSaveProfile();
        awRender();
      } else if (act === 'awreset') {
        /* 档案是「接着编辑」用的；想从零开始也得给个出口，不然老档案永远缠着 */
        awProfileReset();
        AW.touched = true;
        AW.step = 0; AW.plan = null; AW.script = ''; AW.scriptFrom = null;
        AW.ratio = ''; AW.model = ''; AW.mode = 'night'; AW.force = false;
        AW.roster = null; AW.pickKinds = [];
        awRender();
        toast('已清空档案，从第一步重新开始');
      } else if (act === 'resume') {
        await fetch('/api/jobs', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ action: 'resume' })
        });
        AW.hold = false;
        toast('队列已继续');
        awPoll();
      }
    });
    $('#awBody').addEventListener('change', e => {
      if (e.target.id === 'awForce') {
        AW.force = e.target.checked;
        AW.touched = true;
        awSaveProfile();
      }
      const aid = e.target.dataset && e.target.dataset.asset;
      if (aid) awRenameAsset(aid, e.target.value);
    });

    /* 把文件拖到面板上：只接剧本文件，别的类型提示一句就好，别静默吞掉 */
    const awHasFiles = e => !!(e.dataTransfer && Array.from(e.dataTransfer.types || []).indexOf('Files') >= 0);
    $('#awBody').addEventListener('dragover', e => {
      if (!awHasFiles(e)) return;
      e.preventDefault();
      e.stopPropagation();
      if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
      const z = $('#awDrop');
      if (z && AW.step === 0 && !AW.running) z.classList.add('over');
      const zd = $('#awAssetDrop');
      if (zd && AW.step === 1 && !AW.running) zd.classList.add('over');
    });
    $('#awBody').addEventListener('dragleave', e => {
      const z = $('#awDrop');
      if (z && !z.contains(e.relatedTarget)) z.classList.remove('over');
      const zd = $('#awAssetDrop');
      if (zd && !zd.contains(e.relatedTarget)) zd.classList.remove('over');
    });
    $('#awBody').addEventListener('drop', e => {
      if (!awHasFiles(e)) return;
      e.preventDefault();
      e.stopPropagation();
      const z = $('#awDrop');
      if (z) z.classList.remove('over');
      const zd = $('#awAssetDrop');
      if (zd) zd.classList.remove('over');
      if (AW.running) { toast('队列正在跑，等这一步结束再传'); return; }
      const files = [...((e.dataTransfer && e.dataTransfer.files) || [])];
      if (!files.length) return;
      const step = AW_STEPS[AW.step] && AW_STEPS[AW.step].k;
      const pics = files.filter(f => String(f.type || '').startsWith('image/'));
      if (step === 'assets') {
        if (pics.length) awUploadAssets(pics);
        else toast('这里收资产图；剧本文件拖回第一步「剧本」');
        return;
      }
      if (step !== 'script') { toast('先回到第一步「剧本」或第二步「资产」，再拖文件进来'); return; }
      const f = files[0];
      awLoadScriptFile(f);
    });
  }

  /* ============================================================ 设置 */
  const setDrawer = $('#setDrawer');
  const setScrim = $('#setScrim');
  let setLoaded = false;

  function openDrawer(el, scrim) {
    el.classList.add('on');
    el.setAttribute('aria-hidden', 'false');
    scrim.classList.add('on');
  }
  function closeDrawer(el, scrim) {
    el.classList.remove('on');
    el.setAttribute('aria-hidden', 'true');
    scrim.classList.remove('on');
  }

  function openSet(tab) {
    if (typeof closeDrawer === 'function' && meDrawer && meDrawer.classList.contains('on')) {
      closeDrawer(meDrawer, meScrim);
    }
    openDrawer(setDrawer, setScrim);
    if (tab) pickTab(tab);
    if (!setLoaded) { setLoaded = true; loadProviders(); }
    syncPrefUI();
  }
  const closeSet = () => closeDrawer(setDrawer, setScrim);

  function pickTab(t) {
    $('#setTabs').querySelectorAll('button').forEach(b => b.classList.toggle('on', b.dataset.t === t));
    setDrawer.querySelectorAll('.dpane').forEach(p => p.classList.toggle('on', p.dataset.p === t));
    if (t === 'wb') loadWb();
    if (t === 'tier') { loadTiers(); loadProviders(); }
  }

  /* ---------------- WorkBuddy 接入（生图外包给对话里的智能体） ---------------- */
  let WB = null;

  function wbMsg(text, bad) {
    const m = $('#wbMsg');
    if (!m) return;
    m.textContent = text || '';
    m.className = 'fmsg' + (bad ? ' err' : '');
    if (text) setTimeout(() => { if (m.textContent === text) m.textContent = ''; }, 3200);
  }

  function paintWb() {
    const s = (WB && WB.settings) || {};
    const on = $('#wbOn');
    if (!on) return;
    on.value = s.enabled === false ? '0' : '1';
    $('#wbEngine').value = s.engine || 'workbuddy';
    $('#wbAgent').value = s.agent || '';
    $('#wbLimit').value = String(s.dailyLimit || 0);
    if ($('#wbAuto')) $('#wbAuto').value = s.autoLocal === false ? '0' : '1';
    if ($('#wbAfter')) $('#wbAfter').value = String(s.autoAfter || 45);
    const models = s.models || [];
    const sel = $('#wbModel');
    sel.innerHTML = models.map(m => `<option value="${esc(m.id)}">${esc(m.name || m.id)}</option>`).join('')
      || '<option value="imagegen">WorkBuddy 内置生图</option>';
    sel.value = s.model || (models[0] && models[0].id) || 'imagegen';
    const c = (WB && WB.counts) || {};
    $('#wbQueue').textContent = '队列：排队 ' + (c.pending || 0) + ' · 已交片 ' + (c.done || 0) +
      ' · 失败 ' + (c.failed || 0);
  }

  async function loadWb() {
    try {
      WB = await fetch('/api/wb').then(r => r.json());
      paintWb();
    } catch (_) { wbMsg('读不到 WorkBuddy 配置', true); }
  }

  const wbSaveBtn = $('#wbSave');
  if (wbSaveBtn) wbSaveBtn.onclick = async () => {
    try {
      const r = await fetch('/api/wb', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          enabled: $('#wbOn').value === '1',
          engine: $('#wbEngine').value,
          model: $('#wbModel').value,
          agent: $('#wbAgent').value.trim(),
          dailyLimit: +($('#wbLimit').value || 0),
          autoLocal: ($('#wbAuto') || {}).value !== '0',
          autoAfter: +($('#wbAfter') || {}).value || 45
        })
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
      WB = { settings: d.settings, counts: (WB && WB.counts) || {} };
      paintWb();
      wbMsg('已保存');
      AW.wb = WB;                       /* 资产步里的引擎/开关状态跟着变 */
    } catch (e) { wbMsg(String((e && e.message) || e), true); }
  };
  const wbRefresh = $('#wbRefresh');
  if (wbRefresh) wbRefresh.onclick = loadWb;

  /* ---------------- 镜头分级的调度策略 ---------------- */
  let TIERS = null;

  function tierMsg(text, bad) {
    const m = $('#tierMsg');
    if (!m) return;
    m.textContent = text || '';
    m.className = 'fmsg' + (bad ? ' err' : '');
    if (text) setTimeout(() => { if (m.textContent === text) m.textContent = ''; }, 3200);
  }

  /* 视频线路下拉：给 P0 / P2 各选一条。值是「线路id|模型名」，
     跟节点上的模型下拉一个格式，服务端拆开用。 */
  function tierFillLines(sel, cur) {
    if (!sel) return;
    const opts = ['<option value="">跟随默认线路</option>'];
    (VID_MODELS || []).forEach(m => {
      if (!m.key || m.bad) return;
      opts.push(`<option value="${esc(m.key)}">${esc(m.label)}</option>`);
    });
    sel.innerHTML = opts.join('');
    sel.value = cur || '';
    if (![...sel.options].some(o => o.value === sel.value)) sel.value = '';
  }

  function paintTiers() {
    const t = TIERS || {};
    tierFillLines($('#tierP0'), t.p0);
    tierFillLines($('#tierP2'), t.p2);
    const c = $('#tierCands'); if (c) c.value = String(t.candsP0 || 2);
    const r = $('#tierRetry'); if (r) r.value = String(t.retryP0 || 4);
    const q = $('#tierQaP2'); if (q) q.value = t.qaP2 ? '1' : '0';
    const ch = $('#tierChain'); if (ch) ch.value = t.chain || 'scene';
  }

  async function loadTiers() {
    try {
      TIERS = await fetch('/api/tiers').then(r => r.json());
      paintTiers();
    } catch (_) { tierMsg('读不到分级配置', true); }
  }

  const tierSaveBtn = $('#tierSave');
  if (tierSaveBtn) tierSaveBtn.onclick = async () => {
    try {
      const r = await fetch('/api/tiers', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          p0: $('#tierP0').value,
          p2: $('#tierP2').value,
          candsP0: +($('#tierCands').value || 2),
          retryP0: +($('#tierRetry').value || 4),
          qaP2: $('#tierQaP2').value === '1',
          chain: $('#tierChain').value
        })
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
      TIERS = d;
      paintTiers();
      tierMsg('已保存');
      if (AW.plan) awPlan(true);      /* 账变了（P0 候选数影响费用），重算一遍 */
    } catch (e) { tierMsg(String((e && e.message) || e), true); }
  };

  /* ---------------- 模型：三类（图片 / 视频 / 智能体） ---------------- */
  const PROV = { data: null, sheet: null, msgTimer: 0 };

  function provMsg(text, bad) {
    const m = $('#provMsg');
    if (!m) return;
    m.textContent = text || '';
    m.className = 'fmsg' + (bad ? ' err' : '');
    clearTimeout(PROV.msgTimer);
    if (text) PROV.msgTimer = setTimeout(() => { m.textContent = ''; }, 3400);
  }

  async function provPost(body) {
    const r = await fetch('/api/providers', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
    return j;
  }

  /* 接口状态一变（保存 / 启停 / 设默认 / 删除 / 测试），服务端已经热更新配置；
     这里把同一份新状态推给画布上所有节点和依赖模型列表的面板。
     以前只有整页刷新才会走 syncImgModels / syncVideoModels，所以加了 API
     必须 Ctrl+F5 才看得到——所有保存入口统一走这里，改完立刻生效。 */
  function applyProviderState(d) {
    PROV.data = d || { items: [], kinds: [], defaults: {} };
    syncImgModels(PROV.data.items);          // 图片节点下拉即时更新
    syncVideoModels(PROV.data.items, PROV.data.defaults); // 视频节点下拉即时更新
    renderProviders();                       // 设置面板自己也重画
    /* 其它跟着模型列表走的地方一起刷新，别留下"设置里有了、别处还是旧的" */
    try { if (typeof paintTiers === 'function') paintTiers(); } catch (_) {}
    try {
      if (typeof paintChatModel === 'function') paintChatModel();
      if (typeof paintChatIdentity === 'function') paintChatIdentity();
      const cm = $('#chatMenu');
      if (cm && !cm.hidden && typeof menuModel === 'function') cm.innerHTML = menuModel();
    } catch (_) {}
    try {
      const aw = $('#autoWiz');
      if (aw && aw.classList.contains('on') && typeof awRender === 'function') awRender();
    } catch (_) {}
  }

  async function loadProviders() {
    const box = $('#provGroups');
    if (!box) return;
    try {
      const r = await fetch('/api/providers');
      applyProviderState(await r.json());
      const f = $('#provFile');
      if (f && PROV.data.file) {
        f.textContent = '配置文件：canvas\\data\\providers.json';
        f.title = PROV.data.file;
      }
    } catch {
      box.innerHTML = '<div class="pempty err">读取失败，服务可能没在跑</div>';
    }
  }

  function provDot(it) {
    if (!it.enabled) return 'off';
    const t = it.lastTest || {};
    if (t.ok === true) return 'ok';
    if (t.ok === false) return 'bad';
    return 'idle';
  }

  function renderProviders() {
    const box = $('#provGroups');
    if (!box || !PROV.data) return;
    const d = PROV.data, defs = d.defaults || {};
    box.innerHTML = d.kinds.map(k => {
      const list = (d.items || []).filter(i => i.kind === k.k);
      const rows = list.length ? list.map(it => {
        const isDef = defs[it.kind] === it.id;
        const mask = it.has_key ? esc(it.key_mask) : '<b class="nokey">没填 Key</b>';
        return `
        <div class="pitem${it.enabled ? '' : ' dis'}" data-id="${esc(it.id)}">
          <button class="pdot ${provDot(it)}" data-a="toggle"
            title="${it.enabled ? '已启用，点一下停用' : '已停用，点一下启用'}"></button>
          <div class="pmain" data-a="edit">
            <div class="pname"><span class="pn">${esc(it.name)}</span>${isDef ? '<span class="ptag def">默认</span>' : ''}${it.wired ? '<span class="ptag wire">已接通</span>' : '<span class="ptag wait">待接入</span>'}</div>
            <div class="psub">${esc(it.vendor || it.proto)} · ${esc(it.model || '未填模型')} · ${mask}</div>
            ${(it.lastTest && it.lastTest.msg) ? `<div class="ptest ${it.lastTest.ok ? 'ok' : 'bad'}">${esc(it.lastTest.msg)}</div>` : ''}
          </div>
          <div class="pacts">
            ${isDef ? '' : '<button data-a="default">设为默认</button>'}
            <button data-a="test">测试</button>
            <button data-a="edit">编辑</button>
            <button data-a="del" class="danger">删除</button>
          </div>
        </div>`;
      }).join('') : `<div class="pempty">还没有配置${esc(k.label)}，点右上角「添加」挑一个</div>`;
      return `
      <section class="pgrp" data-kind="${k.k}">
        <header class="pgrp-h">
          <div class="pgrp-tx">
            <div class="pgrp-t">${esc(k.label)}<span class="pcount">${list.length}</span></div>
            <div class="pgrp-hint">${esc(k.hint)}</div>
          </div>
          <button class="padd" data-kind="${k.k}">＋ 添加</button>
        </header>
        <div class="plist">${rows}</div>
      </section>`;
    }).join('');
  }

  function openProvSheet(kind, item) {
    const d = PROV.data;
    if (!d) return;
    const isNew = !item;
    const cur = item || {};
    PROV.sheet = { kind: kind || cur.kind, id: cur.id || '', hasKey: !!cur.has_key };
    let el = $('#provSheet');
    if (!el) {
      el = document.createElement('div');
      el.id = 'provSheet';
      el.className = 'psheet';
      setDrawer.appendChild(el);
    }
    const presets = (d.presets || []).filter(p => p.kind === PROV.sheet.kind);
    el.innerHTML = `
      <div class="psheet-h">
        <b>${isNew ? '添加' : '编辑'}${esc((d.kinds.find(k => k.k === PROV.sheet.kind) || {}).label || '')}</b>
        <button class="x" id="psClose" title="关闭">✕</button>
      </div>
      <div class="psheet-b">
        ${isNew ? `<div class="dsub">从预设开始（点一下自动填好）</div>
        <div class="pchips" id="psPresets">${presets.map(p => `<button data-preset="${esc(p.id)}">${esc(p.name)}</button>`).join('')}</div>` : ''}
        <label class="fld"><span>名称</span><input id="psName" maxlength="40" placeholder="起个好认的名字" value="${esc(cur.name || '')}"></label>
        <label class="fld"><span>协议</span><select id="psProto">${(d.protos || [])
          .filter(p => !p.kinds || !p.kinds.length || p.kinds.includes(PROV.sheet.kind))
          .map(p => `<option value="${esc(p.k)}"${cur.proto === p.k ? ' selected' : ''}>${esc(p.label)}</option>`).join('')}</select></label>
        <label class="fld"><span>接口地址</span><input id="psBase" spellcheck="false" placeholder="https://..." value="${esc(cur.base || '')}"></label>
        <label class="fld"><span>API Key</span><input id="psKey" type="password" spellcheck="false" placeholder="${cur.has_key ? '已保存 ' + esc(cur.key_mask) + '，留空不改' : '粘贴 Key'}"></label>
        ${cur.has_key ? '<label class="chk" style="margin:-2px 0 12px"><input type="checkbox" id="psClearKey"><span>清空已保存的 Key</span></label>' : ''}
        <label class="fld"><span>模型</span><input id="psModel" spellcheck="false" placeholder="模型名" value="${esc(cur.model || '')}"></label>
        <div class="pchips" id="psModels"></div>
        <details class="adv" id="psAdv"${Object.keys(cur.cfg || {}).length ? ' open' : ''}>
          <summary>高级 · 请求映射<span id="psAdvTag">${Object.keys(cur.cfg || {}).length ? '已配置' : '可选'}</span></summary>
          <div class="ahint" id="psHint"></div>
          <textarea id="psCfg" spellcheck="false" placeholder="{}">${esc(Object.keys(cur.cfg || {}).length ? JSON.stringify(cur.cfg, null, 2) : '')}</textarea>
          <div class="arow">
            <button class="ghost" id="psSample">填入示例</button>
            <button class="ghost" id="psClear">清空</button>
            <span class="fmsg" id="psCfgMsg"></span>
          </div>
        </details>
        <label class="chk" style="margin-top:12px"><input type="checkbox" id="psOn"${cur.enabled === false ? '' : ' checked'}><span>启用这一条</span></label>
        <div class="frow" style="margin-top:14px">
          <button id="psSave" class="primary">保存</button>
          <button id="psTest" class="ghost">保存并测试</button>
          <button id="psCancel" class="ghost">取消</button>
          <span class="fmsg" id="psMsg"></span>
        </div>
        <div class="dnote" style="margin-top:12px">Key 存到本机文件，不会发到任何第三方，除了你填的这个模型地址本身。</div>
      </div>`;
    el.classList.add('on');

    const paintModels = () => {
      const box = $('#psModels');
      if (!box) return;
      const p = (d.presets || []).find(x => x.id === el.dataset.preset);
      const list = (cur.models && cur.models.length ? cur.models : ((p && p.models) || [])).slice(0, 8);
      box.innerHTML = list.map(m => `<button data-model="${esc(m)}">${esc(m)}</button>`).join('');
      box.style.display = list.length ? '' : 'none';
    };
    paintModels();

    /* 每个协议需要额外填什么，直接写在面板里 —— 别让人去翻文档 */
    const CFG_HINT = {
      relay: '中转站一般不用填。换线路时只需改上面的接口地址。',
      minimax: '官方要填 GroupId，例如 {"group_id":"1234567"}；不填会在提交时被拒。',
      ark: '方舟一般不用填。模型填模型 ID 或推理接入点 ep-xxx。',
      dashscope: '通义一般不用填。海外区要加 headers 里指定的域名头。',
      kling: '可灵的 AK/SK 写在 Key 栏（access_key:secret_key），也能写在这里：{"access_key":"...","secret_key":"..."}',
      openai: 'OpenAI 兼容一般不用填。也可以在这里加额外请求头。',
      custom: '自定义映射：下面写 submit（怎么发）和 poll（怎么查），路径、字段名、状态词按对方文档填。'
        + '可用占位符：{prompt} {model} {duration} {ratio} {quality} {size} {images} {image} {task_id}。'
        + '生图站要按画幅给尺寸，就加一段 "size_map":{"16:9":"1664x928","1:1":"1328x1328"}，'
        + '表里没有的画幅用 "size_default"。没配尺寸时 size 字段不会发出去。'
    };
    const SAMPLE = {
      submit: {
        method: 'POST',
        path: '/v1/jobs',
        body: {
          model: '{model}',
          prompt: '{prompt}',
          seconds: '{duration}',
          images: '{images}'
        },
        task_id: 'id'
      },
      poll: {
        path: '/v1/jobs/{task_id}',
        status: 'status',
        success: ['succeeded'],
        failure: ['failed'],
        url: ['output.video_url', 'data.url'],
        progress: 'progress'
      }
    };
    const paintHint = () => {
      const k = $('#psProto').value;
      const h = $('#psHint');
      const box = $('#psAdv');
      if (h) h.textContent = CFG_HINT[k] || '';
      if (box) {
        box.classList.toggle('wide', k === 'custom');
        // 选了「自定义映射」就把映射区亮出来：这才是要填的东西，
        // 藏在折叠里等于让人自己猜
        if (k === 'custom') box.open = true;
      }
      const tag = $('#psAdvTag');
      if (tag) tag.textContent = (($('#psCfg').value || '').trim() ? '已配置' : '可选');
    };
    paintHint();
    el.querySelector('#psProto').onchange = paintHint;
    el.querySelector('#psSample').onclick = () => {
      const box = $('#psCfg');
      box.value = JSON.stringify(SAMPLE, null, 2);
      box.dispatchEvent(new Event('input'));      // 让右上角状态跟着变
      const m = $('#psCfgMsg');
      if (m) { m.textContent = '已填入模板，按对方文档改'; m.className = 'fmsg'; }
    };
    el.querySelector('#psClear').onclick = () => {
      $('#psCfg').value = '';
      paintHint();
    };
    el.querySelector('#psCfg').addEventListener('input', () => {
      const tag = $('#psAdvTag');
      if (tag) tag.textContent = (($('#psCfg').value || '').trim() ? '已配置' : '可选');
    });

    el.querySelector('#psClose').onclick = closeProvSheet;
    el.querySelector('#psCancel').onclick = closeProvSheet;
    const pre = el.querySelector('#psPresets');
    if (pre) pre.onclick = e => {
      const b = e.target.closest('[data-preset]');
      if (!b) return;
      const p = (d.presets || []).find(x => x.id === b.dataset.preset);
      if (!p) return;
      el.dataset.preset = p.id;
      $('#psName').value = p.name;
      $('#psProto').value = p.proto;
      $('#psBase').value = p.base;
      $('#psModel').value = (p.models && p.models[0]) || '';
      const cfgBox = $('#psCfg');
      if (cfgBox) {
        cfgBox.value = p.cfg ? JSON.stringify(p.cfg, null, 2) : '';
        const adv = $('#psAdv');
        if (adv && p.cfg) adv.open = true;
        const tag = $('#psAdvTag');
        if (tag) tag.textContent = p.cfg ? '已配置' : '可选';
      }
      paintHint();
      const seld = $('#psPresets');
      if (seld) seld.querySelectorAll('button').forEach(x => x.classList.toggle('on', x === b));
      paintModels();
    };
    el.querySelector('#psModels').onclick = e => {
      const b = e.target.closest('[data-model]');
      if (!b) return;
      $('#psModel').value = b.dataset.model;
      el.querySelectorAll('#psModels button').forEach(x => x.classList.toggle('on', x === b));
    };
    el.querySelector('#psSave').onclick = () => saveProvSheet(false);
    el.querySelector('#psTest').onclick = () => saveProvSheet(true);
  }

  function closeProvSheet() {
    const el = $('#provSheet');
    if (el) el.classList.remove('on');
    PROV.sheet = null;
  }

  async function saveProvSheet(andTest) {
    const st = PROV.sheet;
    if (!st) return;
    const msg = $('#psMsg');
    const setMsg = (t, bad) => { if (msg) { msg.textContent = t; msg.className = 'fmsg' + (bad ? ' err' : ''); } };
    const base = $('#psBase').value.trim();
    if (!/^https?:\/\//i.test(base)) return setMsg('地址要以 http:// 或 https:// 开头', true);
    const item = {
      id: st.id || '',
      kind: st.kind,
      name: $('#psName').value.trim() || '未命名',
      proto: $('#psProto').value,
      base: base,
      model: $('#psModel').value.trim(),
      enabled: $('#psOn').checked
    };
    const cfgRaw = ($('#psCfg').value || '').trim();
    if (cfgRaw) {
      try {
        const parsed = JSON.parse(cfgRaw);
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          return setMsg('高级配置要是一个 JSON 对象（{ }）', true);
        }
        item.cfg = parsed;
      } catch (e) {
        return setMsg('高级配置不是合法 JSON：' + e.message.slice(0, 60), true);
      }
    } else {
      item.cfg = {};
    }
    if (item.proto === 'custom' && (!item.cfg.submit || !item.cfg.submit.path)) {
      return setMsg('自定义模型还得填 submit.path（点「填入示例」能看到格式）', true);
    }
    const key = $('#psKey').value.trim();
    const clr = $('#psClearKey');
    if (clr && clr.checked) item.key = '';
    else if (key) item.key = key;
    const preset = PROV.data.presets.find(p => p.id === ($('#provSheet').dataset.preset || ''));
    if (preset) item.vendor = preset.vendor;
    try {
      setMsg('保存中…');
      applyProviderState(await provPost({ action: 'save', item: item }));
      if (!andTest) {
        closeProvSheet();
        provMsg('已保存');
        return;
      }
      const id = (PROV.data.items.find(i => i.kind === st.kind && i.name === item.name) || {}).id || st.id;
      const res = await provPost({ action: 'test', id: id });
      applyProviderState(res.state || PROV.data);
      if (res.ok) { closeProvSheet(); provMsg(res.msg || '连通'); }
      else setMsg(res.msg || '测试没通过', true);
    } catch (e) {
      setMsg(String(e.message || e), true);
    }
  }

  /* ---------------- 显示：字号 ---------------- */
  function syncPrefUI() {
    const cur = normFs(PREF.fs);
    document.querySelectorAll('#fsSeg button').forEach(b => {
      const lv = FS_LEVELS.find(x => x.k === b.dataset.fs);
      b.classList.toggle('on', !!lv && Math.abs(lv.v - cur) < 0.005);
    });
    const rg = $('#fsRange'), pct = $('#fsPct');
    if (rg) rg.value = String(Math.round(cur * 100));
    if (pct) pct.textContent = Math.round(cur * 100) + '%';
    document.querySelectorAll('.fxcard').forEach(c => c.classList.toggle('on', c.dataset.fx === (PREF.fx || 'e')));
    const sp = $('#fxSpeed');
    if (sp) { sp.value = PREF.speed || 1; $('#fxSpeedVal').textContent = (Number(PREF.speed) || 1).toFixed(1) + '×'; }
    document.querySelectorAll('#fxColors .sw').forEach(b => b.classList.toggle('on', b.dataset.c === (PREF.color || '').toLowerCase()));
    const mo = $('#fxMotion');
    if (mo) mo.checked = PREF.motion !== 0;
    document.querySelectorAll('#qualSeg button').forEach(b => {
      b.classList.toggle('on', b.dataset.q === (PREF.qual || 'auto'));
    });
    const qn = $('#qualNote');
    if (qn) {
      const low = qualLow();
      const auto = (PREF.qual || 'auto') === 'auto';
      qn.classList.toggle('warn', auto && low);
      qn.dataset.mode = low ? 'low' : 'high';
    }
    const cp = $('#fxColorPick');
    if (cp) cp.value = PREF.color || '#5b6bd6';
    try { syncViewMenu(); } catch (_) {}
  }

  function setFs(v) { PREF.fs = normFs(v); savePref(); applyPref(); syncPrefUI(); }
  function setQual(v) { PREF.qual = v; savePref(); applyPref(); syncPrefUI(); }
  function setFx(v) {
    PREF.fx = v;
    /* 用户没手动挑过颜色时，效果自带配色（闪电蓝白 / 藤蔓绿）先入为主 */
    const meta = FX_LIST.find(f => f.k === v);
    if (meta && meta.c && !PREF.colorAuto) PREF.color = meta.c;
    savePref(); applyPref(); syncPrefUI();
  }
  function setFxc(c) { PREF.color = c; PREF.colorAuto = 1; savePref(); applyPref(); syncPrefUI(); }
  function setFxs(v) {
    PREF.speed = Number(v) || 1; savePref(); applyPref();
    $('#fxSpeedVal').textContent = PREF.speed.toFixed(1) + '×';
  }

  /* 特效卡片：每张自带一段迷你动画预览 */
  function buildFxGrid() {
    const d = 'M2,15 C26,15 30,4 60,13 C90,22 96,11 118,13';
    const base = `<path class="pbase" d="${d}"/>`;
    const flow = s => `<path class="pflow" d="${d}" style="${s}"/>`;
    const flow2 = s => `<path class="pflow pflow2" d="${d}" style="${s}"/>`;
    const halo = s => `<path d="${d}" style="stroke-width:9;opacity:.45;filter:blur(3px);${s}"/>`;
    /* 缠绕类卡片：缩略图上也真的把线体、分叉、叶片画出来 */
    const mp = cubicPts({ x: 2, y: 14 }, { x: 40, y: 19 }, { x: 80, y: 9 }, { x: 118, y: 14 }, 60);
    const arc = arcPts(mp, 3.4, 11, 3.4, 0);
    const zapD = toD(arc);
    const arcFill = ribbonD(arc, t => 0.5 + 1.05 * Math.pow(Math.sin(Math.PI * t), 0.45));
    const branchD0 = branchD(arc, 3.4, 11, 3);
    const vine = vinePts(mp, 3.4, 2.6, 0);
    const vineFill = ribbonD(vine, t => Math.max(0.4, (2.0 - 1.4 * t) * Math.pow(Math.sin(Math.PI * t), 0.2)));
    const vineBack = ribbonD(vinePts(mp, 3.4, 2.6, Math.PI),
      t => Math.max(0.3, (1.3 - 1.1 * t) * Math.pow(Math.sin(Math.PI * t), 0.2)));
    const leafMk = vineLeaves(mp, vine, 2.6, 7).map(L =>
      `<path class="pleaf" d="${LEAF_D}" transform="translate(${L.x.toFixed(1)},${L.y.toFixed(1)}) ` +
      `rotate(${L.deg.toFixed(0)}) scale(${(L.s * 0.55).toFixed(2)})"/>`).join('');
    const P = {
      n: () => base + flow('opacity:0'),
      e: () => base + flow('stroke-dasharray:16 24;animation:fxE .9s linear infinite'),
      c: () => base + flow('stroke-dasharray:58 72;animation:fxC 2s linear infinite'),
      h: () => base + flow('stroke-dasharray:3 9;animation:fxH .6s linear infinite')
        + flow2('stroke-dasharray:3 9;opacity:.7;animation:fxH2 .6s linear infinite'),
      s: () => base + flow('stroke-width:3.2;stroke-dasharray:1.5 11;animation:fxS .8s linear infinite'),
      p: () => halo('animation:fxP 1.8s ease-in-out infinite') + base + flow('opacity:.85'),
      u: () => halo('animation:fxUG .6s ease-in-out infinite') + base
        + flow('stroke-dasharray:14 14;animation:fxU 1.2s linear infinite,fxUW .6s ease-in-out infinite'),
      x: () => base + flow('stroke-dasharray:18 18;animation:fxX 1s linear infinite')
        + flow2('stroke-dasharray:18 18;opacity:.7;animation:fxX2 1s linear infinite'),
      b: () => halo('animation:fxB 1.6s ease-in-out infinite') + base
        + flow('animation:fxB 1.6s ease-in-out infinite'),
      g: () => base + flow('opacity:.65')
        + `<path d="${d}" style="stroke-width:10;opacity:.8;filter:blur(3.5px);stroke-dasharray:26 104;animation:fxGm 2.8s linear infinite"/>`,
      l: () => base + `<path d="${arcFill}" style="fill:var(--fxc,#7dd3fc);opacity:.95"/>`
        + `<path d="${branchD0}" style="stroke:var(--fxc,#7dd3fc);stroke-width:.9;opacity:.75"/>`
        + `<path class="pcoil3" d="${zapD}" style="stroke:var(--fxc,#7dd3fc);stroke-width:2.2;stroke-dasharray:7 20;animation:coilFlow .9s linear infinite"/>`,
      v: () => base + `<path d="${vineBack}" style="fill:var(--fxc,#4ade80);opacity:.42"/>`
        + `<path d="${vineFill}" style="fill:var(--fxc,#4ade80)"/>${leafMk}`
        + `<path class="pcoil2" d="${toD(vine)}" style="stroke:#fff;stroke-width:1.1;stroke-dasharray:8 16;animation:coilFlowV 1.6s linear infinite"/>`
    };
    $('#fxGrid').innerHTML = FX_LIST.map(f => `<button class="fxcard" data-fx="${f.k}" title="${esc(f.desc)}">
        <div class="fn">${esc(f.name)}</div>
        <div class="fd">${esc(f.desc)}</div>
        <svg viewBox="0 0 120 26">${(P[f.k] || P.e)()}</svg>
      </button>`).join('');
    $('#fxGrid').querySelectorAll('.fxcard').forEach(c => {
      c.onclick = () => setFx(c.dataset.fx);
    });
  }

  function buildColors() {
    const box = $('#fxColors');
    box.innerHTML = FX_COLORS.map(c =>
      `<button class="sw" data-c="${c}" style="background:${c}" title="${c}"></button>`).join('') +
      `<input type="color" id="fxColorPick" title="自定义颜色">`;
    box.querySelectorAll('.sw').forEach(b => { b.onclick = () => setFxc(b.dataset.c); });
    $('#fxColorPick').oninput = e => setFxc(e.target.value);
  }

  /* ============================================================ 我的 */
  const ME_KEY = 'canvas.me';
  const meDrawer = $('#meDrawer');
  const meScrim = $('#meScrim');
  /* 单机版只留头像：昵称 / 主页 / 简介 / 底色那套资料卡已删 */
  const ME = Object.assign({ avatar: '', color: '#B4EC51' },
    (() => { try { return JSON.parse(localStorage.getItem(ME_KEY) || '{}') || {}; } catch (_) { return {}; } })());
  function saveMe() { try { localStorage.setItem(ME_KEY, JSON.stringify(ME)); } catch (_) {} }

  function paintMe() {
    const letter = '酷';
    const av = $('#avImg');
    if (av) {
      if (ME.avatar) av.innerHTML = `<img src="${ME.avatar}" alt="">`;
      else { av.textContent = letter; av.style.background = ME.color || '#B4EC51'; av.style.color = 'var(--brand-ink)'; }
    }
    const big = $('#meAvatar');
    if (big) {
      big.style.background = ME.avatar ? 'transparent' : (ME.color || '#B4EC51');
      big.innerHTML = ME.avatar
        ? `<img src="${ME.avatar}" alt="">`
        : `<span>${esc(letter)}</span>`;
    }
  }

  function fillMeBoard() {
    const box = $('#meBoard');
    if (!box) return;
    const bid = boardId || '';
    const name = ($('#boardName') && $('#boardName').textContent) || '我的画板';
    box.innerHTML = `<b>${esc(name)}</b><br>${state.nodes.length} 个节点 · ` +
      `${state.edges.length} 条连线 · 画板 ID ${esc(bid || '默认')}`;
  }

  $('#btnMe').onclick = () => {
    paintMe(); fillMeBoard();
    try { if (typeof paintAcc === 'function') paintAcc(); } catch (_) {}
    if (typeof closeSet === 'function') closeSet();   // 两个抽屉不同时开
    openDrawer(meDrawer, meScrim);
  };
  $('#meClose').onclick = () => closeDrawer(meDrawer, meScrim);
  meScrim.onclick = () => closeDrawer(meDrawer, meScrim);

  $('#meAvatar').onclick = () => $('#avatarPicker').click();
  $('#avatarPicker').onchange = e => {
    const f = (e.target.files || [])[0];
    e.target.value = '';
    if (!f) return;
    const img = new Image();
    const url = URL.createObjectURL(f);
    img.onload = () => {
      const S = 128;
      const cv = document.createElement('canvas');
      cv.width = S; cv.height = S;
      const g = cv.getContext('2d');
      const k = Math.max(S / img.width, S / img.height);
      const w = img.width * k, h = img.height * k;
      g.drawImage(img, (S - w) / 2, (S - h) / 2, w, h);
      ME.avatar = cv.toDataURL('image/jpeg', .86);
      URL.revokeObjectURL(url);
      saveMe(); paintMe();
      toast('头像已更新');
    };
    img.onerror = () => { URL.revokeObjectURL(url); toast('这张图打不开'); };
    img.src = url;
  };

  /* ---- 头像悬停：授权剩余时间 ---- */
  const licPop = $('#licPop');
  let licShowTimer = 0, licHideTimer = 0, licSeq = 0;
  function licView(st) {
    const lic = st && st.license;
    if (lic && lic.valid) {
      if (!lic.exp) return { badge: '永久授权', main: '永久有效', sub: (lic.name || '授权') + ' · 没有到期日' };
      const days = Math.max(0, Math.ceil((lic.exp - Date.now() / 1000) / 86400));
      const d = new Date(lic.exp * 1000);
      const when = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') +
        '-' + String(d.getDate()).padStart(2, '0');
      return { badge: days <= 7 ? '即将到期' : '生效中', main: '剩余 ' + days + ' 天',
        sub: (lic.name || '授权') + ' · ' + when + ' 到期' };
    }
    if (lic && !lic.valid) {
      return { badge: '已过期', kind: 'off', main: '授权不可用',
        sub: (lic.problem || '授权已失效') + ' · 找卖家续费' };
    }
    if (st && st.trial_ok) {
      return { badge: '试用中', kind: 'trial',
        main: '剩余 ' + Math.max(0, Number(st.trial.days_left) || 0) + ' 天',
        sub: '试用期结束后需输入邀请码' };
    }
    return { badge: '未激活', kind: 'off', main: '未授权', sub: '输入从卖家购买的邀请码即可使用' };
  }
  async function fillLicPop() {
    const seq = ++licSeq;
    $('#lpBadge').textContent = '—';
    $('#lpBadge').className = 'lp-badge';
    $('#lpMain').textContent = '读取中…';
    $('#lpSub').textContent = '';
    const st = await authState();
    if (seq !== licSeq || !licPop.classList.contains('on')) return;
    const v = licView(st);
    $('#lpBadge').textContent = v.badge;
    $('#lpBadge').className = 'lp-badge' + (v.kind ? ' ' + v.kind : '');
    $('#lpMain').textContent = v.main;
    $('#lpSub').textContent = v.sub;
  }
  function placeLicPop() {
    const btn = $('#btnMe'), r = btn.getBoundingClientRect();
    const w = licPop.offsetWidth, h = licPop.offsetHeight;
    let x = r.right + 12;
    if (x + w > innerWidth - 10) x = r.left - w - 12;
    const y = Math.max(10, Math.min(r.top - 6, innerHeight - h - 10));
    licPop.style.left = Math.round(x) + 'px';
    licPop.style.top = Math.round(y) + 'px';
  }
  function showLicPop() {
    clearTimeout(licHideTimer);
    licPop.classList.add('on');
    placeLicPop();
    fillLicPop();
  }
  function hideLicPop(now) {
    clearTimeout(licShowTimer);
    clearTimeout(licHideTimer);
    if (now) { licSeq++; licPop.classList.remove('on'); return; }
    licHideTimer = setTimeout(() => { licSeq++; licPop.classList.remove('on'); }, 140);
  }
  $('#btnMe').addEventListener('mouseenter', () => {
    clearTimeout(licShowTimer);
    licShowTimer = setTimeout(showLicPop, 130);
  });
  $('#btnMe').addEventListener('mouseleave', () => hideLicPop(false));
  $('#btnMe').addEventListener('click', () => hideLicPop(true));
  licPop.addEventListener('mouseenter', () => clearTimeout(licHideTimer));
  licPop.addEventListener('mouseleave', () => hideLicPop(false));
  window.addEventListener('wheel', () => hideLicPop(true), { passive: true });
  $('#lpHwid').onclick = async () => {
    const st = await authState();
    copyText((st && st.hwid) || '');
  };

  /* ============================================================ AI 对话（右侧抽屉）
     一个 DOM，三种形态：收起 / 停靠右侧 / 弹出为独立窗口（Document PiP）。
     独立窗口是直接把同一个节点搬进 PiP 文档，事件和状态都还在，所以画布那边
     照样能操作，这边对话不中断。 */
  const chatEl = $('#chat');
  const chatBody = $('#chatBody');
  const chatMsgs = $('#chatMsgs');
  const chatWel = $('#chatWel');
  const chatInput = $('#chatInput');
  const chatSend = $('#chatSend');
  const chatCards = $('#chatCards');
  const chatGrip = $('#chatGrip');
  const CHAT_W_KEY = 'canvas.chatw';
  const CHAT = { open: false, busy: false, hist: [], pip: null, home: null, modelId: '',
                 lastModel: '', sid: '', restored: false };
  const ATT = [];            /* 待发送的附件：{name,url,kind,busy} */

  const clampChatW = w => Math.max(320, Math.min(760, Math.min(w, innerWidth - 220)));
  function applyChatW(w) {
    document.documentElement.style.setProperty('--chatw', clampChatW(w) + 'px');
  }
  applyChatW(parseFloat(localStorage.getItem(CHAT_W_KEY)) || 392);

  /* ---- Agent 悬浮球：位置、拖动、开合 ----
     像桌面宠物：拖到哪就待在哪儿，松手不回弹；但只在画板可视区里活动
     （左边不压工具栏、上边不压顶栏、下边不压工具坞、右边不压面板）。
     定位一律写 left/top，不用 transform —— 全局有 button:active 的
     translateY(.5px)，用 transform 定位的话一按下就被顶到原点。 */
  const ballEl = $('#btnAgent');
  const BALL_KEY = 'canvas.agentball';
  const BALL = { x: null, y: null, drag: false, moved: false, ox: 0, oy: 0, sx: 0, sy: 0, guard: 0, ready: false };
  try {
    const saved = JSON.parse(localStorage.getItem(BALL_KEY) || 'null');
    if (saved && Number.isFinite(saved.x) && Number.isFinite(saved.y)) {
      BALL.x = saved.x; BALL.y = saved.y;
    }
  } catch (e) { /* 存坏了就当没拖过 */ }

  const ballSize = () => ballEl.offsetWidth || 84;
  /* 画板可视区的四条边：rail 右沿 / 顶栏下沿 / 工具坞上沿 / 面板左沿 */
  function ballArea() {
    const m = 6, s = ballSize();
    const r = el => (el ? el.getBoundingClientRect() : null);
    const rail = r(document.querySelector('.rail'));
    const topbar = r(document.querySelector('.topbar'));
    const dock = r(document.querySelector('.dock'));
    const left = (rail ? rail.right : 0) + m;
    const top = (topbar ? topbar.bottom : 0) + m;
    const right = innerWidth - m;      /* 面板打开时球已经退场了，不用给它让位 */
    const bottom = (dock ? Math.min(dock.top, innerHeight) : innerHeight) - m;
    return { left, top, right, bottom, s };
  }
  function ballClamp(x, y) {
    const A = ballArea();
    return {
      x: clamp(x, A.left, Math.max(A.left, A.right - A.s)),
      y: clamp(y, A.top, Math.max(A.top, A.bottom - A.s))
    };
  }
  /* 只负责“画”：p 是夹紧后的落点，BALL.x/y 记的是你想要的位子 ——
     面板占位把球挤到左边之后，面板一关它还能回到你原来放的地方 */
  function ballPut(x, y, glide) {
    const p = ballClamp(x, y);
    if (!glide) ballEl.classList.remove('ready');
    ballEl.style.left = Math.round(p.x) + 'px';
    ballEl.style.top = Math.round(p.y) + 'px';
    if (!glide) requestAnimationFrame(() => ballEl.classList.add('ready'));
  }
  /* 默认位：右下角、命令面板上方。没拖过或双击回位都走这里
     —— 放在画布垂直中央会挡住卡片里的参数行，右下角是唯一不会压内容的角落 */
  function ballHome() {
    const A = ballArea();
    return { x: A.right - A.s - 20, y: A.bottom - A.s - 14 };
  }
  function placeBall() {
    if (BALL.drag) return;
    const h = ballHome();
    const x = BALL.x == null ? h.x : BALL.x;
    const y = BALL.y == null ? h.y : BALL.y;
    ballPut(x, y, BALL.ready);          /* 首帧不动，之后才走过渡 */
    BALL.ready = true;
  }

  /* 退场：面板一开，图标缩着淡出；面板关掉再弹回来 ——
     用 display 切换会丢掉重排，动画就断了，所以只切 class + pointer-events。 */
  function ballHide() {
    if (!ballEl) return;
    ballEl.classList.remove('pop');
    ballEl.classList.add('gone');
    ballEl.setAttribute('aria-hidden', 'true');
    ballEl.tabIndex = -1;
    if (tipHost === ballEl) tipHide();
  }
  function ballShow() {
    if (!ballEl) return;
    ballEl.setAttribute('aria-hidden', 'false');
    ballEl.tabIndex = 0;
    if (ballEl.classList.contains('gone')) {
      ballEl.classList.remove('gone');
      ballEl.classList.remove('pop');
      void ballEl.offsetWidth;            /* 强制一次重排，保证动画每次都从头播 */
      ballEl.classList.add('pop');
      setTimeout(() => ballEl.classList.remove('pop'), 560);
    }
    placeBall();
  }

  if (ballEl) {
    ballEl.addEventListener('pointerdown', e => {
      if (e.button !== 0) return;
      e.preventDefault();
      const r = ballEl.getBoundingClientRect();
      BALL.drag = true; BALL.moved = false;
      BALL.sx = e.clientX; BALL.sy = e.clientY;
      BALL.ox = r.left; BALL.oy = r.top;
      ballEl.classList.add('drag');
      try { ballEl.focus({ preventScroll: true }); } catch (err) {}
      try { ballEl.setPointerCapture(e.pointerId); } catch (err) {}
    });
    ballEl.addEventListener('pointermove', e => {
      if (!BALL.drag) return;
      const dx = e.clientX - BALL.sx, dy = e.clientY - BALL.sy;
      if (!BALL.moved && Math.abs(dx) + Math.abs(dy) < 3) return;
      BALL.moved = true;
      const p = ballClamp(BALL.ox + dx, BALL.oy + dy);
      BALL.x = p.x; BALL.y = p.y;
      ballEl.style.left = Math.round(p.x) + 'px';
      ballEl.style.top = Math.round(p.y) + 'px';
    });
    const ballDrop = e => {
      if (!BALL.drag) return;
      BALL.drag = false;
      ballEl.classList.remove('drag');
      try { ballEl.releasePointerCapture(e.pointerId); } catch (err) {}
      if (BALL.moved) {
        /* 刚拖完那一下的 click 要吃掉，但只吃这一下：
           用时间戳而不是布尔量，免得后面程序化的点击也被吞掉 */
        BALL.guard = Date.now() + 160;
        try {
          localStorage.setItem(BALL_KEY, JSON.stringify({
            x: Math.round(BALL.x), y: Math.round(BALL.y)
          }));
        } catch (err) {}
      }
    };
    ballEl.addEventListener('pointerup', ballDrop);
    ballEl.addEventListener('pointercancel', ballDrop);
    ballEl.onclick = () => {
      if (Date.now() < BALL.guard) return;              /* 拖动结束那一下不算点击 */
      chatOpen(!CHAT.open);
    };
    ballEl.ondblclick = () => {                          /* 双击回默认位置 */
      BALL.x = BALL.y = null;
      try { localStorage.removeItem(BALL_KEY); } catch (err) {}
      placeBall();
    };
    ballEl.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); chatOpen(!CHAT.open); }
    });
    addEventListener('resize', placeBall);
    placeBall();
  }

  /* ---- 会看人的眼睛 ----
     鼠标在页面上任何位置移动，眼睛就朝那个方向挪一点（最多 2.6px），
     离得越远越贴边，但不会顶出眼眶；外圈光晕做反向视差，球像是浮着的。
     偶尔眨一下眼，别一直瞪着。 */
  (function eyes() {
    if (!ballEl) return;
    const E = { mx: 0, my: 0, has: false, raf: 0 };
    const MAX = 2.6;
    const setEye = (x, y) => {
      ballEl.style.setProperty('--ex', x.toFixed(3));
      ballEl.style.setProperty('--ey', y.toFixed(3));
      ballEl.style.setProperty('--eye-x', (x * MAX).toFixed(2));
      ballEl.style.setProperty('--eye-y', (y * MAX).toFixed(2));
    };
    function paint() {
      E.raf = 0;
      if (!E.has || !ballEl || ballEl.classList.contains('gone')) return;
      const r = ballEl.getBoundingClientRect();
      if (!r.width) return;
      const dx = E.mx - (r.left + r.width / 2);
      const dy = E.my - (r.top + r.height / 2);
      const d = Math.hypot(dx, dy);
      if (d < 0.6) { setEye(0, 0); return; }
      /* 26px 内跟得快，再远就慢慢贴边，log 收一下不至于一有鼠标就顶满 */
      const k = Math.min(1, Math.log1p(d / 26) / 2.1);
      setEye((dx / d) * k, (dy / d) * k);
    }
    addEventListener('pointermove', e => {
      E.mx = e.clientX; E.my = e.clientY; E.has = true;
      if (!E.raf) E.raf = requestAnimationFrame(paint);
    }, { passive: true });
    addEventListener('mouseout', e => {
      if (e.relatedTarget) return;         /* 移出窗口才回正，内部切换不算 */
      E.has = false;
      setEye(0, 0);
    });
    (function nextBlink() {
      setTimeout(() => {
        if (!ballEl.classList.contains('gone')) {
          ballEl.classList.add('blink');
          setTimeout(() => ballEl.classList.remove('blink'), 200);
        }
        nextBlink();
      }, 2400 + Math.random() * 4200);
    })();
  })();

  function chatOpen(on) {
    CHAT.open = on !== false;
    if (!CHAT.open) menuShut();          /* 面板收起时，挂着的菜单别留在屏幕上 */
    chatEl.classList.toggle('on', CHAT.open);
    chatEl.setAttribute('aria-hidden', CHAT.open ? 'false' : 'true');
    document.body.classList.toggle('chat-on', CHAT.open);
    if (CHAT.open) ballHide(); else ballShow();
    if (CHAT.open) {
      /* 配置是懒加载的：第一次开面板时顺手取一次，取回来再刷模型名 */
      if (!PROV.data) loadProviders().then(() => { paintChatModel(); paintChatIdentity(); }, () => {});
      else { paintChatModel(); paintChatIdentity(); }
      chatRestore();                    /* 上次聊到哪儿，接着来 */
      setTimeout(() => { if (!CHAT.pip) chatInput.focus(); }, 190);
    }
  }

  /* ---- 欢迎卡：两张 tab 各一组。点是真干活：自动读画布上下文 → 调技能接口，
         不是往输入框塞一句模板让用户自己复制粘贴。 ---- */
  const CHAT_PICKS = [
    { act: 'split', ic: '✦', bg: 'linear-gradient(140deg,#242424,#3A3A3A)', t: '把剧本拆成分镜',
      s: '贴一段故事，直接出镜头表', q: '把下面这段剧本拆成分镜，每个镜头给景别、运镜、时长、画面和台词：\n' },
    { act: 'three_view', ic: '◨', bg: 'linear-gradient(140deg,#242424,#3A3A3A)', t: '角色三视图描述',
      s: '正 / 侧 / 背三个角度写一致', q: '写一个角色的三视图提示词，正面、侧面、背面外观要一致，可直接用于文生图。角色设定是：' },
    { act: 'prompt_opt', ic: '▣', bg: 'linear-gradient(140deg,#242424,#3A3A3A)', t: '镜头提示词优化',
      s: '把大白话改成能出片的描述', q: '把下面这句画面描述改成视频模型能用的提示词，补上镜头运动、光线和氛围，80 字内：\n' },
    { act: 'camera', ic: '▶', bg: 'linear-gradient(140deg,#242424,#3A3A3A)', t: '设计运镜节奏',
      s: '给一场戏配一套镜头语言', q: '这场戏用 5 个镜头讲清楚，给我运镜和剪辑节奏建议。剧情是：' },
  ];
  const CHAT_SKILLS = [
    { act: 'dialogue', ic: '✎', bg: 'linear-gradient(140deg,#242424,#3A3A3A)', t: '台词润色',
      s: '让对话更像人说的话', q: '把这段台词改得自然口语一些，保留原意，别太长：\n' },
    { act: 'consistency', ic: '☰', bg: 'linear-gradient(140deg,#242424,#3A3A3A)', t: '一致性检查',
      s: '找前后矛盾的细节', q: '检查这几个镜头的描述有没有前后矛盾（服装、时间、光线、道具）：\n' },
    { act: 'pacing', ic: '◈', bg: 'linear-gradient(140deg,#242424,#3A3A3A)', t: '节奏诊断',
      s: '哪里拖了、哪里太快', q: '诊断这份镜头表的节奏，指出拖沓和信息不足的地方，给出调整建议：\n' },
    { act: 'vertical', ic: '⌗', bg: 'linear-gradient(140deg,#242424,#3A3A3A)', t: '转竖屏 9:16',
      s: '重新安排主体位置', q: '把这份分镜改成 9:16 竖屏版本，说明每个镜头的主体位置和留白：\n' },
  ];

  function paintChatCards(tp) {
    const list = tp === 'skill' ? CHAT_SKILLS : CHAT_PICKS;
    chatCards.innerHTML = list.map((c, i) => `
      <button class="ccard" data-i="${i}" data-tp="${tp}">
        <span class="cic" style="background:${c.bg}"><span style="font-size:15px;line-height:1">${c.ic}</span></span>
        <span class="ccx"><span class="ct">${esc(c.t)}</span><span class="cs">${esc(c.s)}</span></span>
      </button>`).join('');
  }
  paintChatCards('pick');

  $('#chatTabs').onclick = e => {
    const b = e.target.closest('button');
    if (!b) return;
    $('#chatTabs').querySelectorAll('button').forEach(x => x.classList.toggle('on', x === b));
    paintChatCards(b.dataset.tp);
  };

  /* 技能要从画布上"拿货"：选中谁用谁，没选就自动找剧本/镜头/资产，别让用户手抄。 */
  function _skillSel() {
    return [...state.sel].map(id => state.nodes.find(n => n.id === id)).filter(Boolean);
  }
  function _skillSelText() {
    return _skillSel().map(n => String((n.type === 'note' ? n.text : n.prompt) || '').trim())
      .filter(Boolean).join('\n').slice(0, 6000);
  }
  function _skillScript() {
    const sel = _skillSelText();
    if (sel) return sel;
    if (typeof AW !== 'undefined' && AW.script && AW.script.trim()) {
      return String(AW.script).trim().slice(0, 6000);
    }
    const notes = state.nodes.filter(n => n && n.type === 'note' && String(n.text || '').trim())
      .sort((a, b) => String(b.text || '').length - String(a.text || '').length);
    return notes.length ? String(notes[0].text).trim().slice(0, 6000) : '';
  }
  function _skillShots() {
    const gens = state.nodes.filter(n => n && (n.type === 'gen' || n.type === 'video' || n.type === 'clip'));
    const picked = _skillSel().filter(n => gens.includes(n));
    const use = (picked.length ? picked : gens).slice(0, 16);
    const rows = use.map((n, i) => {
      const s = n.shot || {};
      return (i + 1) + '. [' + (s.scene || '-') + '｜' + (s.size || '-') + '｜' +
        String(s.dur || n.duration || '-') + 's] ' + String(s.desc || n.name || '') +
        (s.dialogue ? '　台词：' + s.dialogue : '') + '\n提示词：' + String(n.prompt || '').slice(0, 260);
    });
    return rows.join('\n').slice(0, 6000);
  }
  function _skillTextFor(act) {
    if (act === 'split') return _skillScript();
    if (act === 'camera') return _skillScript();
    if (act === 'prompt_opt') return _skillSelText() || _skillShots();
    if (act === 'three_view') {
      const picked = _skillSelText();
      if (picked) return picked;
      const lines = _skillScript().split('\n').filter(l =>
        /[｜|]/.test(l) || /^(人物|角色)/.test(l) || /^[^：:]{1,8}[：:]/.test(l));
      return lines.slice(0, 20).join('\n');
    }
    if (act === 'dialogue') {
      const shotText = _skillShots();
      return _skillSelText() || (shotText.match(/台词：[^\n]+/g) || []).join('\n') || _skillScript();
    }
    return _skillShots() || _skillSelText() || _skillScript();  // 一致性/节奏/竖屏
  }

  async function runChatSkill(c) {
    if (CHAT.busy) return;
    const text = _skillTextFor(c.act);
    if (!text) {
      chatInput.value = c.q;
      autosize(); chatInput.focus();
      chatInput.selectionStart = chatInput.selectionEnd = chatInput.value.length;
      toast('画布上没找到可处理的内容，已把提示词填好，补上内容再发送');
      return;
    }
    chatAdd('u', '【技能 · ' + c.t + '】\n' + text.slice(0, 260));
    CHAT.hist.push({ role: 'user', content: '【技能 · ' + c.t + '】\n' + text });
    chatTouch();
    CHAT.busy = true; chatSend.disabled = true;
    const hold = chatAdd('a', '');
    hold.querySelector('.bub').innerHTML = '<span class="typing"><i></i><i></i><i></i></span>';
    try {
      const s = beginStream(hold);
      const j = await streamChat('/api/chat/skill/stream', {
        act: c.act, text: text,
        b: (typeof boardId !== 'undefined' ? boardId : ''), model_id: chatModelId() || ''
      }, s.reason, s.chunk);
      const full = j.text || '（这次没给出内容）';
      if (j.streamed) s.text.textContent = full;
      else typeInto(s.text, full);
      CHAT.hist.push({ role: 'assistant', content: full });
      chatTouch();
      if ((j.shots || []).length) {
        /* 拆镜技能真出了镜头：给一个按钮把它摆到画布，别只停在聊天里 */
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'cskill-act';
        btn.textContent = '把这 ' + j.shots.length + ' 镜摆到画布';
        btn.onclick = () => {
          const x = Math.round(view.x / view.k) + 60, y = Math.round(view.y / view.k) + 60;
          const note = addNode({ type: 'note', x, y, w: 320, h: 220, text: text });
          layoutShotCards(note, j.shots);
          awAutoLinkAssets();
          toast(j.shots.length + ' 镜已摆好，按场次分组');
          btn.disabled = true;
        };
        s.bub.appendChild(btn);
      }
    } catch (err) {
      hold.remove();
      chatAdd('a', String(err.message || err), 'err');
    } finally {
      CHAT.busy = false;
      autosize();
      if (!CHAT.pip) chatInput.focus();
    }
  }

  chatCards.onclick = e => {
    const b = e.target.closest('.ccard');
    if (!b) return;
    const list = b.dataset.tp === 'skill' ? CHAT_SKILLS : CHAT_PICKS;
    const c = list[+b.dataset.i];
    if (c) runChatSkill(c);
  };

  /* ---- 消息 ---- */
  function chatAdd(role, text, extra) {
    const el = document.createElement('div');
    el.className = 'cmsg ' + role + (extra ? ' ' + extra : '');
    if (role === 'a') {
      el.innerHTML = '<span class="mav">酷</span><div class="bub"></div>';
      el.querySelector('.bub').textContent = text || '';
    } else {
      el.innerHTML = '<div class="bub"></div>';
      el.querySelector('.bub').textContent = text || '';
    }
    chatMsgs.appendChild(el);
    chatWel.hidden = true;
    chatBody.scrollTop = chatBody.scrollHeight;
    return el;
  }

  /* 逐字吐出来：接口是一次性返回的，动效纯粹为了别让它「啪」地砸出来 */
  function typeInto(bub, text) {
    if (!text) return;
    const step = Math.max(1, Math.ceil(text.length / 300));
    let i = 0;
    const tick = () => {
      i = Math.min(text.length, i + step);
      bub.textContent = text.slice(0, i);
      chatBody.scrollTop = chatBody.scrollHeight;
      if (i < text.length) requestAnimationFrame(tick);
    };
    tick();
  }

  /* ---- 对话历史：存服务端，跟着画板走 --------------------------------
     为什么不放 localStorage：换浏览器、清缓存、用 --app 开新 profile 都会丢，
     而对话本身是创作过程的一部分，应该跟画板一起留在 data/ 下。
     正文落 data/chats/<bid>.json，前端只记「上次打开的是哪条」。 */
  const CHAT_SID_KEY = 'canvas.chatsid';
  let chatSaveTimer = 0;
  let chatSaving = false;

  async function chatStore(op, extra) {
    const r = await fetch('/api/chat/sessions', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign({ op: op, b: boardId || '' }, extra || {}))
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
    return j;
  }

  /* 消息进 hist 后调它：420ms 内的连续改动合并成一次写盘 */
  function chatTouch() {
    clearTimeout(chatSaveTimer);
    chatSaveTimer = setTimeout(chatPersist, 420);
  }

  async function chatPersist() {
    if (!CHAT.hist.length) return;               /* 空对话不建记录，免得列表一堆空壳 */
    if (chatSaving) { chatTouch(); return; }     /* 上一笔还没写完，排下一轮 */
    const sid0 = CHAT.sid;                       /* 记下发起时的会话 */
    const msgs = CHAT.hist;
    chatSaving = true;
    try {
      const j = await chatStore('save', { id: sid0, messages: msgs });
      /* 只在「期间没新建、没切会话」时写回 id：
         新建对话会把 sid 清空，这时要是写回旧 id，点历史列表就会被误判成
         「已经在这条会话里」而什么都不做——历史看着点了没反应。 */
      if (j.ok && j.id && CHAT.sid === sid0) {
        CHAT.sid = j.id;
        try { localStorage.setItem(CHAT_SID_KEY, j.id); } catch (_) {}
      }
    } catch (e) { /* 存不上不打断聊天，下次改动再存 */ }
    finally { chatSaving = false; }
  }

  /* 工具执行记录压成 {name, ok, brief}：历史里能看出它当时到底干了什么 */
  function chatStepsOf(steps) {
    return (steps || []).map(st => {
      const rr = st.result || {};
      let brief = '';
      if (typeof rr.result === 'string') brief = rr.result.replace(/\s+/g, ' ').slice(0, 120);
      else if (rr.error) brief = String(rr.error).slice(0, 120);
      else if (rr.result) brief = JSON.stringify(rr.result).slice(0, 120);
      return { name: st.name || '', ok: !!rr.ok, brief: brief };
    });
  }

  function chatPaintMsg(m) {
    const role = m.role === 'assistant' ? 'a' : 'u';
    const el = chatAdd(role, m.content || '', m.err ? 'err' : '');
    const steps = Array.isArray(m.steps) ? m.steps : null;
    if (role === 'a' && steps && steps.length) {
      const box = document.createElement('div');
      box.className = 'csteps';
      box.innerHTML = steps.map(s =>
        '<div class="cstep"><i class="' + (s.ok ? 'ok' : 'ng') + '">' + (s.ok ? '✓' : '✕') +
        '</i><span>' + esc(s.name || '') + (s.brief ? '：' + esc(s.brief) : '') + '</span></div>'
      ).join('');
      el.querySelector('.bub').appendChild(box);
    }
    return el;
  }

  function chatClearView() {
    chatMsgs.innerHTML = '';
    for (const k of Object.keys(WB_WAIT)) delete WB_WAIT[k];
  }

  function chatRenderSession(sess) {
    chatClearView();
    const msgs = (sess && sess.messages) || [];
    msgs.forEach(m => chatPaintMsg(m));
    chatWel.hidden = msgs.length > 0;
    chatBody.scrollTop = chatBody.scrollHeight;
  }

  function chatTakeSession(sess) {
    CHAT.sid = (sess && sess.id) || '';
    CHAT.hist = ((sess && sess.messages) || []).map(m => {
      const o = { role: m.role, content: m.content || '' };
      if (Array.isArray(m.steps) && m.steps.length) o.steps = m.steps;
      return o;
    });
    try { localStorage.setItem(CHAT_SID_KEY, CHAT.sid); } catch (_) {}
    chatRenderSession(sess);
  }

  async function chatOpenSession(sid) {
    if (!sid) return;
    if (CHAT.busy) { toast('等这条回复完再切'); return; }
    if (sid === CHAT.sid) { chatHistShut(); return; }
    await chatPersist();                  /* 先把当前这条存好再走 */
    try {
      const j = await chatStore('get', { id: sid });
      if (!j.ok) { toast(j.error || '打不开这条对话'); return; }
      chatTakeSession(j.session);
      chatHistShut();
      toast('已切到「' + (j.session.title || '对话') + '」');
    } catch (e) { toast('打开失败：' + (e.message || e)); }
  }

  /* 面板一打开就恢复上次那轮对话（每页只做一次） */
  async function chatRestore() {
    if (CHAT.restored) return;
    CHAT.restored = true;
    try {
      const j = await chatStore('list');
      if (CHAT.hist.length || CHAT.busy) return;   /* 用户已经开聊了，别拿历史盖掉 */
      const rows = j.sessions || [];
      if (!rows.length) return;
      let sid = '';
      try { sid = localStorage.getItem(CHAT_SID_KEY) || ''; } catch (_) {}
      if (!sid || !rows.some(r => r.id === sid)) sid = j.active || rows[0].id;
      const g = await chatStore('get', { id: sid });
      if (g.ok && !CHAT.hist.length && !CHAT.busy) chatTakeSession(g.session);
    } catch (e) { /* 历史读不到就当新对话，不影响用 */ }
  }

  function chatHistShut() {
    const p = $('#chatHistPanel');
    if (p) p.hidden = true;
  }

  async function chatHistPaint() {
    const list = $('#chatHistList');
    if (!list) return;
    list.innerHTML = '<div class="chist-empty">读取中…</div>';
    try {
      const j = await chatStore('list');
      const rows = j.sessions || [];
      if (!rows.length) {
        list.innerHTML = '<div class="chist-empty">还没有历史对话<br>发一句话就会自动存下来</div>';
        return;
      }
      list.innerHTML = rows.map(r => `
        <div class="chrow${r.id === CHAT.sid ? ' cur' : ''}" data-id="${esc(r.id)}">
          <div class="chrow-tx">
            <div class="chrow-t">${esc(r.title || '新对话')}</div>
            <div class="chrow-m">${r.count} 条 · ${fmtDate(r.updated_at)}</div>
          </div>
          <button class="chrow-del" data-del="${esc(r.id)}" title="删除这条对话">×</button>
        </div>`).join('');
    } catch (e) {
      list.innerHTML = '<div class="chist-empty">读取失败：' + esc(e.message || e) + '</div>';
    }
  }

  async function chatHistToggle() {
    const p = $('#chatHistPanel');
    if (!p) return;
    if (!p.hidden) { p.hidden = true; return; }
    p.hidden = false;
    await chatHistPaint();
  }

  /* ---- 流式对话：读后端 SSE 事件流 ------------------------------------
     'r' = 思考链增量，'c' = 正文增量，'done' = 结束（带完整文本与元信息），
     'error' = 生成失败。没有 ReadableStream 的老浏览器退回一次性 JSON。 */
  async function streamChat(path, payload, onReason, onChunk, onTool) {
    const r = await fetch(path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    if (!r.ok) {
      const j = await r.json().catch(() => ({}));
      throw new Error(j.error || ('HTTP ' + r.status));
    }
    if (!r.body || !r.body.getReader) {
      const j = await r.json().catch(() => ({}));
      if (j.text) onChunk(j.text);
      return j;
    }
    const reader = r.body.getReader(), dec = new TextDecoder('utf-8');
    let buf = '', final = null;
    while (true) {
      const { value, done: ended } = await reader.read();
      if (ended) break;
      buf += dec.decode(value, { stream: true }).replace(/\r\n/g, '\n');
      let at;
      while ((at = buf.indexOf('\n\n')) >= 0) {
        const pack = buf.slice(0, at);
        buf = buf.slice(at + 2);
        const line = pack.split('\n').find(x => x.indexOf('data:') === 0);
        if (!line) continue;
        let ev;
        try { ev = JSON.parse(line.slice(5).trim()); } catch (_) { continue; }
        if (ev.t === 'r') onReason(ev.v || '');
        else if (ev.t === 'c') onChunk(ev.v || '');
        else if (ev.t === 'tool') { if (onTool) onTool(ev); }
        else if (ev.t === 'error') throw new Error(ev.error || ev.v || '生成失败');
        else if (ev.t === 'done') final = ev;
      }
    }
    return final || {};
  }

  /* 把转圈气泡改造成流式气泡：思考链折叠区在上、正文 span 在下，
     正文增量只写 .ctext，不会把折叠区一起覆盖掉。 */
  function beginStream(hold) {
    const bub = hold.querySelector('.bub');
    bub.textContent = '';
    const text = document.createElement('span');
    text.className = 'ctext';
    bub.appendChild(text);
    const reason = v => {
      if (!v) return;
      let box = bub.querySelector('.creason');
      if (!box) {
        box = document.createElement('details');
        box.className = 'creason';
        box.innerHTML = '<summary>思考过程</summary><div class="crbody"></div>';
        bub.insertBefore(box, text);
      }
      box.querySelector('.crbody').textContent += v;
      chatBody.scrollTop = chatBody.scrollHeight;
    };
    const chunk = v => {
      if (!v) return;
      text.textContent += v;
      chatBody.scrollTop = chatBody.scrollHeight;
    };
    /* Agent 每调一次画布工具，实时显示一行「工具名：结果」。
       只显示不阻塞正文；最终 done 里还会带完整执行记录。 */
    const tool = ev => {
      const r = ev.result || {};
      const mark = r.ok ? '✓' : (ev.need_confirm ? '⏸' : '✕');
      const row = document.createElement('div');
      row.className = 'ctool';
      let brief = '';
      if (typeof r.result === 'string') brief = r.result.replace(/\s+/g, ' ').slice(0, 110);
      else if (r.error) brief = String(r.error).slice(0, 110);
      else if (r.updated) brief = '改了 ' + r.updated.join('、');
      else if (r.result) brief = JSON.stringify(r.result).replace(/\s+/g, ' ').slice(0, 110);
      if (ev.need_confirm) brief = ev.preview || brief;
      row.textContent = mark + ' ' + (ev.name || '工具') + (brief ? '：' + brief : '');
      bub.insertBefore(row, bub.querySelector('.creason') || text);
      chatBody.scrollTop = chatBody.scrollHeight;
    };
    return { bub, text, reason, chunk, tool };
  }

  function canvasContext() {
    const picked = [...state.sel]
      .map(id => state.nodes.find(n => n.id === id))
      .filter(Boolean).slice(0, 4);
    if (!picked.length) return '';
    return picked.map(n => {
      const body = String((n.type === 'note' ? n.text : n.prompt) || '').trim();
      if (!body) return '';
      return '【画布节点 · ' + (n.type === 'note' ? '文本' : n.type) + '】' + body.slice(0, 900);
    }).filter(Boolean).join('\n\n');
  }

  function autosize() {
    chatInput.style.height = 'auto';
    chatInput.style.height = Math.min(chatInput.scrollHeight, 136) + 'px';
    /* 只有附件、没写字时也能发 */
    const hasAtt = ATT.some(a => a.url && !a.busy);
    chatSend.disabled = (!chatInput.value.trim() && !hasAtt) || CHAT.busy;
  }

  /* ---- WorkBuddy 智能体：登记的指令 → 气泡元素，答复回来按 id 填回去。
        面板不锁：发完就能接着说，多条并行也不串。 ---- */
  const WB_WAIT = {};              // id -> {bub}
  let wbPollTm = 0;
  function wbWaitBubble(id, bub) {
    const av = bub.parentElement && bub.parentElement.querySelector('.mav');
    if (av) av.textContent = 'W';
    WB_WAIT[id] = { bub: bub };
    startWbPoll();
  }

  async function wbPollOnce() {
    const ids = Object.keys(WB_WAIT);
    if (!ids.length) return;
    const bid = (typeof boardId !== 'undefined' && boardId) || '';
    try {
      const r = await fetch('/api/wb/chat' + (bid ? '?b=' + encodeURIComponent(bid) : ''));
      const j = await r.json().catch(() => ({}));
      for (const it of (j.items || [])) {
        const w = WB_WAIT[it.id];
        if (!w || !w.bub || !w.bub.isConnected) { delete WB_WAIT[it.id]; continue; }
        if (it.status === 'done') {
          w.bub.innerHTML = '';
          typeInto(w.bub, it.reply || '（WorkBuddy 没给出答复）');
          CHAT.hist.push({ role: 'assistant', content: it.reply || '' });
          w.bub.closest('.cmsg').classList.remove('wb-pending');
          delete WB_WAIT[it.id];
        } else if (it.status === 'failed') {
          w.bub.innerHTML = '';
          w.bub.textContent = 'WorkBuddy 没办成：' + (it.error || '未知原因');
          w.bub.closest('.cmsg').classList.add('err');
          delete WB_WAIT[it.id];
        }
      }
    } catch (e) { /* 网络抖一下就下一轮再试 */ }
  }
  function startWbPoll() {
    if (wbPollTm) return;
    wbPollTm = setInterval(() => {
      if (!Object.keys(WB_WAIT).length) { clearInterval(wbPollTm); wbPollTm = 0; return; }
      wbPollOnce();
    }, 1800);
  }

  async function chatSendWb(text, imgs) {
    const hold = chatAdd('a', '');
    hold.classList.add('wb-pending');
    const bub = hold.querySelector('.bub');
    bub.innerHTML = '<span class="typing"><i></i><i></i><i></i></span>';
    try {
      const bid = (typeof boardId !== 'undefined' && boardId) || '';
      const r = await fetch('/api/wb/chat/send', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          b: bid,
          messages: CHAT.hist.slice(-16),
          context: typeof canvasContext === 'function' ? canvasContext() : '',
          images: imgs
        })
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
      wbWaitBubble(j.id, bub);
    } catch (err) {
      hold.remove();
      chatAdd('a', String(err.message || err), 'err');
    }
  }

  async function chatSendNow() {
    const raw = chatInput.value.trim();
    const att = attText();
    const imgs = attImgs().map(a => a.url).slice(0, 3);
    if ((!raw && !att) || CHAT.busy) return;
    const text = [raw, att].filter(Boolean).join('\n');
    chatInput.value = '';
    ATT.length = 0; attPaint();
    autosize();
    chatAdd('u', text);
    CHAT.hist.push({ role: 'user', content: text });
    chatTouch();

    /* 聊天一律即时回（含 WorkBuddy）—— 派单队列只留给生图这类慢活，
       不能拿来传对话，否则气泡会一直转、没人回。 */
    CHAT.busy = true;
    chatSend.disabled = true;
    const hold = chatAdd('a', '');
    const bub = hold.querySelector('.bub');
    bub.innerHTML = '<span class="typing"><i></i><i></i><i></i></span>';
    try {
      /* 走流式智能体接口：开了 cfg.stream 的线路逐字回思考链与正文；
         老线路仍一次性回 done（工具调用照旧），前端协议统一。 */
      const s = beginStream(hold);
      let boardTouched = false;
      const j = await streamChat('/api/agent/stream', {
        messages: CHAT.hist.slice(-16),
        context: typeof canvasContext === 'function' ? canvasContext() : '',
        model_id: chatModelId() || '',
        images: imgs,
        b: boardId
      }, s.reason, s.chunk, ev => {
        boardTouched = true;   // 宁可多刷一次，也不能让 Agent 改的节点不显示
        s.tool(ev);
      });
      let body = j.text || '';
      /* 模型看不了图时后端会降级成纯文本，这里说清楚，别让人以为图白传了 */
      if (j.vision_dropped) {
        body = '（这个模型不支持看图，图片先按文件名带着，没有真的送进去）\n\n' + body;
      }
      const steps = j.steps || [];
      if (steps.length && !boardTouched) {   // 流式工具事件已实时渲染过，不再重复
        const rows = steps.map(st => {
          const rr = st.result || {};
          const mark = rr.ok ? '✓' : (rr.need_confirm ? '⏸' : '✕');
          let brief = '';
          if (typeof rr.result === 'string') brief = rr.result.replace(/\s+/g, ' ').slice(0, 150);
          else if (rr.error) brief = String(rr.error).slice(0, 150);
          else if (rr.result) brief = JSON.stringify(rr.result).slice(0, 150);
          return mark + ' ' + st.name + (brief ? ('：' + brief) : '');
        });
        body += String.fromCharCode(10) + String.fromCharCode(10) + '执行记录：'
          + String.fromCharCode(10) + rows.join(String.fromCharCode(10));
      }
      if (j.streamed) s.text.textContent = body;
      else typeInto(s.text, body);
      if (boardTouched || steps.some(st =>
          (st.result && st.result.board_changed) ||
          (st.name === 'http_call' && st.result && st.result.ok))) {
        boardSyncFromServer();
        loadJobs();
      }
      if (j.pending && j.pending.action) {
        const btn = document.createElement('button');
        btn.textContent = '确认执行：' + (j.pending.preview || j.pending.action.name);
        btn.style.cssText = 'display:block;margin-top:8px;border:1px solid var(--accent);' +
          'background:var(--accent-soft);color:var(--accent);border-radius:8px;' +
          'padding:6px 10px;font:inherit;font-size:12px;cursor:pointer;text-align:left';
        btn.onclick = async () => {
          btn.disabled = true;
          btn.textContent = '执行中…';
          try {
            const rr = await fetch('/api/agent/act', {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ name: j.pending.action.name,
                                     args: j.pending.action.args || {}, b: boardId })
            });
            const jj = await rr.json();
            if (!rr.ok) throw new Error(jj.error || ('HTTP ' + rr.status));
            const res = jj.result || {};
            const txt = res.ok
              ? ('已完成：' + (typeof res.result === 'string' ? res.result.slice(0, 300)
                  : (res.result ? JSON.stringify(res.result).slice(0, 300) : '成功')))
              : ('失败：' + (res.error || '未知原因'));
            chatAdd('a', txt);
            if (j.pending.action.name === 'board_queue') { loadJobs(); hudPollStart(); }
            else { boardSyncFromServer(); loadJobs(); }
          } catch (e) {
            chatAdd('a', '执行失败：' + (e.message || e), 'err');
          }
        };
        s.bub.appendChild(btn);
      }
      const keepSteps = chatStepsOf(steps);
      const msgA = { role: 'assistant', content: body };
      if (keepSteps.length) msgA.steps = keepSteps;   /* 存历史时也留下它动过什么 */
      CHAT.hist.push(msgA);
      chatTouch();
      if (j.model) { CHAT.lastModel = j.model; paintChatModel(); }
    } catch (err) {
      hold.remove();
      chatAdd('a', String(err.message || err), 'err');
    } finally {
      CHAT.busy = false;
      autosize();
      if (!CHAT.pip) chatInput.focus();
    }
  }

  function paintChatModel() {
    const b = $('#chatModel');
    if (!b) return;
    const id = curModelId();
    const it = agentModels().find(x => x.id === id);
    const label = it ? (it.name || it.model || '模型') : (CHAT.lastModel || '选择模型');
    /* 长模型名必须包在 span 里：flex 按钮上的 text-overflow 对裸文本节点不生效，
       不包就会溢出压到旁边的「技能 / 发送」按钮上 */
    b.innerHTML = '<span></span>';
    b.firstChild.textContent = label;
    b.title = it
      ? [it.model || '没填模型名', it.has_key ? '' : '还没填 Key', '点这里换模型']
          .filter(Boolean).join(' · ')
      : '还没配文本模型，点这里去「设置 → 模型」加一条';
  }
  paintChatModel();
  paintChatIdentity();

  /* ---- 事件 ---- */
  $('#chatClose').onclick = () => chatOpen(false);
  $('#chatHist').onclick = e => {
    e.stopPropagation();
    menuShut();
    chatHistToggle();
  };
  $('#chatHistClose').onclick = () => chatHistShut();
  $('#chatHistList').onclick = async e => {
    const del = e.target.closest('[data-del]');
    if (del) {
      e.stopPropagation();
      const row = del.closest('.chrow');
      const t = row ? row.querySelector('.chrow-t').textContent : '这条对话';
      if (!confirm('删除「' + t + '」？\n\n删掉就找不回来了。')) return;
      try {
        const j = await chatStore('delete', { id: del.dataset.del });
        if (!j.ok) { toast(j.error || '删除失败'); return; }
        if (del.dataset.del === CHAT.sid) {
          /* 删的正好是当前这条：界面一起清空，别留着已经不存在的内容 */
          clearTimeout(chatSaveTimer);
          CHAT.sid = '';
          CHAT.hist = [];
          try { localStorage.removeItem(CHAT_SID_KEY); } catch (_) {}
          chatClearView();
          chatWel.hidden = false;
        }
        await chatHistPaint();
        toast('已删除');
      } catch (err) { toast('删除失败：' + (err.message || err)); }
      return;
    }
    const row = e.target.closest('.chrow');
    if (row && row.dataset.id) chatOpenSession(row.dataset.id);
  };
  /* 点面板外面收起历史列表 */
  document.addEventListener('click', e => {
    const p = $('#chatHistPanel');
    if (!p || p.hidden) return;
    if (p.contains(e.target) || e.target.closest('#chatHist')) return;
    p.hidden = true;
  });

  $('#chatNew').onclick = () => {
    /* 旧对话先落盘：用快照直接存，不走 chatPersist ——
       它要读 CHAT.hist，而下面马上就要清空，赶不上。 */
    clearTimeout(chatSaveTimer);
    if (CHAT.hist.length) {
      chatStore('save', { id: CHAT.sid, messages: CHAT.hist.slice() }).catch(() => {});
    }
    CHAT.sid = '';
    CHAT.hist = [];
    CHAT.lastModel = '';
    try { localStorage.removeItem(CHAT_SID_KEY); } catch (_) {}
    chatClearView();
    chatWel.hidden = false;
    chatHistShut();
    ATT.length = 0;
    if (typeof attPaint === 'function') attPaint();
    menuShut();
    paintChatModel();
    autosize();
    if (!CHAT.pip) chatInput.focus();
  };
  /* ============================================================
     v25 · 输入区三个按钮：真正的弹出菜单
     以前「＋」只做一件事（把画布选中文字塞进来）、模型按钮弹个 toast、
     「技能」去找一个聊天中根本不在页面上显示的 tab —— 三个都点不动。
     现在统一成一套菜单：点按钮弹层，选完即关，Esc / 点外面也关。
     ============================================================ */
  const chatMenu = $('#chatMenu');
  const chatAttach = $('#chatAttach');
  const chatFile = $('#chatFile');
  const chatPlusBtn = $('#chatPlus');
  const chatModelBtn = $('#chatModel');
  const chatSkillBtn = $('#chatSkill');
  const MENU = { owner: null };
  const CHAT_MODEL_KEY = 'canvas.chatmodel';
  const DOC_ACCEPT = '.pdf,.doc,.docx,.txt,.md,.csv,.xls,.xlsx,.ppt,.pptx,.json,.srt';
  try {
    const m = localStorage.getItem(CHAT_MODEL_KEY);
    if (m) CHAT.modelId = m;
  } catch (e) { /* 读不到就算了，走默认项 */ }

  function menuShut() {
    if (!chatMenu || chatMenu.hidden) return;
    chatMenu.hidden = true;
    chatMenu.innerHTML = '';
    chatMenu.style.left = chatMenu.style.top = '';
    [chatPlusBtn, chatModelBtn, chatSkillBtn].forEach(b => {
      if (!b) return;
      b.classList.remove('on');
      b.setAttribute('aria-expanded', 'false');
    });
    MENU.owner = null;
  }

  function menuShow(btn, html) {
    if (!btn || !chatMenu) return;
    if (MENU.owner === btn) { menuShut(); return; }
    menuShut();
    chatMenu.innerHTML = html;
    chatMenu.hidden = false;
    MENU.owner = btn;
    btn.classList.add('on');
    btn.setAttribute('aria-expanded', 'true');
    /* 先让它显形再量尺寸：贴着按钮上沿弹，上面放不下就翻到下面。
       坐标要减掉 .chat 自己的左上角 —— 菜单是 .chat 的子元素（absolute），
       用视口坐标会整体偏出去一整块面板的宽度。 */
    const r = btn.getBoundingClientRect();
    const cr = chatEl.getBoundingClientRect();
    const mw = chatMenu.offsetWidth, mh = chatMenu.offsetHeight;
    const left = clamp(r.left - cr.left, 6, Math.max(6, cr.width - mw - 6));
    let top = r.top - cr.top - mh - 8;
    if (top < 6) top = Math.min(cr.height - mh - 6, r.bottom - cr.top + 8);
    chatMenu.style.left = Math.round(left) + 'px';
    chatMenu.style.top = Math.round(Math.max(6, top)) + 'px';
  }

  /* ---------- 模型 ---------- */
  /* WorkBuddy 智能体 = 画布自带的对话线路（a_wb_chat，走即时文本模型），
     聊天发一句就秒回，不再塞进「写队列等人取」的异步通道 —— 那套只适合生图这类慢活。
     WB_CHAT_ID 是菜单里的虚拟项，真正请求时映射到 WB_CHAT_MODEL_ID 这条线路。 */
  function agentModels() {
    const d = PROV.data || {};
    const real = (d.items || []).filter(x => x.kind === 'agent' && x.enabled !== false);
    return real.concat([{ id: WB_CHAT_ID, name: 'WorkBuddy', model: '画布智能体 · 即时对话',
                          kind: 'agent', has_key: true, _wb: true }]);
  }
  function curModelId() {
    const list = agentModels();
    if (CHAT.modelId && list.some(x => x.id === CHAT.modelId)) return CHAT.modelId;
    /* WorkBuddy 是默认智能体：面板一打开就能用，不用先去设置配 Key。 */
    const wb = list.find(x => x.id === WB_CHAT_ID);
    return wb ? WB_CHAT_ID : (list[0] ? list[0].id : '');
  }
  /* 真正发给 /api/chat 的模型 id：虚拟 WorkBuddy 项落到专用文本线路。 */
  function chatModelId() {
    const id = curModelId();
    if (id === WB_CHAT_ID) return WB_CHAT_MODEL_ID;
    return id;
  }
  function menuModel() {
    const list = agentModels();
    const id = curModelId();
    const def = ((PROV.data || {}).defaults || {}).agent || '';
    const rows = list.length ? list.map(it => {
      if (it._wb) {
        return `<button class="cmi${it.id === id ? ' on' : ''}" data-a="m" data-id="${esc(it.id)}">
          <span class="mic" style="background:linear-gradient(140deg,#242424,#3A3A3A)">✦</span>
          <span class="mt"><b>WorkBuddy 智能体</b>
            <i>画布自带 · 即时对话，不用配 Key</i></span>
          <span class="mr"><span class="mtag">推荐</span></span>
          </button>`;
      }
      const noKey = !it.has_key;
      let badge = '';
      if (noKey) badge = '<span class="mtag">未填 Key</span>';
      else if (it.id === def) badge = '<span class="mtag">默认</span>';
      return `<button class="cmi${it.id === id ? ' on' : ''}" data-a="m" data-id="${esc(it.id)}">
        <span class="mic">✳</span>
        <span class="mt"><b>${esc(it.name || it.model || '未命名')}</b>
          <i>${esc(it.model || '还没填模型名')}${noKey ? ' · 去设置里补 Key' : ''}</i></span>
        <span class="mr">${badge}</span>
      </button>`;
    }).join('') : `<div class="cmi" style="cursor:default">
        <span class="mt"><b>还没有可用的文本模型</b><i>去「设置 → 模型」加一条</i></span></div>`;
    return `<div class="cmh">这次对话用哪个智能体<em>${list.length} 个可用</em></div>${rows}
      <div class="csep"></div>
      <button class="cmi" data-a="cfg"><span class="mic">⚙</span>
        <span class="mt"><b>配置自定义模型</b><i>供应商、API Key、模型名，测试连通</i></span>
        <span class="mr">设置</span></button>`;
  }
  function setModel(id) {
    CHAT.modelId = id || '';
    try {
      if (CHAT.modelId) localStorage.setItem(CHAT_MODEL_KEY, CHAT.modelId);
      else localStorage.removeItem(CHAT_MODEL_KEY);
    } catch (e) {}
    CHAT.lastModel = '';
    paintChatModel();
    paintChatIdentity();
  }
  /* 选中 WorkBuddy 时把面板身份换成 WorkBuddy；切回外部模型就还原。 */
  function isWbChat() { return curModelId() === WB_CHAT_ID; }
  function paintChatIdentity() {
    const wb = isWbChat();
    if ($('#chatTitle')) $('#chatTitle').textContent = wb ? 'WorkBuddy' : 'Agent';
    const av = document.querySelector('.cwel-av');
    if (av) av.textContent = wb ? 'W' : '酷';
    const t = document.querySelector('.cwel-t');
    if (t) t.textContent = wb ? '你好，我是 WorkBuddy' : '你好，我是酷联助手';
    const s = document.querySelector('.cwel-s');
    if (s) s.textContent = wb
      ? '拆剧本、生图、跑片，说一句就动手 —— 也随时能陪你聊'
      : '拆剧本、写分镜、拼提示词，说一句就行';
    if (chatInput) chatInput.placeholder = wb
      ? '让 WorkBuddy 干活或陪你聊。@ 引用画布节点，或点下面的技能'
      : '输入想创作的内容。@ 引用画布节点，或直接点下面的技能';
  }

  /* ---------- 技能 ---------- */
  function menuSkill() {
    const rows = CHAT_SKILLS.map((c, i) => `<button class="cmi" data-a="s" data-i="${i}">
      <span class="mic">${c.ic}</span>
      <span class="mt"><b>${esc(c.t)}</b><i>${esc(c.s)}</i></span>
    </button>`).join('');
    return `<div class="cmh">常用技能<em>点一下填进输入框</em></div>${rows}
      <div class="csep"></div>
      <button class="cmi" data-a="all"><span class="mic">☰</span>
        <span class="mt"><b>看全部精选与技能</b><i>回到欢迎页，有更多成句模板</i></span></button>`;
  }

  /* ---------- 加号 ---------- */
  function shortOf(t) {
    const s = String(t || '').replace(/\s+/g, ' ').trim();
    return s.length > 18 ? s.slice(0, 18) + '…' : s;
  }
  function menuPlus() {
    const ctx = canvasContext();
    const has = !!(ctx && ctx.trim());
    return `<div class="cmh">添加内容<em>上传会进素材库</em></div>
      <button class="cmi" data-a="img"><span class="mic">▣</span>
        <span class="mt"><b>上传图片</b><i>JPG / PNG / WebP，可多选</i></span></button>
      <button class="cmi" data-a="video"><span class="mic">▶</span>
        <span class="mt"><b>上传视频</b><i>MP4 / MOV / WebM</i></span></button>
      <button class="cmi" data-a="file"><span class="mic">▤</span>
        <span class="mt"><b>上传文档</b><i>PDF / Word / TXT / 表格</i></span></button>
      <div class="csep"></div>
      <button class="cmi" data-a="sel"${has ? '' : ' disabled'}>
        <span class="mic">◇</span>
        <span class="mt"><b>带上画布选中的内容</b>
          <i>${has ? '当前：' + esc(shortOf(ctx)) : '先在画布上选一个节点再来'}</i></span></button>`;
  }

  /* ---------- 附件 ---------- */
  function attImgs() { return ATT.filter(a => a.url && !a.busy && a.kind === 'image'); }
  function attPaint() {
    if (!chatAttach) return;
    chatAttach.hidden = !ATT.length;
    chatAttach.innerHTML = ATT.map((a, i) => {
      const thumb = a.kind === 'image' && a.url
        ? `<img src="${esc(a.url)}" alt="">`
        : `<span class="cico">${a.kind === 'video' ? '▶' : '▤'}</span>`;
      return `<div class="cat${a.busy ? ' busy' : ''}">
        ${thumb}<span class="cn" title="${esc(a.name)}">${esc(a.name)}</span>
        ${a.busy ? '' : `<button class="cx" data-x="${i}" title="移除">✕</button>`}
      </div>`;
    }).join('');
  }
  async function uploadForChat(files) {
    for (const f of files) {
      const kind = /^image\//.test(f.type) ? 'image'
        : /^video\//.test(f.type) ? 'video'
          : /^audio\//.test(f.type) ? 'audio' : 'file';
      const item = { name: f.name, kind, url: '', busy: true };
      ATT.push(item);
      attPaint();
      const put = async dup => {
        const qs = '?name=' + encodeURIComponent(f.name) + (dup ? '&dup=1' : '');
        return fetch('/api/upload' + qs, {
          method: 'POST',
          headers: { 'Content-Type': f.type || 'application/octet-stream' },
          body: f
        });
      };
      try {
        let r = await put(false);
        if (r.status === 409) r = await put(true);       /* 重名：加 (2) 后缀再传一次 */
        const j = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
        item.url = j.url || '';
        /* 服务端会把重名文件改成「名字_日期_哈希.png」。显示还是用你本来的文件名，
           免得附件条上出现一长串看不懂的东西；真正落盘的名字单独记着。 */
        item.name = f.name;
        item.file = j.name || f.name;
        item.size = j.size || f.size;
        item.type = j.type || f.type;
      } catch (err) {
        item.name = f.name + '（上传失败）';
        item.err = String(err.message || err);
        toast('上传失败：' + item.err);
      } finally {
        item.busy = false;
        attPaint();
      }
    }
    autosize();
    if (!CHAT.pip) chatInput.focus();
  }
  function attText() {
    const ok = ATT.filter(a => a.url && !a.busy);
    if (!ok.length) return '';
    return ok.map(a => {
      const t = a.kind === 'image' ? '图片' : a.kind === 'video' ? '视频' : a.kind === 'audio' ? '音频' : '文件';
      return `[${t} ${a.name}]`;
    }).join(' ');
  }

  /* ---------- 三个按钮 ---------- */
  function pickFile(accept) {
    if (!chatFile) return;
    chatFile.value = '';
    chatFile.accept = accept;
    chatFile.click();
    menuShut();
  }
  if (chatFile) {
    chatFile.onchange = () => {
      const fs = [...(chatFile.files || [])];
      if (fs.length) uploadForChat(fs);
      chatFile.value = '';
    };
  }
  if (chatAttach) {
    chatAttach.onclick = e => {
      const b = e.target.closest('[data-x]');
      if (!b) return;
      ATT.splice(+b.dataset.x, 1);
      attPaint();
      autosize();
    };
  }

  chatPlusBtn.onclick = () => menuShow(chatPlusBtn, menuPlus());
  chatModelBtn.onclick = async () => {
    if (!PROV.data) {
      /* 首次打开：先占住 owner、显示「读取中」，异步取完配置直接把内容换掉。
         不能取完再调一次 menuShow —— 那时 owner 已是本按钮，会被当成再次点击而关掉菜单。 */
      menuShut();
      chatMenu.innerHTML = '<div class="cmh">正在读取模型配置…</div>';
      chatMenu.hidden = false;
      MENU.owner = chatModelBtn;
      chatModelBtn.classList.add('on');
      chatModelBtn.setAttribute('aria-expanded', 'true');
      try { await loadProviders(); } catch (e) {}
      if (MENU.owner === chatModelBtn) {
        chatMenu.innerHTML = menuModel();
        paintChatIdentity();
      }
      return;
    }
    menuShow(chatModelBtn, menuModel());
  };
  chatSkillBtn.onclick = () => menuShow(chatSkillBtn, menuSkill());

  if (chatMenu) {
    chatMenu.onclick = e => {
      const b = e.target.closest('.cmi');
      if (!b || b.disabled) return;
      const a = b.dataset.a;
      if (a === 'img') return pickFile('image/*');
      if (a === 'video') return pickFile('video/*');
      if (a === 'file') return pickFile(DOC_ACCEPT);
      if (a === 'm') {
        setModel(b.dataset.id);
        menuShut();
        const it = agentModels().find(x => x.id === b.dataset.id);
        toast(it && it._wb ? '这次交给 WorkBuddy：说的每句话它都能接，也能直接动手'
                           : '这次用 ' + ((it && (it.name || it.model)) || '所选模型'));
        return;
      }
      if (a === 'cfg') { menuShut(); openSet('api'); return; }
      if (a === 's') {
        const c = CHAT_SKILLS[+b.dataset.i];
        menuShut();
        if (!c) return;
        chatInput.value = c.q;
        autosize();
        chatInput.focus();
        chatInput.selectionStart = chatInput.selectionEnd = chatInput.value.length;
        return;
      }
      if (a === 'all') {
        menuShut();
        chatMsgs.innerHTML = '';
        chatWel.hidden = false;
        const t = $('#chatTabs').querySelector('[data-tp="skill"]');
        if (t) t.click();
        return;
      }
      if (a === 'sel') {
        const ctx = canvasContext();
        menuShut();
        if (!ctx) { toast('先在画布上选中一个节点'); return; }
        const cur = chatInput.value;
        chatInput.value = (cur && !/\s$/.test(cur) ? cur + '\n' : cur) + ctx + '\n\n';
        autosize();
        chatInput.focus();
        chatInput.selectionStart = chatInput.selectionEnd = chatInput.value.length;
      }
    };
  }

  /* 点面板外面 / 按 Esc 关菜单；面板滚动或改尺寸也跟着关，免得菜单飘在原地 */
  document.addEventListener('pointerdown', e => {
    if (!MENU.owner) return;
    if (chatMenu.contains(e.target) || MENU.owner.contains(e.target)) return;
    menuShut();
  }, true);
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && MENU.owner) { e.stopPropagation(); menuShut(); }
  }, true);
  addEventListener('resize', menuShut);

  chatInput.addEventListener('input', autosize);
  chatInput.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); chatSendNow(); }
  });
  chatSend.onclick = () => chatSendNow();

  /* 焦点在面板里时按 Esc 收起，别把画布的取消选中一起触发 */
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && CHAT.open && chatEl.contains(document.activeElement)) {
      e.preventDefault(); e.stopPropagation(); chatOpen(false);
    }
  }, true);

  /* ---- 左边缘拖宽 ---- */
  chatGrip.addEventListener('pointerdown', e => {
    e.preventDefault();
    chatGrip.setPointerCapture(e.pointerId);
    chatEl.classList.add('dragging');
    const move = ev => { applyChatW(innerWidth - ev.clientX); placeBall(); };
    const up = () => {
      chatEl.classList.remove('dragging');
      localStorage.setItem(CHAT_W_KEY, String(Math.round(clampChatW(parseFloat(
        getComputedStyle(document.documentElement).getPropertyValue('--chatw')) || 392))));
      chatGrip.removeEventListener('pointermove', move);
      chatGrip.removeEventListener('pointerup', up);
      chatGrip.removeEventListener('pointercancel', up);
    };
    chatGrip.addEventListener('pointermove', move);
    chatGrip.addEventListener('pointerup', up);
    chatGrip.addEventListener('pointercancel', up);
  });
  chatGrip.addEventListener('dblclick', () => {
    applyChatW(392);
    localStorage.setItem(CHAT_W_KEY, '392');
    placeBall();
  });

  /* ---- 拖成独立窗口 ---- */
  function pipRestore() {
    if (!CHAT.home) return;
    chatEl.classList.remove('in-pip');
    chatEl.style.cssText = '';
    if (CHAT.home.parentNode) CHAT.home.parentNode.insertBefore(chatEl, CHAT.home);
    else document.body.appendChild(chatEl);
    $('#pipNote').classList.remove('on');
    CHAT.pip = null;
    placeBall();
  }

  $('#chatPop').onclick = async () => {
    if (CHAT.pip) { CHAT.pip.close(); return; }
    if (!('documentPictureInPicture' in window)) {
      toast('当前窗口不支持独立对话窗，用 Edge / Chrome 打开画布就能用');
      return;
    }
    try {
      const pip = await documentPictureInPicture.requestWindow({
        width: Math.min(520, innerWidth - 60), height: Math.min(780, innerHeight - 80)
      });
      CHAT.pip = pip;
      CHAT.home = chatEl.nextSibling;

      /* 样式只能整体搬过去：能读规则的复制文本，跨域的退回 link */
      [...document.styleSheets].forEach(ss => {
        try {
          const css = [...ss.cssRules].map(r => r.cssText).join('\n');
          const st = pip.document.createElement('style');
          st.textContent = css;
          pip.document.head.appendChild(st);
        } catch {
          if (ss.href) {
            const lk = pip.document.createElement('link');
            lk.rel = 'stylesheet'; lk.href = ss.href;
            pip.document.head.appendChild(lk);
          }
        }
      });
      const de = document.documentElement;
      pip.document.documentElement.dataset.theme = de.dataset.theme || 'light';
      pip.document.documentElement.style.setProperty('--fs',
        getComputedStyle(de).getPropertyValue('--fs') || '1');
      pip.document.title = '酷联 · Agent';
      pip.document.body.style.cssText = 'margin:0;height:100vh;overflow:hidden';

      pip.document.body.appendChild(chatEl);
      chatEl.classList.add('on', 'in-pip');
      chatEl.style.cssText = 'position:static;width:100%;height:100vh;transform:none;' +
        'border-left:0;box-shadow:none;display:flex';
      $('#pipNote').classList.add('on');
      placeBall();
      chatInput.focus();

      pip.addEventListener('pagehide', pipRestore);
    } catch (e) {
      toast('独立窗口没开起来：' + (e.message || e));
      pipRestore();
    }
  };

  const pipBack = $('#pipBack');
  if (pipBack) pipBack.onclick = () => { if (CHAT.pip) CHAT.pip.close(); else pipRestore(); };

  /* 视口变小别让面板超出屏幕 */
  window.addEventListener('resize', () => {
    const cur = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--chatw')) || 392;
    if (cur > innerWidth - 220) applyChatW(innerWidth - 220);
  });

  /* ---------------- 设置 / 我的 的开关与事件 ---------------- */
  $('#btnSet').onclick = () => openSet('api');
  $('#setClose').onclick = closeSet;
  setScrim.onclick = closeSet;
  $('#setTabs').onclick = e => {
    const b = e.target.closest('button');
    if (b) pickTab(b.dataset.t);
  };
  $('#provReload').onclick = () => { loadProviders(); provMsg('已重新读取'); };
  $('#provGroups').onclick = async e => {
    const addBtn = e.target.closest('.padd');
    if (addBtn) return openProvSheet(addBtn.dataset.kind, null);
    const row = e.target.closest('.pitem');
    if (!row) return;
    const btn = e.target.closest('[data-a]');
    if (!btn) return;
    const a = btn.dataset.a;
    const id = row.dataset.id;
    const it = (PROV.data.items || []).find(x => x.id === id) || {};
    if (a === 'edit') return openProvSheet(it.kind, it);
    try {
      if (a === 'toggle') {
        applyProviderState(await provPost({ action: 'toggle', id: id, enabled: !it.enabled }));
      } else if (a === 'default') {
        applyProviderState(await provPost({ action: 'default', id: id }));
      } else if (a === 'del') {
        if (!confirm('删除「' + it.name + '」？它的 Key 也会一起删掉。')) return;
        applyProviderState(await provPost({ action: 'delete', id: id }));
        provMsg('已删除');
      } else if (a === 'test') {
        btn.disabled = true;
        btn.textContent = '测试中';
        const res = await provPost({ action: 'test', id: id });
        applyProviderState(res.state || PROV.data);
        provMsg(res.msg || '', !res.ok);
      }
    } catch (err) {
      provMsg(String(err.message || err), true);
      btn.disabled = false;
      btn.textContent = '测试';
    }
  };
  $('#fsSeg').onclick = e => {
    const b = e.target.closest('button');
    if (!b) return;
    const lv = FS_LEVELS.find(x => x.k === b.dataset.fs);
    if (lv) setFs(lv.v);
  };
  const fsRangeEl = $('#fsRange');
  if (fsRangeEl) fsRangeEl.oninput = e => setFs(Number(e.target.value) / 100);
  const spEl = $('#fxSpeed');
  if (spEl) spEl.oninput = e => setFxs(e.target.value);
  const moEl = $('#fxMotion');
  if (moEl) moEl.onchange = e => {
    PREF.motion = e.target.checked ? 1 : 0;
    savePref(); applyPref(); syncPrefUI();
  };
  const qSeg = $('#qualSeg');
  if (qSeg) qSeg.querySelectorAll('button').forEach(b => {
    b.onclick = () => setQual(b.dataset.q);
  });

  /* 重连提示卡：关闭 / 不再提示 */
  $('#relinkTipOk').onclick = () => {
    if ($('#relinkTipNo').checked) { try { localStorage.setItem(TIP_KEY, '1'); } catch (_) {} }
    hideRelinkTip();
  };
  $('#relinkTipNo').onchange = e => {
    try { localStorage.setItem(TIP_KEY, e.target.checked ? '1' : '0'); } catch (_) {}
  };

  buildFxGrid();
  buildColors();
  paintMe();
  applyPref();
  syncPrefUI();

  /* ============================================================ 界面外壳
     左侧竖条 / 底部工具坞 / 顶部视图菜单 / 悬停功能说明
     全部是纯前端增强：拿掉的只是旧顶栏的入口，功能一个没少 */
  function setTabUI(v) {
    const t = $('#viewTabs');
    if (!t) return;
    t.querySelectorAll('button').forEach(b => b.classList.toggle('on', b.dataset.v === v));
  }
  const tabsEl = $('#viewTabs');
  if (tabsEl) tabsEl.onclick = e => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.dataset.v === 'lib') openLib(); else closeLib();
  };

  /* ---- 悬停说明：一个气泡，吃 data-tip / data-desc ---- */
  const tipEl = document.createElement('div');
  tipEl.id = 'tip';
  tipEl.innerHTML = '<div class="tt"></div><div class="td"></div>';
  document.body.appendChild(tipEl);
  const tipTT = tipEl.querySelector('.tt');
  const tipTD = tipEl.querySelector('.td');
  let tipHost = null, tipTimer = 0;

  function tipPlace(el) {
    const r = el.getBoundingClientRect();
    const w = tipEl.offsetWidth, h = tipEl.offsetHeight;
    let x, y;
    if (el.closest('.agentball')) {                   /* 悬浮球：哪边宽放哪边 */
      const leftRoom = r.left - 14, rightRoom = innerWidth - r.right - 14;
      x = leftRoom >= w || leftRoom >= rightRoom ? r.left - w - 14 : r.right + 14;
      y = r.top + r.height / 2 - h / 2;
    } else if (el.closest('.rail')) {                 /* 竖条：放到栏外面，别压着分隔线 */
      const rail = el.closest('.rail').getBoundingClientRect();
      x = rail.right + 10; y = r.top + r.height / 2 - h / 2;
    } else if (el.closest('.dock') || el.closest('.foot')) {  /* 底部：放上面 */
      x = r.left + r.width / 2 - w / 2; y = r.top - h - 10;
    } else {                                          /* 顶栏：放下面 */
      x = r.left + r.width / 2 - w / 2; y = r.bottom + 10;
    }
    tipEl.style.left = Math.round(clamp(x, 8, innerWidth - w - 8)) + 'px';
    tipEl.style.top = Math.round(clamp(y, 8, innerHeight - h - 8)) + 'px';
  }
  function tipShow(el) {
    const t = el.dataset.tip || '';
    const d = el.dataset.desc || '';
    if (!t && !d) return;
    tipTT.textContent = t;
    tipTD.textContent = d;
    tipTD.style.display = d ? '' : 'none';
    tipEl.classList.add('on');
    tipPlace(el);
  }
  function tipHide() {
    clearTimeout(tipTimer);
    tipHost = null;
    tipEl.classList.remove('on');
  }
  document.addEventListener('mouseover', e => {
    const el = e.target.closest && e.target.closest('[data-tip]');
    if (el === tipHost) return;
    clearTimeout(tipTimer);
    tipEl.classList.remove('on');
    tipHost = el;
    if (!el) return;
    tipTimer = setTimeout(() => { if (tipHost === el) tipShow(el); }, 160);
  });
  document.addEventListener('mousedown', tipHide, true);
  window.addEventListener('wheel', tipHide, { passive: true });
  window.addEventListener('blur', tipHide);
  window.addEventListener('resize', tipHide);

  /* ---- 顶部「视图」菜单 ---- */
  const vMenu = $('#viewMenu');
  const btnView = $('#btnView');
  function syncViewMenu() {
    if (!vMenu) return;
    vMenu.querySelectorAll('.vrow').forEach(r => {
      const k = r.dataset.v;
      if (k === 'fx') return;
      const on = k === 'grid' ? PREF.grid !== 0
        : k === 'labels' ? PREF.labels !== 0
          : k === 'mini' ? PREF.mini !== 0
            : PREF.motion !== 0;
      r.classList.toggle('on', on);
    });
  }
  if (btnView && vMenu) {
    btnView.onclick = e => {
      e.stopPropagation();
      syncViewMenu();
      vMenu.classList.toggle('on');
      btnView.classList.toggle('open', vMenu.classList.contains('on'));
    };
    vMenu.onclick = e => {
      const row = e.target.closest('.vrow');
      if (!row) return;
      const k = row.dataset.v;
      if (k === 'fx') {
        vMenu.classList.remove('on');
        btnView.classList.remove('open');
        openSet('fx');
        return;
      }
      if (k === 'grid') PREF.grid = PREF.grid === 0 ? 1 : 0;
      else if (k === 'labels') PREF.labels = PREF.labels === 0 ? 1 : 0;
      else if (k === 'motion') PREF.motion = PREF.motion === 0 ? 1 : 0;
      else if (k === 'mini') { PREF.mini = PREF.mini === 0 ? 1 : 0; drawMini(); }
      savePref(); applyPref(); syncPrefUI();
    };
    document.addEventListener('click', e => {
      if (e.target.closest('.picker')) return;
      vMenu.classList.remove('on');
      btnView.classList.remove('open');
    });
  }
  syncViewMenu();

  /* ---- 空画布的大卡片 ---- */
  const emptyBox = $('#empty');

  /* ---------------- 主页 ----------------
     原来只有画板空着的时候才露出这张「开始创作」，现在从画板菜单能随时回来。
     做法是给 body 挂 .home，由 CSS 把 #empty 铺满整屏（背景点阵跟 #canvas 同一套）。
     退出：点任意卡片、右上角「进入画布」、Esc —— 三条路，不留死胡同。 */
  var homeOn = false;

  function syncHomeInfo() {
    const box = $('#homeBoard');
    if (!box) return;
    const name = ($('#boardName') || {}).textContent || '我的画板';
    const cnt = state.nodes.length;
    box.innerHTML = cnt
      ? `当前画板 <b>${esc(name)}</b> · ${cnt} 个节点`
      : `当前画板 <b>${esc(name)}</b> · 还是空的，选一个入口开始`;
  }

  function setHome(on) {
    on = !!on;
    if (on === homeOn) return;
    homeOn = on;
    document.body.classList.toggle('home', on);
    if (on) {
      closeBoardMenu();
      /* 主页下画布不可见，顺手把正在编辑的输入框收掉，免得键盘还打在下面 */
      if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
      syncHomeInfo();
      emptyBox.classList.remove('hide');
    } else {
      emptyBox.classList.toggle('hide', state.nodes.length > 0);
    }
  }

  /* 回主页的入口只有一个：左上角那颗 logo。
     菜单里再放一条「回到主页」，等于给同一个动作开第二个门 —— 而 logo 本来就是
     用户下意识会点的地方（几乎所有桌面软件都是点它回首页）。 */
  /* ---- 首用清单：勾到哪一步记在本机，下次打开还在 ---- */
  const STEP_KEY = 'canvas.firstSteps';
  let doneSteps = [];
  try { doneSteps = JSON.parse(localStorage.getItem(STEP_KEY) || '[]') || []; } catch (_) {}
  function paintSteps() {
    document.querySelectorAll('#firstHow .eh-row').forEach(r => {
      const i = Number(r.dataset.step);
      const on = doneSteps.indexOf(i) >= 0;
      const box = r.querySelector('input');
      if (box) box.checked = on;
      r.classList.toggle('done', on);
    });
    const p = $('#ehProgress');
    if (p) p.textContent = doneSteps.length + '/4 已完成';
  }
  document.querySelectorAll('#firstHow .eh-row').forEach(r => {
    r.addEventListener('change', () => {
      const i = Number(r.dataset.step), box = r.querySelector('input');
      doneSteps = doneSteps.filter(x => x !== i);
      if (box && box.checked) doneSteps.push(i);
      try { localStorage.setItem(STEP_KEY, JSON.stringify(doneSteps)); } catch (_) {}
      paintSteps();
    });
  });
  paintSteps();

  const btnBrand = $('#btnBrand');
  if (btnBrand) btnBrand.onclick = () => setHome(true);
  const btnHomeExit = $('#btnHomeExit');
  if (btnHomeExit) btnHomeExit.onclick = () => setHome(false);
  if (emptyBox) emptyBox.addEventListener('click', e => {
    const card = e.target.closest('.ecard');
    if (!card) return;
    const k = card.dataset.add;
    /* 从主页点进来：先把主页关掉，节点要落在看得见的画布上 */
    if (homeOn) setHome(false);
    if (k === 'lib') return openLib();
    const c = toWorld(innerWidth / 2, innerHeight / 2);
    addPoint = { x: c.x, y: c.y };
    addByKind(k);
  });

  /* ---- 底部工具坞：中间的黑色圆点是完整菜单 ---- */
  const dockAdd = $('#dockAdd');
  if (dockAdd) dockAdd.onclick = () => {
    const r = dockAdd.getBoundingClientRect();
    const c = toWorld(innerWidth / 2, innerHeight / 2);
    addPoint = { x: c.x, y: c.y };
    ctxOpen(r.left + r.width / 2 - 151, r.top - 6, {
      title: '添加节点',
      search: true,
      wide: true,
      place: 'above',
      items: ADD_ITEMS,
      empty: '没有这一项。上传：拖文件进画布；分组：选中节点后打组',
      foot: '拖文件进画布上传 · 选中多个节点可打组'
    });
  };

  /* ---- 竖条里的入口 ---- */
  const btnFx = $('#btnFx');
  if (btnFx) btnFx.onclick = () => openSet('fx');
  const btnGuide = $('#btnGuide');
  if (btnGuide) btnGuide.onclick = () => openSet('help');

/* 服务端建好了节点（一键全自动/派单），但当前页面还是开局那张空画板 ——
     以前不补这一步，用户看到的就是「画布空的、后台却在跑」，以为东西全丢了。 */
  async function boardSyncFromServer() {
    try {
      const b = await fetch('/api/board' + boardQuery()).then(r => r.json());
      if (!b || !Array.isArray(b.nodes)) return 0;
      const have = new Set(state.nodes.map(n => n && n.id).filter(Boolean));
      /* 服务端把标题整理过（去掉时间戳乱码）：本地还是自动名的就跟着改，
         否则下一次自动存盘又会把旧名字推回服务端。用户自己起的名字不动。 */
      const autoName = v => {
        const t = String(v || '');
        return !t || /_[0-9]{8}_[0-9]{6}_[0-9a-f]{5}/.test(t)
          || /[.](mp4|mov|webm|png|jpe?g|webp)$/i.test(t) || !/[一-鿿]/.test(t);
      };
      b.nodes.forEach(d => {
        const n = d && d.id && state.nodes.find(x => x && x.id === d.id);
        if (!n || !d.name || d.name === n.name) return;
        if (!autoName(n.name)) return;
        setNodeName(n, d.name);
      });
      const add = b.nodes.filter(n => n && n.id && !have.has(n.id));
      if (add.length) {
        add.forEach(d => {
          try { addNode(d, { silent: true, noSelect: true }); } catch (err) {
            console.error('补节点失败', d && d.id, err);
          }
        });
        (b.edges || []).forEach(e => {
          if (e && e.from && e.to && !state.edges.some(x => x && x.id === e.id)) {
            state.edges.push(e);
          }
        });
        refreshRefViews();
        commit();
        updateStatus();
        undoBtns();
      }
      return add.length;
    } catch (_) { return 0; }
  }

  /* ============================================================ 启动 */
  async function boot() {
    let bad = 0, total = 0;
    try {
      const b = await fetch('/api/board' + boardQuery()).then(r => r.json());
      if (b.id) setBoardId(b.id);
      if (b.view) Object.assign(view, b.view);
      total = (b.nodes || []).length;
      (b.nodes || []).forEach(d => {
        try { addNode(d, { silent: true, noSelect: true }); }
        catch (err) { bad++; console.error('节点加载失败', d && d.id, err); }
      });
      (b.edges || []).forEach(e => { if (e && e.from && e.to) state.edges.push(e); });
      /* 有节点但一个都没建起来 = 载入其实失败了：这时锁住存盘，宁可这次改动不存，
         也不能拿空画板把服务端的内容盖掉。 */
      state.loaded = (bad === 0) || state.nodes.length > 0;
      applyView();
      syncAll();
      setSave(state.loaded ? 'saved' : 'off');
      loadBoards();          // 顶栏显示当前画板名
    } catch {
      /* 读画板都失败了：不是「保存失败」，是「压根没载入」——锁定存盘 */
      state.loaded = false;
      setSave('off');
    }
    if (!state.loaded) {
      toast(total
        ? ('画板没载入完整（' + bad + '/' + total + ' 个节点失败），已暂停自动保存，避免覆盖原内容')
        : '画板没读出来，已暂停自动保存——刷新一下再来，别让空白覆盖原画板');
    }
    applyView();
    commit();
    undoBtns();
    updateStatus();
    /* 节点是一个个建的，引用可能指向后面才建好的素材：全部建完再补渲染一次缩略图 */
    refreshRefViews();
    /* 老节点上的远端临时链接：趁还活着赶紧存到本地 */
    rescueRemote();
    /* 队列：页面关着的时候服务端可能已经跑完了，这里合一次并接着盯进度 */
    loadJobs().then(d => {
      const s = (d && d.stats) || {};
      if (s.pending || s.running) startJobPoll();
    });
    /* 图片 / 视频模型下拉：开局就跟「模型」列表同步一次，不用等打开设置面板才更新 */
    fetch('/api/providers').then(r => r.json())
      .then(j => {
        /* 存一份：线路能力（cfg.modes）要用来判断「这条分组能不能吃参考图」，
           以前只有打开设置面板才给 PROV.data 赋值，开局这里一直是 null */
        PROV.data = j || PROV.data;
        syncImgModels(j && j.items); syncVideoModels(j && j.items, j && j.defaults);
        (state.nodes || []).forEach(n => { if (n.type === 'gen') syncFrame(n); });
      })
      .catch(() => {});
    /* 刷新前还在生成的任务：接着轮询，别让节点永远卡在「生成中」 */
    state.nodes.forEach(n => {
      if (!isGen(n.type) || n.status !== 'run') return;
      if (n.taskId) {
        n.frameUsed = n.frameUsed || frameSrcName(n);
        refreshGen(n);
        pollGen(n);
      } else {
        n.status = '';
        refreshGen(n);
      }
    });
    /* WorkBuddy 派单的卡也盯上：图出好了要自己贴回来，不能让按钮一直禁着 */
    if (!KL_FREE) { try { wbSyncWatch(); } catch (_) {} }
    /* 一键全自动：刷新 / 重开浏览器后若还有 run_id，恢复真实进度面板继续轮询 */
    try {
      const rid = localStorage.getItem(AUTO_RUN_KEY);
      if (rid && !KL_FREE) { AW.autoRunId = rid; AW.step = 0; autoProgStart(rid); }
    } catch (_) {}
    /* 上次还有成片在跑（刷新 / 重开浏览器）：后台任务栏直接接上，不用再进向导
       免费版没有托管成片，这步直接跳过，别去打一个不存在的接口 */
    if (KL_FREE) { hudPollStart(); } else
    fetch('/api/aw/profile' + boardQuery()).then(r => r.json()).then(d => {
      const pf = d && d.profile;
      if (pf && pf.running) {
        AW.running = true;
        AW.step = 3;
        AW.touched = true;
        awPlan(false).catch(() => {});
        hudPollStart();
      } else {
        hudPollStart();          /* 顺手探一次：队列里可能还有图片派单在跑 */
      }
    }).catch(() => { hudPollStart(); });
  }

  /* 页面开着的时候，后端可能已经建好了节点（一键全自动 / 派单）：
     若本地还是空画板，主动补一次，别让用户以为画布被清空了。 */
  setTimeout(() => { if (!state.nodes.length && booted) boardSyncFromServer(); }, 2500);

  /* 页面开着的时候，后端还在建节点（一键全自动、派单、向导开跑）：
     每 4 秒对一次账，服务端比自己多就补齐。以前没有这一步，用户必须手动刷新
     才能看到刚生成的镜头，看到的是一张空画板。 */
  let boardSyncTimer = 0;
  async function boardSyncTick() {
    if (document.hidden) return;
    /* 门还开着（没登录）就别去问服务端了：每次都是 401，白刷日志 */
    if (gateUp || !booted) return;
    /* 刚从历史恢复：这几秒别拿回滚前的旧节点把新画板补回去 */
    if (Date.now() < histGuardUntil) return;
    try {
      const b = await fetch('/api/board' + boardQuery()).then(r => r.json());
      const serverN = (b && Array.isArray(b.nodes)) ? b.nodes.length : 0;
      if (serverN > state.nodes.length) await boardSyncFromServer();
    } catch (_) {}
  }
  boardSyncTimer = setInterval(boardSyncTick, 4000);

  document.addEventListener('visibilitychange', () => { if (document.hidden) saveNow(); });
  window.addEventListener('beforeunload', () => { if (saveTimer) saveNow(); });

  /* ============================================================ 登录门
     启动顺序：先问 /api/auth/state。门关着（老板自己这台机器）直接 boot()；
     门开着就先画门，等激活 / 登录通过再 boot()。
     画布只有一条初始化路径 —— 不存在"先建一遍再拆掉重来"。 */
  let gateUp = false, booted = false, gateLoading = false;

  async function authPost(act, payload) {
    try {
      const r = await fetch('/api/auth/' + act, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload || {})
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok || d.ok === false) return { ok: false, error: d.error || ('请求失败 ' + r.status), data: d };
      return { ok: true, data: d };
    } catch (e) {
      return { ok: false, error: '连不上本地服务，看看后台程序还在不在' };
    }
  }

  async function authState() {
    try {
      return await fetch('/api/auth/state', { cache: 'no-store' }).then(r => r.json());
    } catch (_) { return null; }
  }

  function gateMsg(txt, kind) {
    const m = $('#gateMsg');
    if (!m) return;
    m.textContent = txt || '';
    m.className = 'gate-msg' + (kind ? ' ' + kind : '');
  }

  function enterApp() {
    if (booted) return;
    booted = true;
    gateUp = false;
    const g = $('#gate');
    if (g) g.hidden = true;
    boot();
  }

  function gateLic(lic) {
    if (!lic) return '';
    if (!lic.valid) {
      return `<div class="gate-lic" style="background:transparent;border-color:var(--line)">
        <i style="background:var(--amber)"></i><span>${lic.problem || '当前的授权不可用'}</span></div>`;
    }
    return `<div class="gate-lic"><i></i><span>已授权 · ${lic.name} · ${lic.when}</span></div>`;
  }

  function gateTrialChip(t) {
    if (!t || !t.active) return '';
    return `<div class="gate-lic" style="background:transparent;border-color:var(--line)">
      <i style="background:var(--amber)"></i><span>试用中 · 还剩 ${t.days_left} 天</span></div>`;
  }

  function gateRender(st) {
    const body = $('#gateBody');
    const trial = st.trial || {};
    const lic = st.license;
    $('#gateHwid').textContent = st.hwid || '—';
    $('#gateSub').textContent = st.gate === 'login' ? '继续上次的活' :
      (st.gate === 'setup' ? '最后一步：设个本机密码' : '一张画布，从剧本到成片');
    let html = '';
    if (st.gate === 'activate') {
      html =
        gateLic(lic) +
        `<div class="gate-h">激活酷联画布</div>
         <div class="gate-p">把卖家发给你的授权码整段粘进来，换行和空格都不影响。还没有码可以先试用 <b>14</b> 天，试用期间做的画板以后激活会原样保留。</div>
         <textarea class="gate-code" id="gateCode" spellcheck="false" placeholder="KL1-…（整段粘贴）"></textarea>
         <div class="gate-msg" id="gateMsg"></div>
         <button class="gate-btn primary" id="gateDo">激活</button>` +
        (trial.expired
          ? `<div class="gate-msg" style="text-align:center;margin-top:10px">试用已在 ${new Date((trial.start || 0) * 1000).toLocaleDateString('zh-CN')} 开始，14 天用完了</div>`
          : `<button class="gate-btn ghost" id="gateTrial">先试用 14 天${trial.started ? '（剩 ' + trial.days_left + ' 天）' : ''}</button>`);
    } else if (st.gate === 'setup') {
      html = (lic ? gateLic(lic) : gateTrialChip(trial)) +
        `<div class="gate-h">给这台电脑设个账户</div>
         <div class="gate-p">账户只存在本机 <code style="font-size:11px">canvas\\data\\auth\\</code>，不上传任何服务器。以后打开画布要输这个密码，免得别人翻你的画板和素材。</div>
         <label class="gate-fld"><span>邮箱</span><input id="gEmail" type="email" autocomplete="username" placeholder="you@example.com"></label>
         <label class="gate-fld"><span>密码</span><input id="gPass" type="password" autocomplete="new-password" placeholder="至少 8 位"></label>
         <label class="gate-fld"><span>再输一次</span><input id="gPass2" type="password" autocomplete="new-password"></label>
         <div class="gate-msg" id="gateMsg"></div>
         <button class="gate-btn primary" id="gSetup">创建并进入</button>`;
    } else {
      html = (lic ? gateLic(lic) : gateTrialChip(trial)) +
        `<div class="gate-h">欢迎回来</div>
         <div class="gate-p">${st.email ? '这台电脑上的账户：<b>' + st.email + '</b>' : '输入密码继续'}</div>
         <label class="gate-fld"><span>密码</span><input id="gPass" type="password" autocomplete="current-password" placeholder="输入密码"></label>
         <label class="gate-chk"><input type="checkbox" id="gRemember" checked> 这台电脑记住我 30 天</label>
         <div class="gate-tip" id="gRememberTip"></div>
         <div class="gate-msg" id="gateMsg"></div>
         <button class="gate-btn primary" id="gLogin">登录</button>
         <button class="gate-lnk" id="gForgot" type="button">忘记密码？在本机重设</button>`;
    }
    body.innerHTML = html;

    /* ---- 各步的绑定 ---- */
    const code = $('#gateCode');
    if (code) {
      code.addEventListener('keydown', e => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) $('#gateDo').click(); });
      $('#gateDo').onclick = async () => {
        const v = code.value.trim();
        if (!v) { gateMsg('先把授权码粘进来', 'err'); return; }
        gateMsg('正在校验…');
        const r = await authPost('activate', { code: v });
        if (!r.ok) { gateMsg(r.error, 'err'); return; }
        gateRender(r.data.state);
      };
      const tb = $('#gateTrial');
      if (tb) tb.onclick = async () => {
        gateMsg('正在开通试用…');
        const r = await authPost('trial', {});
        if (!r.ok) { gateMsg(r.error, 'err'); return; }
        gateRender(r.data.state);
      };
    }
    const gSetup = $('#gSetup');
    if (gSetup) {
      const em = $('#gEmail'), p1 = $('#gPass'), p2 = $('#gPass2');
      em.focus();
      const submit = async () => {
        if (!em.value.trim()) { gateMsg('填个邮箱', 'err'); return; }
        if ((p1.value || '').length < 8) { gateMsg('密码至少 8 位', 'err'); return; }
        if (p1.value !== p2.value) { gateMsg('两次输的密码不一样', 'err'); return; }
        gateMsg('正在创建…');
        const r = await authPost('setup', { email: em.value.trim(), password: p1.value });
        if (!r.ok) { gateMsg(r.error, 'err'); return; }
        enterApp();
      };
      gSetup.onclick = submit;
      [em, p1, p2].forEach(el => el.addEventListener('keydown', e => { if (e.key === 'Enter') submit(); }));
    }
    const gLogin = $('#gLogin');
    if (gLogin) {
      const pw = $('#gPass');
      pw.focus();
      const remember = $('#gRemember'), tip = $('#gRememberTip');
      const paintTip = () => {
        tip.textContent = remember.checked
          ? '已勾选：30 天内打开软件不用再登录，重启电脑也不影响。'
          : '未勾选：12 小时后需要重新登录一次。';
      };
      paintTip();
      remember.addEventListener('change', paintTip);
      const submit = async () => {
        if (!pw.value) { gateMsg('请输入密码', 'err'); return; }
        gateMsg('正在登录…');
        const r = await authPost('login', { password: pw.value, remember: $('#gRemember').checked });
        if (!r.ok) { gateMsg(r.error, 'err'); pw.select(); return; }
        enterApp();
      };
      gLogin.onclick = submit;
      pw.addEventListener('keydown', e => { if (e.key === 'Enter') submit(); });

      const gf = $('#gForgot');
      if (gf) gf.onclick = () => gateResetRender();
    }
    /* 从「我的」抽屉点重置密码过来：登出后重载，这里直接展开重设表单 */
    if (sessionStorage.getItem('kl_reset_pw') === '1') {
      sessionStorage.removeItem('kl_reset_pw');
      gateResetRender();
    }
  }

  function gateResetRender() {
    const body = $('#gateBody');
    body.innerHTML =
      `<div class="gate-h">重设本机密码</div>
       <div class="gate-p">这台电脑只有你自己能用，重设不需要旧密码。<b>授权、画板和素材都不会动。</b></div>
       <label class="gate-fld"><span>新密码</span><input id="rPass" type="password" autocomplete="new-password" placeholder="至少 8 位"></label>
       <label class="gate-fld"><span>再输一次</span><input id="rPass2" type="password" autocomplete="new-password"></label>
       <div class="gate-msg" id="gateMsg"></div>
       <button class="gate-btn primary" id="rDo">重设并进入</button>
       <button class="gate-lnk" id="rBack" type="button">返回登录</button>`;
    const p1 = $('#rPass'), p2 = $('#rPass2');
    p1.focus();
    const submit = async () => {
      if ((p1.value || '').length < 8) { gateMsg('密码至少 8 位', 'err'); return; }
      if (p1.value !== p2.value) { gateMsg('两次输的密码不一样', 'err'); return; }
      gateMsg('正在重设…');
      const r = await authPost('reset', { password: p1.value, remember: true });
      if (!r.ok) { gateMsg(r.error, 'err'); return; }
      gateMsg('密码已重设，正在进入…', 'ok');
      enterApp();
    };
    $('#rDo').onclick = submit;
    [p1, p2].forEach(el => el.addEventListener('keydown', e => { if (e.key === 'Enter') submit(); }));
    $('#rBack').onclick = () => gateCheck();
  }

  async function gateCheck() {
    if (gateLoading) return;          // 401 会连着来好几个，别叠着画画
    gateLoading = true;
    try {
      const st = await authState();
      /* 读不到状态（老版本服务端没有这个接口）→ 当作没有门，直接进 */
      if (!st || !st.gate) { enterApp(); return; }
      gateUp = true;
      $('#gate').hidden = false;
      gateRender(st);
    } finally {
      gateLoading = false;
    }
  }

  /* 会话中途过期（比如服务端重启）：接口回 401 才把门拉起来。
     门已经开着就什么都不做 —— 否则后台轮询每 4 秒来一次 401，
     就会每 4 秒把门重画一遍，用户正在输的密码被清空。 */
  const _rawFetch = window.fetch.bind(window);
  window.fetch = async function (...args) {
    const r = await _rawFetch(...args);
    if (r.status === 401) {
      try {
        const j = await r.clone().json();
        if (j && (j.gate || j.error === '需要登录') && !gateUp) { booted = false; gateCheck(); }
      } catch (_) {}
    }
    return r;
  };

  /* 「我的」抽屉 → 账户与授权 */
  async function paintAcc() {
    const st = await authState();
    if (!st) return;
    const lic = st.license;
    $('#accEmail').textContent = st.logged_in
      ? (st.user.name && st.user.name !== st.user.email ? st.user.name + ' · ' + st.user.email : st.user.email)
      : (st.has_account ? '这台电脑的账户还没登录' : '还没建账户');
    $('#accLic').textContent = lic ? (lic.valid ? lic.name + ' · ' + lic.when : (lic.problem || '不可用')) : '未激活';
    $('#accTrial').textContent = st.trial_ok ? ('剩 ' + st.trial.days_left + ' 天')
      : (st.trial && st.trial.expired ? '已结束' : '未开始');
    $('#accHwid').textContent = st.hwid || '—';
    $('#accHwid').classList.add('mono');
  }
  if ($('#accRefresh')) {
    $('#accRefresh').onclick = async () => {
      await paintAcc();
      const m = $('#accMsg');
      m.textContent = '已刷新';
      setTimeout(() => { if (m.textContent === '已刷新') m.textContent = ''; }, 1600);
    };
    $('#accRelogin').onclick = async () => {
      await authPost('logout', {});
      location.reload();
    };
    $('#accResetPw').onclick = async () => {
      sessionStorage.setItem('kl_reset_pw', '1');
      await authPost('logout', {});
      location.reload();
    };
  }

  /* ============================================================ 视频复刻
     参考视频 → 上传 → 自动拆镜（可手工兜底）→ 镜头表确认 → 复用成片流水线排产。
     刻意做成独立模块，不侵入 AW 向导。解析走 /api/rc/*，排产复用 /api/autorun 同款引擎。 */
  const RC = { open: false, step: 0, ref: null, shots: [], originalName: '',
               refId: '', meta: null, analyzing: false, runId: '', pollTimer: null,
               t0: 0, tickTimer: null,
               degraded: '', opts: { ratio: '16:9', videoModel: '', style: '', force: false } };
  const RC_STEPS = [
    { k: 'video', t: '参考视频' }, { k: 'analyze', t: '自动拆镜' },
    { k: 'shots', t: '镜头表' }, { k: 'run', t: '生成排产' }
  ];
  const rcBox = $('#rcWiz');
  const rcBody = $('#rcBody');
  const rcNote = $('#rcNote');
  const rcNext = $('#rcNext');
  const rcPrev = $('#rcPrev');
  const RC_KEY = 'canvas.rc.draft';

  function rcSave() {
    try {
      localStorage.setItem(RC_KEY, JSON.stringify({
        ref: RC.ref, shots: RC.shots, originalName: RC.originalName,
        refId: RC.refId, meta: RC.meta, degraded: RC.degraded, opts: RC.opts }));
    } catch (_) {}
  }
  function rcRestore() {
    try {
      const d = JSON.parse(localStorage.getItem(RC_KEY) || '{}');
      RC.ref = d.ref || null; RC.shots = Array.isArray(d.shots) ? d.shots : [];
      RC.originalName = d.originalName || ''; RC.refId = d.refId || '';
      RC.meta = d.meta || null; RC.degraded = d.degraded || '';
      if (d.opts) RC.opts = Object.assign(RC.opts, d.opts);
    } catch (_) {}
  }
  async function rcFetch(act, payload, method) {
    // 15 秒超时：旧版服务没有这些接口时会一直挂着，不能让按钮卡在「拆镜中…」
    let timer = null;
    const ctrl = (typeof AbortController === 'function') ? new AbortController() : null;
    try {
      timer = setTimeout(() => { if (ctrl) ctrl.abort(); }, 15000);
      const r = await fetch('/api/rc/' + act, {
        method: method || 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: method === 'GET' ? undefined : JSON.stringify(payload || {}),
        signal: ctrl ? ctrl.signal : undefined
      });
      const d = await r.json().catch(() => ({}));
      // HTTP 非 2xx 时也要把真实错误透传出去，别让上层只显示「拆镜启动失败」
      const err = d.error || d.reason || (r.ok ? '' : ('服务返回 HTTP ' + r.status));
      return { ok: r.ok && d.ok !== false, status: r.status, data: d, error: err };
    } catch (e) {
      const aborted = e && (e.name === 'AbortError' || /abort/i.test(String(e)));
      return { ok: false, error: aborted
        ? '请求超时：画布服务还是旧版本，没有视频复刻接口。请重启画布客户端再试。'
        : '连不上本地服务，看看后台程序还在不在' };
    } finally {
      clearTimeout(timer);
    }
  }
  function rcOpen() {
    if (!rcBox) return;
    rcRestore();
    RC.open = true;
    rcBox.classList.add('on');
    rcBox.setAttribute('aria-hidden', 'false');
    if ($('#rcEntry')) $('#rcEntry').style.display = 'none';
    rcRender();
  }
  function rcClose() {
    if (!rcBox) return;
    clearTimeout(RC.pollTimer); clearInterval(RC.tickTimer);
    RC.open = false;
    rcBox.classList.remove('on');
    rcBox.setAttribute('aria-hidden', 'true');
    if ($('#rcEntry')) $('#rcEntry').style.display = '';
  }
  function rcRail() {
    return RC_STEPS.map((s, i) => {
      const cls = i < RC.step ? 'done' : (i === RC.step ? 'on' : '');
      return `<div class="aw-step ${cls}"><span class="n">${i < RC.step ? '✓' : (i + 1)}</span><span class="t">${s.t}</span></div>`;
    }).join('<span class="aw-sep"></span>');
  }
  function rcRender() {
    if (!rcBox) return;
    const rail = $('#rcRail'); if (rail) rail.innerHTML = rcRail();
    if (rcPrev) rcPrev.style.visibility = RC.step > 0 ? 'visible' : 'hidden';
    if (rcNext) rcNext.querySelector('span').textContent =
      RC.step === 0 ? '下一步' : (RC.step === 2 ? '下一步：生成' : (RC.step === 3 ? '开跑' : '下一步'));
    if (rcNote) rcNote.textContent = '';
    const body = rcBody;

    if (RC.step === 0) {
      // 第一步：参考视频（上传 + probe）
      const ref = RC.ref, m = RC.meta;
      body.innerHTML = `<div class="aw-pane">
        <p class="aw-lead">先选一条<b>参考视频</b>。系统会读它的时长、分辨率，再抽帧拆成镜头表。</p>
        <div class="aw-field">
          <div class="rc-dropwrap" id="rcDrop">
            <button type="button" class="aw-drop aw-src" data-rc="pick">
              ${ref ? `<b>${esc(RC.originalName || '参考视频')}</b><span>已就绪 · 点这里换一条</span>`
                    : '<b>点这里选参考视频</b><span>或直接把视频拖进来 · mp4 / mov / webm</span>'}
            </button>
          </div>
          <div style="display:flex;gap:8px;margin-top:8px">
            <button type="button" class="aw-chip aw-drop-go" data-rc="picklib" title="从素材库里挑一条视频，不用重新上传">素材库</button>
            <span class="aw-note" style="align-self:center">已经传过的视频直接从素材库选，别重复上传</span>
          </div>
          ${ref ? `<div class="aw-srcbox"><video src="${esc(ref.url)}" controls playsinline style="max-width:100%;max-height:200px;border-radius:10px"></video></div>` : ''}
          <input type="file" id="rcFile" accept="video/*" hidden>
        </div>
        ${m ? `<p class="aw-lead" style="font-size:11px">${esc(m.width)}×${esc(m.height)} · ${esc(m.duration)} 秒 · ${esc(Math.round((m.size||0)/1048576))} MB${m.fallback ? '（基础模式）' : ''}</p>` : ''}
        <p class="aw-lead" style="font-size:11px">视频只上传到你本机的画布素材库，不会外发。拆镜用你自己配的视觉/文本模型。</p>
      </div>`;
      const fi = $('#rcFile');
      if (fi) fi.addEventListener('change', () => {
        const f = fi.files && fi.files[0]; fi.value = '';
        if (f) rcUploadRef(f);
      });
      // 拖本地视频进来（拖到按钮或整块区域都收）
      const dz = $('#rcDrop');
      if (dz) {
        dz.addEventListener('dragover', e => { e.preventDefault(); dz.classList.add('dragover'); });
        dz.addEventListener('dragleave', () => dz.classList.remove('dragover'));
        dz.addEventListener('drop', e => {
          e.preventDefault(); dz.classList.remove('dragover');
          const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
          if (f) rcUploadRef(f);
        });
      }
    } else if (RC.step === 1) {
      // 第二步：自动拆镜（进度 + 降级入口）
      const sh = RC.shots.length ? `<p class="aw-lead" style="color:#7fd18a">✓ 已拆出 ${RC.shots.length} 镜，可到下一步微调。</p>`
        : (RC.degraded ? `<p class="aw-lead" style="color:#e8b04b">⚠ ${esc(RC.degraded)}</p>
             <p class="aw-lead">没接上视觉模型也没关系——到下一步手工把参考片拆成几镜，一样能跑。</p>`
           : '<p class="aw-lead">点「开始拆镜」，系统会抽帧拼图，再让视觉模型拆出镜头表。这步最慢，耐心等一下。</p>');
      body.innerHTML = `<div class="aw-pane">
        <p class="aw-lead">把参考视频交给模型，自动拆成镜头表。</p>
        <div id="rcProg" class="rc-prog"></div>
        ${sh}
        <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px">
          ${RC.shots.length ? '<button class="aw-chip" data-rc="reanalyze">重新拆镜</button>'
            : `<button class="aw-chip" data-rc="analyze" ${RC.analyzing ? 'disabled' : ''}>${RC.analyzing ? '拆镜中…' : '开始拆镜'}</button>`}
          <button class="aw-chip" data-rc="manual">跳过，手工填</button>
        </div>
      </div>`;
      if (RC.analyzing || RC.shots.length || RC.degraded) rcPaintProg();
    } else if (RC.step === 2) {
      // 第三步：镜头表确认（可编辑）
      const rows = RC.shots.length ? RC.shots.map((s, i) => `
        <div class="rc-shot">
          <span class="rc-shot-n">#${i + 1}</span>
          <div class="rc-shot-meta">${esc(s.shot_type || '')} ${s.t0 != null ? '· ' + esc(s.t0) + '–' + esc(s.t1) + 's' : ''}</div>
          <textarea class="aw-ta rc-shot-ta" data-rc-shot="${i}" style="min-height:56px" placeholder="这一镜拍了什么">${esc(s.desc || '')}</textarea>
          <button class="aw-chip" data-rc="delsht" data-i="${i}" title="删掉这一镜">✕</button>
        </div>`).join('') : '<p class="aw-lead">还没有镜头。点下面「加一镜」，手工把参考片拆成几段。</p>';
      body.innerHTML = `<div class="aw-pane">
        <p class="aw-lead">这是要生成的镜头表。画面描述可以直接改——改完就是新片的剧本。</p>
        <div id="rcShots">${rows}</div>
        <div style="display:flex;gap:8px;align-items:center;margin-top:8px">
          <button class="aw-chip" data-rc="addsht">+ 加一镜</button>
          <button class="aw-chip" data-rc="toscene">存到画布</button>
          <span class="aw-note" style="align-self:center">共 ${RC.shots.length} 镜</span>
        </div>
      </div>`;
    } else {
      // 第四步：生成排产
      const opts = RC.opts;
      body.innerHTML = `<div class="aw-pane">
        <p class="aw-lead">用 <b>${RC.shots.length}</b> 个镜头生成同款新片。镜头表直接进成片流水线，接尾帧、分级、多版候选全部沿用。</p>
        <div class="aw-field">
          <label class="rc-lb">画幅</label>
          <select class="aw-sel" data-rc-opt="ratio">
            <option value="16:9" ${opts.ratio === '16:9' ? 'selected' : ''}>16:9 横屏</option>
            <option value="9:16" ${opts.ratio === '9:16' ? 'selected' : ''}>9:16 竖屏</option>
          </select>
        </div>
        <div class="aw-field">
          <label class="rc-lb">视频模型（留空用默认）</label>
          <input class="aw-inp" data-rc-opt="videoModel" value="${esc(opts.videoModel)}" placeholder="如 MiniMax-H3-Fast">
        </div>
        <div class="aw-field">
          <label class="rc-lb">风格提示词（可选，追加到每镜）</label>
          <input class="aw-inp" data-rc-opt="style" value="${esc(opts.style)}" placeholder="如 电影感 / 冷色调 / 手持纪实">
        </div>
        <p class="aw-lead" style="font-size:11px">点「开跑」后会真实排队生成、消耗积分；可在右下角 HUD 看进度、随时取消。重复点同一份镜头表不会二次排产。</p>
        <div id="rcRunProgress" class="rc-prog"></div>
      </div>`;
    }
  }

  const RC_PROG_STEPS = [
    ['probe', '读取视频'], ['frames', '抽帧拼图'],
    ['vision', '视觉拆镜'], ['plan', '生成镜头表']
  ];
  function rcPaintProg() {
    const box = $('#rcProg'); if (!box) return;
    box.innerHTML =
      `<div class="rc-prog-head">
         <div class="rc-prog-bar"><span id="rcProgFill"></span></div>
         <span class="rc-prog-pct" id="rcProgPct">0%</span>
         <span class="rc-prog-time" id="rcProgTime">0s</span>
       </div>` +
      RC_PROG_STEPS.map(([k, t]) =>
        `<div class="rc-prog-row wait" data-step="${k}">
           <i></i><span class="rc-step-name">${t}</span>
           <span class="rc-step-state" data-state>等待</span>
         </div>`).join('') +
      `<div class="rc-prog-detail" id="rcProgDetail"></div>`;
    if (!RC.t0) RC.t0 = Date.now();
    rcTickTimer();
  }
  function rcTickTimer() {
    clearInterval(RC.tickTimer);
    RC.tickTimer = setInterval(() => {
      const el = $('#rcProgTime');
      if (!el) { clearInterval(RC.tickTimer); return; }
      el.textContent = Math.max(1, Math.round((Date.now() - (RC.t0 || Date.now())) / 1000)) + 's';
    }, 1000);
  }
  function rcSetProg(prog) {
    if (!prog) return;
    const label = { wait: '等待', run: '进行中', done: '✓ 完成' };
    (prog.steps || []).forEach(s => {
      const row = document.querySelector('#rcProg [data-step="' + s.k + '"]');
      if (!row) return;
      row.className = 'rc-prog-row ' + (s.s || 'wait');
      const st = row.querySelector('[data-state]');
      if (st) st.textContent = label[s.s] || '等待';
      if (s.d) row.title = s.d;
      // 失败：这一步标红并显示原因
      if (prog.state === 'failed' && prog.failed_stage === s.k) {
        row.className = 'rc-prog-row fail';
        if (st) st.textContent = '✕ 失败';
      }
    });
    const fill = $('#rcProgFill'); if (fill) fill.style.width = (prog.pct || 0) + '%';
    const pct = $('#rcProgPct'); if (pct) pct.textContent = (prog.pct || 0) + '%';
    const det = $('#rcProgDetail');
    if (det) det.textContent = (prog.state === 'failed' ? '✕ ' : '') + (prog.detail || prog.cur || '');
    const note = $('#rcNote');
    if (note && prog.cur) note.textContent = prog.cur;
  }

  async function rcUploadRef(f) {
    if (!f.type.startsWith('video/')) { toast('请选视频文件'); return; }
    toast('正在上传参考视频…');
    const made = await uploadFiles([f], centerWorld());
    const n = made && made[0];
    if (!n || !n.src) { toast('上传失败：画布服务没连上，请确认客户端已启动'); return; }
    RC.ref = { url: n.src, size: n.size || f.size };
    RC.originalName = f.name;
    RC.refId = n.name || f.name;
    RC.shots = []; RC.degraded = ''; RC.meta = null;
    rcSave(); rcRender();
    // 读元信息（失败不影响继续，只是少显示一行）
    const res = await rcFetch('probe', { name: RC.refId });
    if (res.ok && res.data && res.data.ok) {
      RC.meta = res.data; rcSave(); rcRender();
    }
    toast('参考视频已就绪');
  }

  function rcPickFromLib() {
    if (typeof openLib !== 'function') { toast('素材库还没就绪'); return; }
    openLib({
      pick: {
        type: 'video',
        tip: '只显示视频 · 单击选中，双击直接用',
        onDone: items => {
          const it = (items || []).find(x => x && x.type === 'video');
          if (!it) { toast('请选一条视频'); return; }
          RC.ref = { url: it.url, size: it.size };
          RC.originalName = it.name;
          RC.refId = it.name;
          RC.shots = []; RC.degraded = ''; RC.meta = null; RC.step = 0;
          rcSave(); rcRender();
          toast('已从素材库选到：' + it.name);
          rcFetch('probe', { name: it.name }).then(res => {
            if (res.ok && res.data && res.data.ok) { RC.meta = res.data; rcSave(); rcRender(); }
          });
        }
      }
    });
  }

  async function rcStartAnalyze(force) {
    if (!RC.refId) { toast('先选一条参考视频'); return; }
    RC.analyzing = true; RC.shots = []; RC.degraded = '';
    RC.t0 = Date.now();
    rcRender();
    // 提交后立刻显示「进行中」，别让用户对着四个灰点干等
    rcSetProg({ pct: 5, cur: '提交中…', detail: '正在提交拆镜任务',
      steps: [{ k: 'probe', s: 'run', d: '准备读取视频' }] });
    const res = await rcFetch('analyze', { name: RC.refId, force: !!force });
    if (!res.ok || !res.data.ok) {
      RC.analyzing = false; clearInterval(RC.tickTimer);
      RC.degraded = res.error || (res.data && res.data.error) || '拆镜启动失败';
      rcRender();
      rcSetProg({ state: 'failed', failed_stage: 'probe', pct: 0, cur: '启动失败',
        detail: RC.degraded, steps: [
          { k: 'probe', s: 'run', d: RC.degraded },
          { k: 'frames', s: 'wait', d: '' }, { k: 'vision', s: 'wait', d: '' },
          { k: 'plan', s: 'wait', d: '' }] });
      toast(RC.degraded); return;
    }
    // 命中缓存直接回填
    if (res.data.cached) {
      RC.analyzing = false; clearInterval(RC.tickTimer);
      RC.shots = res.data.shots || []; RC.meta = res.data.meta || RC.meta;
      RC.degraded = res.data.degraded ? (res.data.reason || '视觉模型不可用，请手工填') : '';
      rcSave(); rcRender();
      // 缓存命中也把进度条画成全完成，别停在 0%/等待让人以为没跑
      rcSetProg({ pct: 100, cur: '已读出缓存', steps: RC_PROG_STEPS.map(([k]) => ({ k, s: 'done', d: '' })) });
      toast('已读出上次拆好的镜头表');
      return;
    }
    RC.runId = res.data.run_id;
    rcPollAnalyze();
  }

  function rcPollAnalyze() {
    clearTimeout(RC.pollTimer);
    RC.pollTimer = setTimeout(async () => {
      const res = await rcFetch('status', { run_id: RC.runId }, 'GET');
      if (res.ok && res.data) {
        const st = res.data.state;
        if (st === 'done' || st === 'failed') {
          RC.analyzing = false; clearInterval(RC.tickTimer);
          const r = res.data.result || {};
          if (st === 'done') {
            RC.shots = r.shots || []; RC.meta = r.meta || RC.meta;
            RC.degraded = r.degraded ? (r.reason || '视觉模型不可用，请手工填') : '';
          } else {
            RC.degraded = res.data.error || '拆镜失败，可手工填';
          }
          rcSave(); rcRender();
          // 重绘后进度条被重建，把终态再画一遍（完成全绿 / 失败标红）
          rcSetProg(res.data);
          toast(st === 'done'
            ? (RC.degraded ? '拆镜降级了，下一步可手工填' : '拆镜完成：' + RC.shots.length + ' 镜')
            : '拆镜失败：' + RC.degraded);
          return;
        }
        rcSetProg(res.data);
      }
      rcPollAnalyze();
    }, 1200);
  }

  async function rcRunJobs() {
    if (!RC.shots.length) { toast('镜头表是空的'); return; }
    const key = 'rc:ph:' + (RC.refId || '') + ':' + RC.shots.length + ':' +
                RC.shots.map(s => (s.desc || '').slice(0, 20)).join('|');
    const planHash = Array.from(key).reduce((h, c) => ((h * 31 + c.charCodeAt(0)) | 0), 7).toString(36);
    toast('正在提交排产…');
    const res = await rcFetch('start', {
      b: boardId,
      shots: RC.shots, ratio: RC.opts.ratio, videoModel: RC.opts.videoModel,
      style: RC.opts.style, force: RC.opts.force, plan_hash: planHash
    });
    if (!res.ok || !res.data.ok) { toast((res.data && res.data.error) || '排产失败'); return; }
    RC.runId = res.data.run_id;
    toast(res.data.duplicate ? '同一份镜头表已排过，跳过' : '已入队 ' + res.data.queued + ' 镜，右下角看进度');
    const box = $('#rcRunProgress');
    if (box) box.innerHTML = '<div class="rc-run-ok">✓ 已提交，任务在右下角 HUD 里跑</div>';
    rcSave();
  }

  async function rcSaveToScene() {
    if (!RC.ref) return;
    const at = centerWorld();
    const refNode = addNode({ type: 'video', name: '复刻参考 · ' + (RC.originalName || '参考视频'),
      src: RC.ref.url, size: RC.ref.size,
      x: Math.round(at.x), y: Math.round(at.y), w: 360, h: 240, refs: [] }, { noSelect: true });
    RC.shots.forEach((s, i) => {
      addNode({ type: 'note', name: '复刻镜头 #' + (i + 1), text: s.desc || '（待填画面）',
        x: Math.round(at.x + 400), y: Math.round(at.y + i * 150), w: 360, h: 120, refs: [refNode.id] }, { noSelect: true });
    });
    commit(); scheduleSave(); syncAll();
    toast('已存到画布：参考视频 + ' + RC.shots.length + ' 个镜头');
  }

  if (rcBox) {
    if ($('#rcEntry')) $('#rcEntry').onclick = rcOpen;
    if ($('#rcClose')) $('#rcClose').onclick = rcClose;
    const mask = rcBox.querySelector('[data-rc="mask"]');
    if (mask) mask.onclick = rcClose;
    if (rcPrev) rcPrev.onclick = () => {
      clearTimeout(RC.pollTimer); RC.analyzing = false;
      if (RC.step > 0) { RC.step--; rcSave(); rcRender(); }
    };
    if (rcNext) rcNext.onclick = () => {
      if (RC.step === 0 && !RC.ref) { toast('先选一条参考视频'); return; }
      if (RC.step === 1 && !RC.shots.length) { toast('还没有镜头；拆镜或点「跳过，手工填」'); return; }
      if (RC.step === 2 && !RC.shots.length) { toast('至少加一镜'); return; }
      if (RC.step === 3) { rcRunJobs(); return; }
      RC.step++; rcSave(); rcRender();
    };
    rcBody.addEventListener('click', e => {
      const b = e.target.closest('[data-rc]');
      if (b) {
        const a = b.dataset.rc;
        if (a === 'pick') { const fi = $('#rcFile'); if (fi) fi.click(); return; }
        if (a === 'picklib') { rcPickFromLib(); return; }
        if (a === 'analyze') { rcStartAnalyze(false); return; }
        if (a === 'reanalyze') { rcStartAnalyze(true); return; }
        if (a === 'manual') { RC.degraded = ''; RC.step = 2; rcSave(); rcRender(); return; }
        if (a === 'addsht') { RC.shots.push({ desc: '', t0: 0, t1: 5, dur: 5, shot_type: '' }); rcSave(); rcRender(); return; }
        if (a === 'delsht') { RC.shots.splice(+b.dataset.i, 1); rcSave(); rcRender(); return; }
        if (a === 'toscene') { rcSaveToScene(); return; }
      }
    });
    rcBody.addEventListener('input', e => {
      const t = e.target.closest('[data-rc-shot]');
      if (t) { RC.shots[+t.dataset.rcShot].desc = t.value; rcSave(); return; }
      const o = e.target.closest('[data-rc-opt]');
      if (o) { RC.opts[o.dataset.rcOpt] = o.value; rcSave(); }
    });
    rcBody.addEventListener('change', e => {
      const o = e.target.closest('[data-rc-opt]');
      if (o) { RC.opts[o.dataset.rcOpt] = o.value; rcSave(); }
    });
  }

  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && RC.open) rcClose();
  });

  gateCheck();
})();
