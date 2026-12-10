/* ============================================================
   酷联画布免费版 · 首次配置向导 + 维护面板
   ------------------------------------------------------------
   画布本身不带模型。第一次打开时让用户接自己的接口：
     视频模型（必填） / 图片模型（必填） / 文本模型（可选）
   预设表直接用服务端 /api/providers 里那份 PRESETS（和「设置 → 模型」
   的「添加」面板同一张表，两边不会走偏）：点一下就把名称、协议、
   接口地址、模型名、高级映射全填好，用户只需要粘 Key。
   保存走的就是 /api/providers，配完这里在设置页里也能继续改。
   ============================================================ */
(() => {
  'use strict';

  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));

  const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  const ORDER = ['video', 'image', 'text'];
  const KIND_LABEL = { video: '视频模型', image: '图片模型', text: '文本模型' };
  const KIND_K = { video: 'video', image: 'image', text: 'agent' };   /* 服务端把文本叫 agent */
  const KIND_NOTE = {
    video: '生成视频节点',
    image: '生成图片节点 / 视频首帧',
    text: '提示词润色，暂时用不到可以跳过'
  };

  let PRESETS = [];
  let PROTOS = [];
  let STATE = null;
  let maskEl = null;
  let maintEl = null;
  const data = {};            /* kind -> {id,name,vendor,proto,base,key,model,models[],cfg,preset} */
  ORDER.forEach(k => {
    data[k] = { id: '', name: '', vendor: '', proto: 'openai', base: '', key: '',
                model: '', models: [], cfg: {}, preset: '' };
  });

  async function api(path, body, method) {
    const r = await fetch(path, {
      method: method || (body ? 'POST' : 'GET'),
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
      cache: 'no-store'
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error((j && j.error) || ('HTTP ' + r.status));
    return j;
  }

  /* ---------------- 预设 ---------------- */
  const presetsOf = k => PRESETS.filter(p => p.kind === KIND_K[k]);
  const protosOf = k => PROTOS.filter(p => !p.kinds || !p.kinds.length || p.kinds.includes(KIND_K[k]));

  function applyPreset(k, pid) {
    const p = PRESETS.find(x => x.id === pid);
    const d = data[k];
    if (!p) { d.preset = ''; return; }
    d.preset = p.id;
    d.name = p.name;
    d.vendor = p.vendor || '';
    d.proto = p.proto || 'openai';
    d.base = p.base || '';
    d.models = (p.models || []).slice(0, 8);
    d.model = d.models[0] || '';
    d.cfg = p.cfg ? JSON.parse(JSON.stringify(p.cfg)) : {};
    paintSection(k);
  }

  function paintSection(k) {
    const sec = maskEl && maskEl.querySelector(`[data-sec="${k}"]`);
    if (!sec) return;
    const d = data[k];
    $$('[data-preset]', sec).forEach(b => b.classList.toggle('on', b.dataset.preset === d.preset));
    const set = (f, v) => { const el = sec.querySelector(`[data-f="${f}"]`); if (el && el.value !== v) el.value = v; };
    set('name', d.name);
    set('base', d.base);
    set('model', d.model);
    const sel = sec.querySelector('[data-f="proto"]');
    if (sel && sel.value !== d.proto && $$('option', sel).some(o => o.value === d.proto)) sel.value = d.proto;
    const cfg = sec.querySelector('[data-f="cfg"]');
    if (cfg) cfg.value = Object.keys(d.cfg || {}).length ? JSON.stringify(d.cfg, null, 2) : '';
    const adv = sec.querySelector('[data-adv]');
    const tag = sec.querySelector('[data-advtag]');
    if (tag) tag.textContent = Object.keys(d.cfg || {}).length ? '已配置' : '可选';
    if (adv) {
      adv.classList.toggle('wide', d.proto === 'custom');
      if (d.proto === 'custom' && Object.keys(d.cfg || {}).length) adv.open = true;
    }
    const mb = sec.querySelector('[data-models]');
    if (mb) {
      mb.innerHTML = (d.models || []).map(m =>
        `<button type="button" data-model="${esc(m)}" class="${m === d.model ? 'on' : ''}">${esc(m)}</button>`).join('');
      mb.classList.toggle('empty', !(d.models || []).length);
    }
    paintHint(k);
  }

  const HINT = {
    relay: '中转站一般不用填高级项。换线路时只改上面的接口地址。',
    minimax: 'MiniMax 官方要填 GroupId：{"group_id":"1234567"}，不填会在提交时被拒。',
    ark: '方舟不用填高级项。模型名填推理接入点 ID（ep- 开头）或模型 ID。',
    dashscope: '通义一般不用填。海外区要在高级里加指定的域名请求头。',
    kling: '可灵的 AK/SK 写在 Key 栏（access_key:secret_key），也能写在高级里。',
    openai: 'OpenAI 兼容一般不用填。需要额外请求头时写在这里。',
    custom: '自定义映射：submit（怎么发）+ poll（怎么查）。占位符：{prompt} {model} {duration} '
      + '{ratio} {quality} {size} {images} {task_id}。生图站按画幅给尺寸就加 "size_map"。'
  };

  function paintHint(k) {
    const sec = maskEl && maskEl.querySelector(`[data-sec="${k}"]`);
    if (!sec) return;
    const proto = data[k].proto;
    const h = sec.querySelector('[data-hint]');
    if (h) h.textContent = HINT[proto] || '';
  }

  /* ---------------- 首次向导 ---------------- */
  function sectionHtml(k) {
    const req = k !== 'text';
    const opts = protosOf(k).map(p => `<option value="${esc(p.k)}">${esc(p.label)}</option>`).join('');
    const chips = presetsOf(k).map(p =>
      `<button type="button" data-preset="${esc(p.id)}">${esc(p.name)}</button>`).join('');
    return `
    <div class="fw-sec" data-sec="${k}">
      <div class="fw-sec-hd">
        <span class="fw-sec-t">${KIND_LABEL[k]}</span>
        <span class="${req ? 'fw-req' : 'fw-opt'}">${req ? '必填' : '可选'}</span>
        <span class="fw-sec-note">${KIND_NOTE[k]}</span>
      </div>
      <div class="fw-chips" data-presets="${k}">${chips || '<span class="fw-chips-empty">没有可用预设，直接手填</span>'}</div>
      <div class="fw-grid">
        <label class="fw-fld"><span>名称 <em>自己认得出就行</em></span>
          <input data-f="name" maxlength="40" spellcheck="false" placeholder="例如 我的中转站"></label>
        <label class="fw-fld"><span>协议 <em>决定请求怎么发</em></span>
          <select data-f="proto">${opts}</select></label>
        <label class="fw-fld wide"><span>接口地址 <em>一般以 /v1 结尾</em></span>
          <input data-f="base" spellcheck="false" autocomplete="off" placeholder="https://你的接口地址/v1"></label>
        <label class="fw-fld wide"><span>API Key</span>
          <input data-f="key" type="password" spellcheck="false" autocomplete="off" placeholder="粘贴 Key"></label>
        <label class="fw-fld"><span>模型名 <em>照抄接口方给的写法</em></span>
          <input data-f="model" spellcheck="false" autocomplete="off" placeholder="模型名"></label>
        <div class="fw-fld"><span>常用模型 <em>点一下填进去</em></span>
          <div class="fw-chips sm" data-models="${k}"></div></div>
      </div>
      <details class="fw-adv" data-adv="${k}">
        <summary>高级 · 请求映射<span data-advtag="${k}">可选</span></summary>
        <div class="fw-adv-hint" data-hint="${k}"></div>
        <textarea data-f="cfg" spellcheck="false" placeholder="{}"></textarea>
      </details>
      <div class="fw-sec-ft">
        <span class="fw-msg" data-msg="${k}"></span>
        <button class="fw-btn" data-test="${k}" type="button">测试连接</button>
      </div>
    </div>`;
  }

  async function loadCatalog() {
    try {
      const d = await api('/api/providers');
      PRESETS = Array.isArray(d.presets) ? d.presets : [];
      PROTOS = Array.isArray(d.protos) ? d.protos : [];
    } catch (_) {
      PRESETS = [];
      PROTOS = [{ k: 'openai', label: 'OpenAI 兼容', kinds: ['image', 'agent'] },
                { k: 'relay', label: '中转站', kinds: ['video'] }];
    }
  }

  function buildWizard() {
    const ver = (STATE && STATE.version) || '1.1';
    const mask = document.createElement('div');
    mask.className = 'fw-mask';
    mask.innerHTML = `
      <div class="fw-card" role="dialog" aria-modal="true" aria-label="首次配置">
        <div class="fw-head">
          <div class="fw-brand">
            <span class="fw-logo">酷</span>
            <span class="fw-name">酷联画布免费版</span>
            <span class="fw-badge">v${esc(ver)} · 首次配置</span>
          </div>
          <h1 class="fw-title">先接上你自己的模型</h1>
          <p class="fw-sub">画布不卖模型、也不带任何内置 Key。下面每一块挑个预设，填上你的 Key 就能用；
            Key 只存在这台电脑的 <b>data\\providers.json</b> 里，不会上传到任何地方。</p>
        </div>
        <div class="fw-body">${ORDER.map(sectionHtml).join('')}</div>
        <div class="fw-foot">
          <span class="fw-tip">视频和图片两类必须能用才能开始生成；文本模型可以以后再配。</span>
          <button class="fw-skip" id="fwSkip" type="button">先逛逛，稍后配置</button>
          <button class="fw-go" id="fwGo" type="button">保存并开始使用</button>
        </div>
      </div>`;
    document.body.appendChild(mask);
    maskEl = mask;

    mask.addEventListener('input', e => {
      const f = e.target.closest('[data-f]');
      if (!f) return;
      const k = f.closest('[data-sec]').dataset.sec;
      const fld = f.dataset.f;
      if (fld === 'cfg') {
        const txt = f.value.trim();
        if (!txt) { data[k].cfg = {}; paintSection(k); return; }
        try {
          const obj = JSON.parse(txt);
          if (obj && typeof obj === 'object' && !Array.isArray(obj)) data[k].cfg = obj;
          msg(k, '');
        } catch (_) { msg(k, '高级映射不是合法 JSON，先别保存这一块', 'err'); }
        const tag = mask.querySelector(`[data-advtag="${k}"]`);
        if (tag) tag.textContent = txt ? '已配置' : '可选';
        return;
      }
      data[k][fld] = f.value.trim();
      if (fld === 'model') {
        $$('[data-models] button', mask.querySelector(`[data-sec="${k}"]`))
          .forEach(b => b.classList.toggle('on', b.dataset.model === f.value.trim()));
      }
    });

    mask.addEventListener('click', e => {
      const p = e.target.closest('[data-preset]');
      if (p) { applyPreset(p.closest('[data-sec]').dataset.sec, p.dataset.preset); return; }
      const m = e.target.closest('[data-model]');
      if (m) {
        const k = m.closest('[data-sec]').dataset.sec;
        data[k].model = m.dataset.model;
        const inp = mask.querySelector(`[data-sec="${k}"] [data-f="model"]`);
        if (inp) inp.value = m.dataset.model;
        $$('[data-models] button', m.closest('[data-models]'))
          .forEach(b => b.classList.toggle('on', b === m));
      }
    });

    mask.addEventListener('change', e => {
      const f = e.target.closest('[data-f="proto"]');
      if (!f) return;
      const k = f.closest('[data-sec]').dataset.sec;
      data[k].proto = f.value;
      paintSection(k);
    });

    $$('[data-test]', mask).forEach(btn => btn.addEventListener('click', () => testBlock(btn.dataset.test, btn)));
    $('#fwSkip').addEventListener('click', skip);
    $('#fwGo').addEventListener('click', saveAll);

    ORDER.forEach(k => paintSection(k));
    setTimeout(() => {
      const f = mask.querySelector('[data-sec="video"] [data-f="base"]');
      if (f && !f.value) f.focus();
    }, 80);
  }

  function msg(k, text, cls) {
    const el = maskEl && maskEl.querySelector(`[data-msg="${k}"]`);
    if (!el) return;
    el.textContent = text || '';
    el.className = 'fw-msg' + (cls ? ' ' + cls : '');
  }

  function fail(k, text, quiet) {
    if (!quiet) msg(k, text, 'err');
    return false;
  }

  function fieldsOk(k, quiet) {
    const d = data[k];
    const need = k !== 'text';
    const missing = [];
    if (!d.base) missing.push('接口地址');
    else if (!/^https?:\/\//i.test(d.base)) return fail(k, '接口地址要以 http:// 或 https:// 开头', quiet);
    if (!d.key) missing.push('API Key');
    if (!d.model) missing.push('模型名');
    if (missing.length && need) return fail(k, '还差：' + missing.join(' / '), quiet);
    return missing.length === 0;
  }

  async function saveBlock(k) {
    const d = data[k];
    if (!fieldsOk(k)) throw new Error(KIND_LABEL[k] + '还没填完');
    if (!d.id) d.id = 'f' + k.charAt(0) + '_' + Date.now().toString(36);
    const models = (d.models || []).slice();
    if (d.model && models.indexOf(d.model) < 0) models.unshift(d.model);
    const body = {
      action: 'save',
      item: {
        id: d.id, kind: KIND_K[k], name: d.name || ('我的' + KIND_LABEL[k]),
        vendor: d.vendor || '', base: d.base, key: d.key, model: d.model,
        models: models.slice(0, 8), proto: d.proto, cfg: d.cfg || {}, enabled: true
      }
    };
    return api('/api/providers', body);
  }

  async function testBlock(k, btn) {
    if (!fieldsOk(k)) return;
    const d = data[k];
    btn.disabled = true;
    const old = btn.textContent;
    btn.textContent = '测试中…';
    msg(k, '正在连接，只读模型列表，不扣费…', '');
    try {
      await saveBlock(k);
      const j = await api('/api/providers', { action: 'test', id: d.id });
      const n = ((j.state || {}).items || []).length;
      msg(k, (j.msg || (j.ok ? '连通' : '连不上')) + (j.ok ? '（已保存这一条）' : ''), j.ok ? 'ok' : 'err');
      if (j.ok && j.state) {
        const it = (j.state.items || []).find(x => x.id === d.id);
        if (it && it.base && it.base !== d.base) {
          d.base = it.base;
          const inp = maskEl.querySelector(`[data-sec="${k}"] [data-f="base"]`);
          if (inp) inp.value = it.base;
        }
        if (!n) msg(k, '连上了，但没读到模型', 'err');
      }
    } catch (e) {
      msg(k, String(e.message || e), 'err');
    } finally {
      btn.disabled = false;
      btn.textContent = old;
    }
  }

  async function markSeen(configured) {
    try { await api('/api/free/seen', { configured: !!configured }); } catch (_) {}
  }

  function closeWizard() {
    if (!maskEl) return;
    maskEl.style.transition = 'opacity .18s ease';
    maskEl.style.opacity = '0';
    const el = maskEl;
    maskEl = null;
    setTimeout(() => { if (el.parentNode) el.parentNode.removeChild(el); }, 200);
  }

  async function skip() {
    await markSeen(false);
    closeWizard();
    paintEntry();      /* 没配模型：顶栏留一个「配置模型」的常驻入口，别让人找不到 */
  }

  async function saveAll() {
    const btn = $('#fwGo');
    const miss = ['video', 'image'].filter(k => !fieldsOk(k, true));
    if (miss.length) {
      miss.forEach(k => fieldsOk(k));
      msg(miss[0], '视频模型和图片模型都要填完整才能开始；实在没有可以先「先逛逛」', 'err');
      const bad = maskEl.querySelector(`[data-sec="${miss[0]}"]`);
      if (bad) bad.scrollIntoView({ block: 'center', behavior: 'smooth' });
      return;
    }
    btn.disabled = true;
    btn.textContent = '正在保存…';
    try {
      await saveBlock('video');
      await saveBlock('image');
      const t = data.text;      /* 文本模型：三项齐了才存，缺一项当没配 */
      if (t.base && t.key && t.model) await saveBlock('text');
      await markSeen(true);
      btn.textContent = '已保存，正在载入…';
      location.reload();
    } catch (e) {
      msg('video', '保存失败：' + String(e.message || e), 'err');
      btn.disabled = false;
      btn.textContent = '保存并开始使用';
    }
  }

  /* ---------------- 顶栏入口 + 维护面板 ---------------- */
  function ensureEntry() {
    let b = $('#klFreeEntry');
    if (b) return b;
    /* 放在顶栏右簇「导出」旁边 —— 左侧竖条那一列是固定宽度图标，塞不下文字标签 */
    const anchor = $('.topbar #btnExport') || $('.topbar .tb-r');
    if (!anchor) return null;
    b = document.createElement('button');
    b.id = 'klFreeEntry';
    b.className = 'chip kl-free-entry';
    b.type = 'button';
    anchor.parentNode.insertBefore(b, anchor.nextSibling);
    b.addEventListener('click', () => {
      if (STATE && STATE.configured) openMaint();
      else openWizard();
    });
    return b;
  }

  function paintEntry() {
    const b = ensureEntry();
    if (!b || !STATE) return;
    const c = STATE.counts || {};
    const ok = STATE.configured;
    const n = (c.video || 0) + (c.image || 0) + (c.text || 0);
    b.classList.toggle('warn', !ok);
    b.innerHTML = ok
      ? '<span class="kle-dot ok"></span><span class="kle-tx">v' + esc(STATE.version || '1.1') + '</span>'
      : '<span class="kle-dot"></span><span class="kle-tx">配置模型</span>';
    b.title = ok
      ? '已接上 ' + n + ' 条模型线路 · 点开维护（备份 / 恢复 / 清空）'
      : '还没接模型：点这里配置视频和图片模型';
  }

  async function refreshState() {
    try { STATE = await api('/api/free/state'); } catch (_) {}
    paintEntry();
    return STATE;
  }

  async function openWizard() {
    if (maskEl) return;
    closeMaint();
    await loadCatalog();
    buildWizard();
  }

  function closeMaint() {
    if (maintEl && maintEl.parentNode) maintEl.parentNode.removeChild(maintEl);
    maintEl = null;
  }

  function openMaint() {
    closeMaint();
    const ver = (STATE && STATE.version) || '1.1';
    const c = (STATE && STATE.counts) || {};
    const el = document.createElement('div');
    el.className = 'fw-mask';
    el.innerHTML = `
      <div class="fw-card km-card" role="dialog" aria-modal="true" aria-label="免费版维护">
        <div class="fw-head">
          <div class="fw-brand">
            <span class="fw-logo">酷</span>
            <span class="fw-name">酷联画布免费版</span>
            <span class="fw-badge">v${esc(ver)}</span>
          </div>
          <h1 class="fw-title">模型与配置</h1>
          <p class="fw-sub">现在接了 ${c.video || 0} 条视频、${c.image || 0} 条图片、${c.text || 0} 条文本线路。
            换电脑、重装前先导出一份备份，回来一导入就全好了。</p>
        </div>
        <div class="fw-body">
          <div class="km-list">
            <div class="km-row" data-a="add"><b>添加 / 修改模型</b><span>和「设置 → 模型」是同一份配置</span></div>
            <div class="km-row" data-a="export"><b>备份配置</b><span>下载一个 json，里面含 Key，自己保管好</span></div>
            <div class="km-row" data-a="import"><b>恢复配置</b><span>选之前导出的 json，覆盖当前模型配置</span></div>
            <div class="km-row danger" data-a="reset"><b>清空配置</b><span>只清模型、Key 和向导记录；画板与素材不动</span></div>
          </div>
          <div class="km-note">数据位置：exe 旁边的 <b>data</b> 与 <b>media</b> 文件夹。整个文件夹拷到新电脑就搬走了全部作品与配置。</div>
          <div class="fw-msg" id="kmMsg"></div>
        </div>
        <div class="fw-foot">
          <span class="fw-tip">免费版不提供自动成片、视频复刻与画布智能体。</span>
          <button class="fw-skip" id="kmClose" type="button">关闭</button>
        </div>
      </div>`;
    document.body.appendChild(el);
    maintEl = el;

    const say = (t, cls) => {
      const m = el.querySelector('#kmMsg');
      if (m) { m.textContent = t; m.className = 'fw-msg' + (cls ? ' ' + cls : ''); }
    };

    el.addEventListener('click', async e => {
      const row = e.target.closest('[data-a]');
      if (!row) return;
      const a = row.dataset.a;
      if (a === 'add') { closeMaint(); openWizard(); return; }
      if (a === 'export') {
        say('正在打包…');
        try {
          location.href = '/api/free/export';
          setTimeout(() => say('已开始下载，文件名带当天日期', 'ok'), 400);
        } catch (_) { say('下载失败，可用浏览器打开控制台看原因', 'err'); }
        return;
      }
      if (a === 'import') {
        const inp = document.createElement('input');
        inp.type = 'file';
        inp.accept = '.json,application/json';
        inp.addEventListener('change', async () => {
          const f = inp.files && inp.files[0];
          if (!f) return;
          say('正在导入…');
          try {
            const pack = JSON.parse(await f.text());
            await api('/api/free/import', pack);
            say('导入成功，正在刷新…', 'ok');
            await refreshState();
            setTimeout(() => location.reload(), 700);
          } catch (err) { say('导入失败：' + String(err.message || err), 'err'); }
        });
        inp.click();
        return;
      }
      if (a === 'reset') {
        if (!confirm('清空所有模型配置和 Key？\n\n画板、素材、生成历史都不会动；清完会重新弹一次配置向导。')) return;
        if (!confirm('再确认一次：Key 会被删掉，需要重新填。')) return;
        say('正在清空…');
        try {
          await api('/api/free/reset', { confirm: true });
          say('已清空，正在刷新…', 'ok');
          setTimeout(() => location.reload(), 700);
        } catch (err) { say('清空失败：' + String(err.message || err), 'err'); }
      }
    });
    el.querySelector('#kmClose').addEventListener('click', closeMaint);
  }

  /* ---------------- 启动 ---------------- */
  async function init() {
    const st = await refreshState();
    if (!st) return;
    if (st.configured) {           /* 已经是配好的（或整目录拷过来的）：不弹 */
      try { await api('/api/free/seen', { configured: true }); } catch (_) {}
      return;
    }
    if (st.seen) return;           /* 上次选了「先逛逛」，不再打扰，顶栏入口还在 */
    await openWizard();
  }

  /* 画布先把自己的画板、节点恢复完，再弹配置，免得抢焦点 */
  setTimeout(init, 700);

  window.KLFree = {
    openSetup: openWizard,
    openMaint: openMaint,
    state: () => refreshState()
  };
})();
