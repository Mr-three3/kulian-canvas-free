/* ============================================================
   提示词优化 · 规则引擎
   ------------------------------------------------------------
   全部本地跑：不联网、不调模型、不花积分。
   规则来源 = h3-prompt-writing 技能（T2VA / I2VA / FL2VA / L2VA / Ref2VA）
     · 字段名与顺序固定：integrated_multimodal_description
                          overall_soundscape
                          non_diegetic_music
     · 参考模式固定六段：subject_definitions / summary / retention_analysis
                        / detailed_description / overall_soundscape
                        / non_diegetic_music
     · 时长必须与请求的 4–15 秒对齐
     · 参考标签统一写成 <Picture 1> / <Video 1> / <Audio 1>

   【想自己加一种优化方式？】
   在文件最下面 PROMPT_OPT.register({...}) 一条就行，界面会自动多出一项。
   run(ctx) 收到的 ctx：
     text      原文
     kind      't2va' | 'i2va' | 'fl2va' | 'ref2va'
     duration  秒（4–15）
     ratio     '16:9'
     labels    ['<Picture 1>', ...] 本次实际会提交的参考图
     refNames  ['图1', ...] 对应的显示名
   返回 { text, notes? } 即可。
   ============================================================ */
(function (root) {
  'use strict';

  /* ---------------- 词表：用来判断「你已经写了什么」 ---------------- */
  var HAS = {
    shot: /特写|近景|中景|全景|远景|航拍|鸟瞰|俯拍|仰拍|大特写|中近景|close-?up|medium shot|wide shot|aerial/i,
    move: /推镜|推进|拉远|拉开|摇镜|横移|平移|跟随|跟拍|环绕|绕拍|手持|升降|摇臂|变焦|甩镜|镜头(?:缓慢|快速|慢慢)?(?:推|拉|移|摇|转)|dolly|pan|tilt|track|orbit|handheld|zoom/i,
    light: /逆光|柔光|硬光|侧光|顶光|底光|背光|打光|补光|霓虹|黄昏|日出|日落|夜色|月光|烛光|剪影|轮廓光|光线|灯光|光影|backlight|rim light|low-?key|high-?key/i,
    tex: /景深|虚化|颗粒|质感|细节|材质|纹理|反射|雾气|层次|锐利|柔和|depth of field|bokeh|grain|texture/i,
    style: /电影|影视|大片|广告|纪实|实拍|真人|动画|二次元|插画|3D|CG|渲染|黏土|定格|水彩|油画|胶片|赛博|蒸汽波|像素|cinematic|anime|claymation|watercolor|pixel/i,
    sound: /雨|风|海浪|浪声|街道|车流|人群|脚步|呼吸|心跳|水声|鸟|虫鸣|机器|引擎|电流|开门|玻璃|金属|布料|枪|爆炸|喊|笑|哭|叹息|回音|混响/i,
    music: /音乐|配乐|BGM|bgm|鼓点|钢琴|弦乐|合成器|电子乐|节奏|旋律|号角|合唱/i,
  };

  /* ---------------- 风格映射（按出现顺序取第一个） ---------------- */
  var STYLE_MAP = [
    [/二次元|动画|插画|动漫|anime/i, '2D-animated（二维动画）'],
    [/3D|CG|建模|渲染/i, '3D CG'],
    [/黏土|定格/i, 'claymation（黏土定格）'],
    [/水彩/i, 'watercolor（水彩）'],
    [/油画/i, 'oil-painting（油画）'],
    [/像素/i, 'pixel art（像素）'],
    [/胶片|复古|vintage/i, 'vintage film（胶片质感）'],
    [/纪录片|纪实/i, 'documentary（纪实）'],
    [/实拍|真人|live-?action/i, 'live-action（实拍）'],
    [/电影|影视|大片|广告|cinematic/i, 'Cinematic（电影感）'],
  ];

  var DUR_MIN = 4, DUR_MAX = 15;

  function has(re, s) { return re.test(s || ''); }
  function pickStyle(t) {
    for (var i = 0; i < STYLE_MAP.length; i++) if (STYLE_MAP[i][0].test(t)) return STYLE_MAP[i][1];
    return 'Cinematic（电影感）';
  }
  /* 去掉句尾标点，避免叠出「。。」 */
  function trimTail(s) {
    return String(s || '').replace(/[\s，,。.；;、！!？?…~-]+$/, '').trim();
  }
  function seconds(n) { return (Math.round((+n || 0) * 100) / 100).toFixed(2); }
  /* 段落结尾补句号：trimTail 会吃掉标点，拼接时补回来 */
  function endDot(x) {
    var s = String(x == null ? '' : x).trim();
    return !s ? s : (/[。！？.!?；;：:]+$/.test(s) ? s : s + '。');
  }
  function clampDur(d) {
    if (!isFinite(+d) || +d <= 0) return 8;
    return Math.min(DUR_MAX, Math.max(DUR_MIN, Math.round(+d)));
  }
  /* 一句话概括：取第一句 / 前 60 字 */
  function brief(t, max) {
    var s = trimTail(String(t || '').replace(/\s+/g, ' '));
    var m = s.split(/[。；;！!？?\n]/)[0] || s;
    m = trimTail(m);
    if (m.length > (max || 60)) m = m.slice(0, (max || 60) - 1) + '…';
    return m;
  }

  /* ---------------- 时间轴：把时长按 3 段标出来 ---------------- */
  function timeline(d) {
    var t1 = d * 0.28, t2 = d * 0.72;
    return '时间轴：0.00–' + seconds(t1) + 's 建立主体与场景；' +
      seconds(t1) + '–' + seconds(t2) + 's 动作推进；' +
      seconds(t2) + '–' + seconds(d) + 's 收束定型。';
  }

  /* ---------------- 缺什么补什么（只补你没写的维度） ---------------- */
  function fill(t) {
    var out = {}, need = [];
    if (!has(HAS.shot, t)) { out.shot = '中景（medium shot）'; need.push('景别'); }
    if (!has(HAS.move, t)) { out.move = '缓慢推进（slow dolly-in）'; need.push('运镜'); }
    if (!has(HAS.light, t)) { out.light = '柔和的侧光自画面左侧打亮主体，暗部保留细节'; need.push('光线'); }
    if (!has(HAS.tex, t)) { out.tex = '浅景深、真实材质纹理，背景轻虚化'; need.push('质感 / 景深'); }
    return { out: out, need: need };
  }
  /* 把补出来的维度写成「镜头：…；光线：…；质感：…」，而不是在句尾堆词 */
  function lensLine(f, tag) {
    var seg = [];
    if (f.out.shot || f.out.move) {
      seg.push((tag || '镜头') + '：' + [f.out.shot, f.out.move].filter(Boolean).join('，'));
    }
    if (f.out.light) seg.push('光线：' + f.out.light);
    if (f.out.tex) seg.push('质感：' + f.out.tex);
    return seg.length ? seg.join('；') + '。' : '';
  }
  function flatAdd(f) {
    return [f.out.shot, f.out.move, f.out.light, f.out.tex].filter(Boolean);
  }

  /* ---------------- 声音两段（H3 必须写） ---------------- */
  function soundOf(t) {
    var m = String(t).match(new RegExp(HAS.sound.source, 'gi')) || [];
    var uniq = [];
    m.forEach(function (w) { if (uniq.indexOf(w) < 0 && uniq.length < 4) uniq.push(w); });
    if (!uniq.length) {
      return '贯穿全片的环境底噪（室内空间声 / 室外空气声与轻微空间混响），配合主体的动作音（脚步、衣料摩擦、呼吸）；不对白与音效做夸张处理。';
    }
    return '与画面同步的' + uniq.join('、') + '等环境声，声场随镜头距离变化，近处清晰、远处带混响；动作音与画面严格对齐。';
  }
  function musicOf(t) {
    if (!has(HAS.music, t)) {
      return '低频铺底、克制的无源配乐（audience-only），随镜头推进缓慢增强，在最后一秒自然收束。';
    }
    var m = String(t).split(/[。；;\n]/).filter(function (s) { return HAS.music.test(s); })[0];
    var s = trimTail((m || '').replace(/^.*?(音乐|配乐|BGM|bgm)/, '$1'));
    if (s.length > 70) s = s.slice(0, 69) + '…';
    return '按描述处理的无源配乐：' + s + '；只给观众听，画面内角色听不到。';
  }


  /* ---------------- 结构化提示词识别 / 归位 ----------------
     常见场景：节点里已经是一段 H3 提示词（上一次优化的结果、或从别处贴进来的）。
     这种情况再套一层字段会变成两套，H3 会读串。所以这里改成「归位 + 补齐」：
     按字段名把段落取出来，按规范顺序重排，缺哪段补哪段，不重复包裹。 */
  var H3_FIELDS = [
    ['desc', 'integrated_multimodal_description'],
    ['sound', 'overall_soundscape'],
    ['music', 'non_diegetic_music'],
  ];
  var REF_FIELDS = [
    ['defs', 'subject_definitions'],
    ['summary', 'summary'],
    ['retention', 'retention_analysis'],
    ['desc', 'detailed_description'],
    ['sound', 'overall_soundscape'],
    ['music', 'non_diegetic_music'],
  ];

  function fieldPos(t, fields) {
    var low = String(t).toLowerCase(), pos = {};
    fields.forEach(function (f) {
      var i = low.indexOf(f[1].toLowerCase());
      /* 必须是「字段名 + 冒号」，避免正文里提到这个词被误判 */
      while (i >= 0 && !/^[:：]/.test(String(t).slice(i + f[1].length).replace(/^\s*/, '').charAt(0) || '')) {
        i = low.indexOf(f[1].toLowerCase(), i + 1);
      }
      pos[f[0]] = i;
    });
    return pos;
  }

  function segOf(t, fields, key) {
    var pos = fieldPos(t, fields);
    var start = pos[key];
    if (start < 0) return '';
    var nameLen = fields.filter(function (f) { return f[0] === key; })[0][1].length;
    var end = t.length;
    Object.keys(pos).forEach(function (k) {
      var q = pos[k];
      if (q > start && q < end) end = q;
    });
    return t.slice(start + nameLen, end).replace(/^\s*[:：]?\s*/, '').trim();
  }

  function isH3(t) { return /integrated_multimodal_description\s*[:：]/i.test(String(t || '')); }
  function isRef(t) { return /subject_definitions\s*[:：]/i.test(String(t || '')); }

  function leadOf(t, fields) {
    var pos = fieldPos(t, fields);
    var firsts = Object.keys(pos).map(function (k) { return pos[k]; })
      .filter(function (p) { return p >= 0; });
    if (!firsts.length) return '';
    return trimTail(t.slice(0, Math.min.apply(null, firsts)));
  }

  function normalizeH3(ctx) {
    var t = String(ctx.text || '');
    var d = clampDur(ctx.duration);
    var lead = leadOf(t, H3_FIELDS);
    var desc = segOf(t, H3_FIELDS, 'desc');
    var sound = segOf(t, H3_FIELDS, 'sound');
    var music = segOf(t, H3_FIELDS, 'music');
    var notes = ['原文已经是 H3 结构：按字段归位，没有再包一层'];

    if (!desc) { desc = trimTail(t.replace(/^[\s\S]*?[:：]/, '')); notes.push('没读到主体字段，已整段兜底'); }
    if (!/\[Shot\s*\d+\]/.test(desc)) { desc = '[Shot 1] ' + desc; notes.push('补了 [Shot 1] 标记'); }

    var durHit = desc.match(/(\d+(?:\.\d+)?)\s*(?:秒|s\b)/i);
    if (!durHit) { desc = trimTail(desc) + '。全片 ' + seconds(d) + ' 秒。'; notes.push('补了时长 ' + seconds(d) + 's'); }
    else if (Math.abs(parseFloat(durHit[1]) - d) > 0.4) {
      notes.push('原文写的 ' + durHit[1] + 's 与节点 ' + d + 's 不一致，提交前核对');
    }

    if (!sound) { sound = soundOf(desc); notes.push('补了 overall_soundscape'); }
    if (!music) { music = musicOf(desc); notes.push('补了 non_diegetic_music'); }

    return {
      text: (lead ? lead + '\n\n' : '') +
        'integrated_multimodal_description: ' + endDot(desc) + '\n\n' +
        'overall_soundscape: ' + endDot(sound) + '\n\n' +
        'non_diegetic_music: ' + endDot(music),
      notes: notes,
    };
  }

  function normalizeRef(ctx) {
    var t = String(ctx.text || '');
    var d = clampDur(ctx.duration);
    var lead = leadOf(t, REF_FIELDS);
    var defs = segOf(t, REF_FIELDS, 'defs');
    var summary = segOf(t, REF_FIELDS, 'summary');
    var retention = segOf(t, REF_FIELDS, 'retention');
    var desc = segOf(t, REF_FIELDS, 'desc');
    var sound = segOf(t, REF_FIELDS, 'sound');
    var music = segOf(t, REF_FIELDS, 'music');
    var notes = ['原文已经是 Ref2VA 结构：按六段归位，没有再包一层'];

    var labels = (ctx.labels && ctx.labels.length) ? ctx.labels : ['<Picture 1>'];
    if (!defs) {
      defs = labels.map(function (l, i) { return l + ' = 参考图 ' + (i + 1); }).join('；') +
        '。主体的长相、服装、配色与关键道具需与参考保持一致。';
      notes.push('补了 subject_definitions');
    }
    if (!summary) { summary = brief(desc || t, 60); notes.push('补了 summary'); }
    if (!retention) {
      retention = '保留：主体外观 / 服装配色 / 关键道具 / 场景基调；可变：背景细节、镜头角度、光线强弱。';
      notes.push('补了 retention_analysis');
    }
    if (!desc) { desc = '[Shot 1] ' + trimTail(t); notes.push('补了 detailed_description'); }
    if (!sound) { sound = soundOf(desc); notes.push('补了 overall_soundscape'); }
    if (!music) { music = musicOf(desc); notes.push('补了 non_diegetic_music'); }

    return {
      text: (lead ? lead + '\n\n' : '') +
        'subject_definitions: ' + endDot(defs) + '\n\n' +
        'summary: ' + endDot(summary) + '\n\n' +
        'retention_analysis: ' + endDot(retention) + '\n\n' +
        'detailed_description: ' + endDot(desc) + '\n\n' +
        'overall_soundscape: ' + endDot(sound) + '\n\n' +
        'non_diegetic_music: ' + endDot(music),
      notes: notes,
    };
  }

  /* ---------------- 一、H3 专属提示词优化 ---------------- */
  function h3(ctx) {
    /* 已经是 H3 结构就只做归位补齐，绝不重复包裹 */
    if (isH3(ctx.text)) return normalizeH3(ctx);
    var t = trimTail(ctx.text);
    var d = clampDur(ctx.duration);
    var style = pickStyle(t);
    var f = fill(t);
    /* 原文没写风格就补一句，用句号断开，别和正文黏在一起 */
    var lead = has(HAS.style, t) ? '' : style + '。';

    /* 首帧锚定 / 参考映射 —— 按 H3 的字段名和标签写 */
    var head = '', anchor = '';
    if (ctx.kind === 'i2va') {
      head = 'For the target video, at 0.00 seconds into the target video, <Picture 1> (from [Shot 1]) is fully referenced.\n\n';
      anchor = '以 <Picture 1> 作为首帧：保持人物长相、服装、配色与构图不变，从当前姿态继续向前发展。';
    } else if (ctx.kind === 'fl2va') {
      head = 'How the reference pictures align with the target video — Picture 1 (from Shot 1) aligns with the 0.00-second mark of the target video; Picture 2 (from Shot ' + (ctx.shotCount || 1) + ') aligns with the ' + seconds(d) + '-second mark of the target video.\n\n';
      anchor = '从 <Picture 1> 出发，沿连续动作路径抵达 <Picture 2>，中间不切镜头。';
    }

    var desc = '[Shot 1] ' + (anchor || '') + lead + trimTail(t) + '。' +
      lensLine(f) + '全片 ' + seconds(d) + ' 秒。' + timeline(d);

    var out = head +
      'integrated_multimodal_description: ' + desc + '\n\n' +
      'overall_soundscape: ' + soundOf(t) + '\n\n' +
      'non_diegetic_music: ' + musicOf(t);

    var notes = [];
    notes.push('已按 ' + labelOf(ctx.kind) + ' 组装三段式字段');
    if (f.need.length) notes.push('补了 ' + f.need.join(' / '));
    notes.push('时长对齐 ' + seconds(d) + 's');
    if (ctx.kind === 'ref2va') {
      notes.push('本次带 ' + (ctx.labels || []).length + ' 张参考图：' +
        (ctx.labels || []).slice(0, 3).join(' '));
      notes.push('想要六段式可切「H3 参考图模式」');
    }
    return { text: out, notes: notes };
  }

  /* ---------------- 二、参考图模式（Ref2VA 六段） ---------------- */
  function ref(ctx) {
    if (isRef(ctx.text)) return normalizeRef(ctx);
    var t = trimTail(ctx.text);
    var d = clampDur(ctx.duration);
    var labels = (ctx.labels && ctx.labels.length) ? ctx.labels : ['<Picture 1>'];
    var names = ctx.refNames || [];
    var defs = labels.map(function (l, i) {
      return l + ' = 参考图 ' + (i + 1) + (names[i] ? '（' + names[i] + '）' : '');
    }).join('；') + '。主体的长相、服装、配色与关键道具需与参考保持一致。';

    var f = fill(t);
    var desc = '[Shot 1] 主体外形严格对齐 ' + labels[0] + '，场景与光线按描述重建。' + trimTail(t) + '。' +
      lensLine(f) + '全片 ' + seconds(d) + ' 秒。' + timeline(d);

    var out =
      'subject_definitions: ' + defs + '\n\n' +
      'summary: ' + brief(t, 60) + '\n\n' +
      'retention_analysis: 保留：主体外观 / 服装配色 / 关键道具 / 场景基调；可变：背景细节、镜头角度、光线强弱。\n\n' +
      'detailed_description: ' + desc + '\n\n' +
      'overall_soundscape: ' + soundOf(t) + '\n\n' +
      'non_diegetic_music: ' + musicOf(t);

    return {
      text: out,
      notes: ['按 Ref2VA 六段重写', '引用已编号 ' + labels.join(' '), '时长对齐 ' + seconds(d) + 's']
    };
  }

  /* ---------------- 三、分镜拆分（多镜头 + 时间点） ---------------- */
  function shots(ctx) {
    var t = trimTail(ctx.text);
    var d = clampDur(ctx.duration);
    var parts = String(ctx.text).split(/[。；;！!？?\n]+/).map(trimTail).filter(Boolean);
    if (parts.length < 2) {
      parts = String(ctx.text).split(/[，,]+/).map(trimTail).filter(Boolean);
    }
    if (parts.length < 2) {
      /* 只有一句：按动作前后拆成两个镜头，保证拆得动 */
      var s = trimTail(ctx.text);
      var cut = Math.max(6, Math.floor(s.length / 2));
      parts = [s.slice(0, cut), s.slice(cut)].filter(function (x) { return x && x.trim(); });
    }
    var maxShot = 4;
    if (parts.length > maxShot) {
      var merged = [], per = Math.ceil(parts.length / maxShot);
      for (var i = 0; i < parts.length; i += per) merged.push(parts.slice(i, i + per).join('，'));
      parts = merged;
    }
    var n = parts.length;
    var step = d / n;
    var lines = parts.map(function (p, i) {
      var a = i * step, b = (i + 1) * step;
      var tail = i === n - 1 ? '，落在 ' + seconds(b) + 's 收束' : '';
      return '[Shot ' + (i + 1) + '] (' + seconds(a) + '–' + seconds(b) + 's) ' + p + tail + '。';
    });
    var f = fill(t);
    var out =
      'integrated_multimodal_description: ' + lines.join(' ') +
      '全片 ' + seconds(d) + ' 秒，共 ' + n + ' 个镜头。' + (lensLine(f) || '') + '\n\n' +
      'overall_soundscape: ' + soundOf(t) + '\n\n' +
      'non_diegetic_music: ' + musicOf(t);
    return {
      text: out,
      notes: ['拆成 ' + n + ' 个镜头', '每镜 ' + seconds(step) + 's', '时长对齐 ' + seconds(d) + 's']
    };
  }

  /* ---------------- 四、镜头语言补全（轻量，原「优化」逻辑） ---------------- */
  function light(ctx) {
    var t = trimTail(ctx.text);
    if (t.length > 160) return { text: t, notes: ['原文已经很长，不再往句尾堆词'] };
    var f = fill(t);
    var add = flatAdd(f);
    if (!add.length) return { text: t, notes: ['镜头维度已经齐全，不用补'] };
    var take = t.length > 90 ? 2 : 5;
    return {
      text: t + '，' + add.slice(0, take).join('，') + '。',
      notes: ['只在句尾补了 ' + Math.min(take, add.length) + ' 个维度，没改结构']
    };
  }

  /* ---------------- 五、角色三视图资产卡（生图专用） ----------------
     来源：character-three-view-faceless SKILL（去脸留白锁脸版）
     左侧一张大尺寸超高清头部特写负责锁脸，右侧正/侧/背全身三视图
     面部做纯白无五官遮罩，杜绝视频模型读取右侧低精小脸造成换脸/漂移。
     输入可以只有一段人物描写，也可以只挂一张大头照当参考图。 */
  function charSheet(ctx) {
    var raw = String(ctx.text || '').trim();
    var labels = (ctx.labels && ctx.labels.length) ? ctx.labels : [];
    var names = ctx.refNames || [];
    var hasRef = labels.length > 0;
    var notes = [];

    /* 已经是这张资产卡的提示词：不要重复套模板 */
    if (/MOKE超写实角色资产设定图|Character design sheet/i.test(raw)) {
      return { text: raw, notes: ['原文已经是角色资产卡提示词，没有重复套模板'] };
    }

    var desc = trimTail(raw);
    var refTag = hasRef ? (labels[0] + '（' + (names[0] || '上传的大头照') + '）') : '';
    var subject = desc ||
      (hasRef ? ('角色长相、发型、服装与关键道具严格参考 ' + refTag) : '[角色身份与年龄，如：25岁东亚冷面青年侠客]');

    var faceLine = hasRef
      ? '放大版面部极高清特写，面部身份100%锁定 ' + refTag + '，五官、脸型、眼神、皮肤质感严格一致，不得漂移。'
      : '放大版面部极高清特写，[五官与眼神描写，如：硬朗立体骨骼、深邃眼神、剑眉高鼻、真实微观皮肤毛孔]，[发型发色描写]，[肩颈领口服饰细节]。';

    var bodyLine = hasRef
      ? '右侧并排展示全身正面照、全身侧面照、全身背面照，体型、服装、发型与随身道具严格参考 ' + refTag + '，[体型身材]，[全身服装穿搭与材质细节]，[鞋靴细节]，[随身武器或道具]。'
      : '右侧并排展示全身正面照、全身侧面照、全身背面照。[体型身材]，[全身服装穿搭与材质细节]，[鞋靴细节]，[随身武器或道具]。';

    var out =
      '正向提示词：\n' +
      'MOKE超写实角色资产设定图，16:9画幅，8K超高清，影视级真人写实质感。' + subject + '。\n\n' +
      '画面排版与布局：\n' +
      '【左侧区域·头部特写】：' + faceLine + '\n' +
      '【右侧区域·全身三视图】：' + bodyLine + '\n' +
      '【核心强制规则·三视图去小脸处理】：右侧全身三视图的头部面部区域必须做纯白留白遮蔽处理，呈现纯白色无五官的无特征假人面部（绝不绘制眼睛、鼻子、嘴巴，仅保留脸型轮廓与发型外沿），使人物五官特征100%唯一来自于左侧头部特写。\n\n' +
      '环境与光影：摄影棚纯浅灰干净纯色背景，柔和均匀无影灯，细腻真实材质细节，超精细，无文字水印。\n\n' +
      '负向提示词：\n' +
      '二次元，动漫卡通，塑料感假人，网红脸，低清模糊噪点，右侧全身图出现五官，五官扭曲，多余手指，杂乱背景，过度美颜。';

    notes.push('生图专用：用在图片节点，出四视图资产卡');
    notes.push(hasRef ? ('面部锁定 ' + labels.slice(0, 2).join(' ')) : '没读到参考图：挂一张大头照，或把长相写进描写');
    if (!desc) notes.push('描写框是空的：按「只上传大头照」出模板，服装 / 道具请补在【右侧区域】');
    notes.push('画幅按 16:9，建议画质选 2K');
    notes.push('当视频参考图用时，视频描述里写「面部锁定左侧特写，忽略右侧空白脸」');
    return { text: out, notes: notes };
  }

  /* ---------------- 方式清单 ---------------- */
  var METHODS = [
    {
      id: 'h3',
      name: 'H3 专属提示词优化',
      tag: '推荐',
      desc: '按 H3 的 integrated_multimodal_description / overall_soundscape / non_diegetic_music 三段式重写，自动识别文生视频、首帧、首尾帧。',
      tip: '要交给 H3 直接生成、希望画面和声音一次说清时用这个。',
      run: h3,
    },
    {
      id: 'ref',
      name: 'H3 参考图模式（Ref2VA）',
      tag: '有参考图时',
      desc: '六段式：subject_definitions → summary → retention_analysis → detailed_description → 声音两段，参考图统一编号。',
      tip: '节点里引用了图片、要「照着这张图的人物/场景」生成时用。',
      run: ref,
    },
    {
      id: 'shots',
      name: '分镜拆分（按秒）',
      tag: '',
      desc: '把一段描述拆成最多 4 个 [Shot]，每个镜头标好起止时间，总时长严格等于节点时长。',
      tip: '一句话里塞了好几个动作、想让画面更有节奏时用。',
      run: shots,
    },
    {
      id: 'light',
      name: '镜头语言补全（轻量）',
      tag: '',
      desc: '不打散原句，只在句尾补上缺的景别 / 运镜 / 光线 / 质感，适合你已经写得很顺的稿子。',
      tip: '只想微调、不想改动结构时用。',
      run: light,
    },
    {
      id: 'charsheet',
      name: '角色三视图（去脸锁脸版）',
      tag: '图片用',
      desc: '左侧一张高清大头照 + 右侧正/侧/背全身三视图，右侧脸部留白去五官。写一段人物描写、或挂一张大头照，就能出四视图资产卡。',
      tip: '给视频当角色参考图用：右侧小脸去掉，视频模型只从左侧大图读脸，不换脸不漂移。用在图片生成节点。',
      allowEmpty: true,   // 只挂一张大头照、描述框空着也能生成
      ratio: '16:9',      // 模板写死 16:9，替换时顺手把节点画幅设过去
      run: charSheet,
    },
  ];

  function labelOf(kind) {
    return kind === 'i2va' ? '首帧模式（I2VA）'
      : kind === 'fl2va' ? '首尾帧模式（FL2VA）'
        : kind === 'ref2va' ? '参考图模式（Ref2VA）'
          : '文生视频（T2VA）';
  }

  var API = {
    methods: METHODS,
    labelOf: labelOf,
    register: function (m) {
      if (!m || !m.id || typeof m.run !== 'function') throw new Error('register 需要 {id, name, run}');
      if (METHODS.some(function (x) { return x.id === m.id; })) return false;
      METHODS.push(m);
      return true;
    },
    get: function (id) {
      for (var i = 0; i < METHODS.length; i++) if (METHODS[i].id === id) return METHODS[i];
      return METHODS[0];
    },
    run: function (id, ctx) {
      var m = API.get(id);
      try {
        var r = m.run(ctx || {});
        var notes = (r && r.notes) || [];
        if (ctx && isH3(ctx.text) && (id === 'shots' || id === 'light')) {
          notes = notes.concat(['原文已是 H3 结构，想整理字段请用「H3 专属提示词优化」']);
        }
        return { ok: true, method: m, text: (r && r.text) || '', notes: notes };
      } catch (e) {
        return { ok: false, method: m, text: '', notes: [], error: String(e && e.message || e) };
      }
    },
  };

  root.PROMPT_OPT = API;
  if (typeof module !== 'undefined' && module.exports) module.exports = API;
})(typeof window !== 'undefined' ? window : globalThis);
