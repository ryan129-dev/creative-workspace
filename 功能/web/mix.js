'use strict';

const $ = (id) => document.getElementById(id);
function el(tag, text = '', cls = '') {
  const n = document.createElement(tag);
  n.textContent = text;
  n.className = cls;
  return n;
}
let portraitDimensions = {}, axes = [];
// null follows the available pool. An explicit selection persists across source refreshes.
let selectedAxes = null;
const axisOwners = new Map();
function materialAxes(item) {
  return Object.keys(portraitDimensions).filter(key => item.dimensions.includes(portraitDimensions[key]));
}
const collections = [
  { key: 'assets', name: '资产库', note: '使用所选内容分类中可独立生图的原词', enabled: true },
  { key: 'history', name: '文生图历史', note: '从已完成的文生图任务取词', enabled: false },
].map((c) => ({ ...c, items: [], excluded: new Set() }));
const assetCollection = collections.find(c => c.key === 'assets');
const pinned = {};
function clearPinned(kind) {
  delete pinned[kind];
  $('pick-text-'+kind).textContent = '选择'+TextModels.names[kind];
  $('clear-text-'+kind).hidden = true;
}
for (const [kind,label] of Object.entries(TextModels.names)) {
  const picker = $('pick-text-'+kind), clear = $('clear-text-'+kind);
  picker.onclick = () => TextModels.open({kind,choose:item => {
    if (loadingCatalog || !materialAxes(item).length) throw Error('当前没有可选的人像维度，请刷新来源。');
    pinned[kind]=item;
    for (const axis of materialAxes(item)) {
      selectedAxes?.add(axis);
      axisOwners.delete(axis);
    }
    picker.textContent=label+' · '+item.title; clear.hidden=false;
    view='logic'; toggleSources(false); roll(kind);
  }});
  clear.onclick = () => {
    clearPinned(kind);
    roll();
  };
}
let localAliases = {};
let donors = null,
  openKey = '',
  imports = 0;
let currentPlan = null,
  groupId,
  request,
  loadingCatalog = false;
const saving = new Set();
let previewInput, previousLook, swapping = false;
let categoryNames = [];
const assetFilter = {query: '', group: '', sort: 'newest', flag: 'liked', category: ''};
let assetFilterRequest = null, assetMatches = [], assetFilterError = '';
let filterInfo = {stats: {}, groups: [], categoryCounts: {}};
let view = 'logic', activeAxis = 'scene', choices = {};
function visibleItems(c) {
  return c.key === 'assets' ? assetMatches : c.items;
}
function entries(c) {
  return visibleItems(c).filter(s => s.parts && !c.excluded.has(s.id));
}
function assetFilterQuery() {
  const {query, group, sort, flag, category} = assetFilter;
  const params = new URLSearchParams({sort});
  if (query.trim()) params.set('q', query.trim());
  if (group) params.set('source_group', group);
  if (category) params.set('category', category);
  if (flag === 'liked' || flag === 'starred') params.set(flag, '1');
  if (flag === 'with_prompt' || flag === 'missing_prompt')
    params.set('has_prompt', flag === 'with_prompt' ? '1' : '0');
  return params;
}
async function loadAssetFilter(focusId, typing = false) {
  assetFilterRequest?.abort();
  const controller = new AbortController();
  assetFilterRequest = controller;
  request?.abort();
  assetMatches = [];
  assetFilterError = '';
  clearPreview('正在筛选资产…');
  $('reroll').disabled = true;
  $('scope').textContent = '正在读取…';
  drawCollections(focusId);
  try {
    if (typing) {
      await new Promise(resolve => setTimeout(resolve, 180));
      if (assetFilterRequest !== controller) return;
    }
    const data = await api('/api/mix/asset-filter?' + assetFilterQuery(), undefined, controller.signal);
    if (assetFilterRequest !== controller) return;
    const records = new Map(assetCollection.items.map(row => [row.id, row]));
    assetMatches = data.items.map(item => {
      const id = 'asset:' + item.id;
      return records.get(id) || {...item, id};
    });
    filterInfo = data;
  } catch (error) {
    if (assetFilterRequest !== controller) return;
    assetFilterError = error.message;
  } finally {
    if (assetFilterRequest === controller) {
      assetFilterRequest = null;
      rebuild();
    }
  }
}
function changeAssetFilter(field, value, control) {
  assetFilter[field] = value;
  assetCollection.limit = 40;
  openKey = 'assets';
  void loadAssetFilter(control.id, field === 'query');
}
function assetControls() {
  const wrap = el('div', '', 'asset-filter');
  const search = el('input');
  search.id = 'mix-asset-search';
  search.type = 'search';
  search.placeholder = '搜索标题、Prompt 正文、标签或来源分组';
  search.setAttribute('aria-label', '搜索资产');
  search.autocomplete = 'off';
  search.value = assetFilter.query;
  search.oninput = () => changeAssetFilter('query', search.value, search);
  const selects = el('div', '', 'asset-filter-selects');
  for (const [field, label] of [['group', '来源分组'], ['sort', '排序方式']]) {
    const select = el('select');
    select.id = 'mix-asset-' + field;
    select.setAttribute('aria-label', label);
    select.onchange = () => changeAssetFilter(field, select.value, select);
    selects.append(select);
  }
  for (const [value, name] of [['newest', '最新优先'], ['starred', '标星 / 喜欢优先'], ['oldest', '最早优先']])
    selects.querySelector('#mix-asset-sort').add(new Option(name, value));
  wrap.append(search, selects);
  for (const [field, title] of [['flag', '状态筛选'], ['category', '内容分类']]) {
    const group = el('fieldset');
    group.id = 'asset-filter-' + field;
    group.append(el('legend', title));
    wrap.append(group);
  }
  const status = el('small');
  status.id = 'asset-filter-status';
  status.setAttribute('role', 'status');
  const clear = el('button', '清除筛选', 'text');
  clear.type = 'button';
  clear.id = 'mix-asset-clear';
  clear.onclick = () => {
    Object.assign(assetFilter, {query: '', group: '', flag: 'all', category: ''});
    search.value = '';
    assetCollection.limit = 40;
    openKey = 'assets';
    void loadAssetFilter(search.id);
  };
  const summary = el('div', '', 'asset-filter-summary');
  summary.append(status, clear);
  wrap.append(summary);
  return wrap;
}
function renderAssetControls(wrap) {
  const {stats, groups, categoryCounts} = filterInfo;
  const group = wrap.querySelector('#mix-asset-group');
  group.replaceChildren(new Option('全部分组 (' + (stats.total ?? 0) + ')', ''));
  for (const row of groups) group.add(new Option(row.name + ' (' + row.count + ')', row.name));
  group.value = assetFilter.group;
  wrap.querySelector('#mix-asset-sort').value = assetFilter.sort;
  function buttons(field, options) {
    const holder = wrap.querySelector('#asset-filter-' + field);
    const restore = holder.contains(document.activeElement) ? document.activeElement.id : '';
    holder.querySelectorAll('button').forEach(b => b.remove());
    for (const [key, name, count] of options) {
      const b = el('button', name + ' ' + count);
      b.type = 'button';
      b.id = 'filter-' + (key || 'any');
      b.setAttribute('aria-pressed', String(assetFilter[field] === key));
      b.onclick = () => changeAssetFilter(field, key, b);
      holder.append(b);
    }
    if (restore) $(restore)?.focus({preventScroll: true});
  }
  buttons('flag', [
    ['all', '全部', stats.total ?? 0], ['starred', '★ 已标星', stats.starred ?? 0],
    ['liked', '♥ 喜欢', stats.liked ?? 0], ['with_prompt', '有 Prompt', stats.withPrompt ?? 0],
    ['missing_prompt', '待补录 Prompt', (stats.total ?? 0) - (stats.withPrompt ?? 0)],
  ]);
  const categories = categoryNames.filter(k => categoryCounts[k] || k === assetFilter.category);
  buttons('category', [['', '全部分类', stats.total ?? 0], ...categories.map(k => [k, k, categoryCounts[k] ?? 0])]);
  wrap.querySelector('#mix-asset-clear').hidden = !(assetFilter.query.trim() || assetFilter.group ||
    assetFilter.category || assetFilter.flag !== 'all');
  wrap.querySelector('#asset-filter-status').textContent = assetFilterRequest ? '正在筛选…' :
    assetFilterError || ('匹配 ' + assetMatches.length + ' 项，可混搭 ' + assetMatches.filter(s => s.parts).length + ' 项');
}
function drawCollections(focusId) {
  const container = $('collections');
  for (const c of collections) {
    let card = $('collection-' + c.key);
    if (!card) {
      card = el('div', '', 'collection');
      card.id = 'collection-' + c.key;
      container.append(card);
    }
    const line = el('div', '', 'more'),
      label = el('label'),
      check = el('input');
    check.type = 'checkbox';
    check.checked = !!c.enabled;
    check.id = 'enable-' + c.key;
    check.onchange = () => {
      c.enabled = check.checked;
      rebuild(check.id);
    };
    const txt = el('span');
    txt.append(el('strong', c.name));
    label.title = c.note;
    label.append(check, txt);
    line.append(label);
    const button = el('button', entries(c).length + ' 条 ›', 'text');
    button.id = 'inspect-' + c.key;
    button.title = '挑选具体条目';
    button.setAttribute('aria-label', '挑选' + c.name + '条目');
    button.setAttribute('aria-expanded', openKey === c.key);
    button.onclick = () => {
      openKey = openKey === c.key ? '' : c.key;
      drawCollections(button.id);
    };
    line.append(button);
    const previousLine = card.querySelector(':scope > .more');
    if (previousLine) previousLine.replaceWith(line); else card.prepend(line);
    if (c.key === 'assets') {
      let controls = card.querySelector('.asset-filter');
      if (!controls) { controls = assetControls(); line.after(controls); }
      controls.hidden = !c.enabled;
      if (c.enabled) renderAssetControls(controls);
    }
    card.querySelector('.recordlist')?.remove();
    if (openKey === c.key) {
      const list = el('div', '', 'recordlist');
      const search = el('input');
      search.type = 'search';
      search.placeholder = '搜索条目标题';
      search.setAttribute('aria-label', '搜索' + c.name);
      search.value = c.search || '';
      if (c.key !== 'assets') list.append(search);
      const bulk = el('div');
      for (const [caption, include] of [
        ['使用筛选结果', true],
        ['排除筛选结果', false],
      ]) {
        const button = el('button', caption, 'text');
        button.onclick = () => {
          for (const s of visibleItems(c).filter(s => s.parts && matchesQuery(s))) {
            if (include) c.excluded.delete(s.id);
            else c.excluded.add(s.id);
          }
          if (include) c.enabled = true;
          rebuild('inspect-' + c.key);
        };
        bulk.append(button);
      }
      function matchesQuery(s) {
        return c.key === 'assets' || s.title.toLowerCase().includes((c.search || '').toLowerCase());
      }
      const rows = el('div');
      list.append(bulk, rows);
      function showRecords() {
        const matches = visibleItems(c).filter(matchesQuery);
        rows.replaceChildren();
        for (const s of matches.slice(0, c.limit || 40)) {
          const l = el('label'),
            box = el('input');
          box.type = 'checkbox';
          box.disabled = !s.parts;
          box.checked = Boolean(s.parts) && !c.excluded.has(s.id);
          box.id = 'item-' + s.id;
          box.onchange = () => {
            box.checked ? c.excluded.delete(s.id) : c.excluded.add(s.id);
            if (box.checked) c.enabled = true;
            rebuild(box.id);
          };
          l.append(box);
          if (c.key === 'assets') {
            const image = el('img');
            image.loading = 'lazy';
            image.src = '/api/assets/' + encodeURIComponent(s.id.slice(6)) + '/image';
            image.alt = '';
            l.append(image);
          }
          l.append(el('span', s.title));
          if (!s.parts) {
            l.append(el('small', s.hasPrompt ? '无可混搭原词' : '待补录 Prompt'));
            rows.append(l);
            continue;
          }
          const detail = el('details', '', 'record-axes');
          detail.append(el('summary', '选这条的维度'));
          detail.open = c.openRecord === s.id;
          detail.ontoggle = () => {
            if (detail.open) c.openRecord = s.id;
            else if (c.openRecord === s.id) c.openRecord = '';
            if (!detail.open || detail.childElementCount > 1) return;
            for (const [axis, name] of Object.entries(portraitDimensions)) {
              if (!Object.hasOwn(s.parts, axis)) continue;
              const take = el('button', name);
              take.type = 'button';
              take.title = s.parts[axis];
              take.dataset.axis = axis;
              take.dataset.source = s.id;
              take.setAttribute('aria-pressed', String(axisOwners.get(axis) === s.id));
              take.onclick = () => {
                if (axis === 'outfit' && choices.outfit?.some(group => group.some(row => row.id === (localAliases[s.id] || s.id)))) {
                  return swapOutfit(s.id);
                }
                c.enabled = true; c.excluded.delete(s.id); box.checked = true;
                selectedAxes?.add(axis);
                axisOwners.set(axis, s.id);
                for (const [kind,item] of Object.entries(pinned)) {
                  if (materialAxes(item).includes(axis)) clearPinned(kind);
                }
                rebuild();
              };
              detail.append(take);
            }
          };
          rows.append(l, detail);
        }
        if (matches.length > (c.limit || 40)) {
          const more = el('button', '加载更多', 'more-records');
          more.onclick = () => {
            c.limit = (c.limit || 40) + 40;
            showRecords();
          };
          rows.append(more);
        }
        if (!matches.length && !(c.key === 'assets' && (assetFilterRequest || assetFilterError)))
          rows.append(el('small', '没有匹配条目'));
      }
      search.oninput = () => {
        c.search = search.value;
        c.limit = 40;
        showRecords();
      };
      showRecords();
      card.append(list);
    }
  }
  if (focusId) $(focusId)?.focus({ preventScroll: true });
}
async function api(path, body, signal) {
  const payload = body ? JSON.stringify(body) : undefined;
  const response = await fetch(path, {
    method: body ? 'POST' : 'GET',
    headers: body ? { 'Content-Type': 'application/json' } : {},
    body: payload,
    signal,
    cache: 'no-store',
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || '请求失败，请重试');
  return result;
}
function clearPreview(message) {
  currentPlan = null;
  donors = null;
  choices = {};
  $('empty').hidden = false;
  $('empty').textContent = message;
  $('preview').hidden = true;
  $('feedback').textContent = '';
  $('feedback').title = '';
  previewInput = previousLook = null;
  swapping = false;
  $('undo-outfit').hidden = true;
  $('queueLink').href = '/#prompts';
  $('save').disabled = $('swap-outfit').disabled = true;
  $('save').textContent = '加入待拍';
  $('swap-outfit').textContent = '只换服装';
}
let initialModel = new URLSearchParams(location.search).get('model');
let initialAsset = new URLSearchParams(location.search).get('asset');
let initialDescription = new URLSearchParams(location.search).get('description');
let catalogRefreshPending = false;
async function loadCatalog() {
  if (loadingCatalog) {
    catalogRefreshPending = true;
    return;
  }
  loadingCatalog = true;
  assetFilterRequest?.abort();
  assetFilterRequest = null;
  request?.abort();
  $('reroll').disabled = true;
  $('reload').disabled = true;
  clearPreview('正在读取可用数据源…');
  try {
    const data = await api('/api/mix/catalog?profile=portrait');
    portraitDimensions = data.dimensions;
    categoryNames = data.categories;
    await Promise.all(collections.map(async c => {
      c.items = c.key.startsWith('local') ? await projectLocalSources(c.rawItems) :
        data.items.filter(s => s.kind === c.key);
    }));
    await Promise.all(Object.entries(pinned).map(async ([kind, previous]) => {
      const result = await api('/api/text-models?kind=' + kind);
      if (pinned[kind] !== previous) return;
      const item = result.items.find(row => row.id === previous.id);
      if (!item || !materialAxes(item).length) clearPinned(kind);
      else {
        pinned[kind] = item;
        $('pick-text-'+kind).textContent = TextModels.names[kind]+' · '+item.title;
        for (const axis of materialAxes(item)) axisOwners.delete(axis);
      }
    }));
    let sourceNotice = '';
    if (initialModel) {
      const {items} = await api('/api/text-models?kind=model');
      const item = items.find(row => row.id === initialModel);
      if (item && materialAxes(item).length) {
        pinned.model = item;
        $('pick-text-model').textContent = TextModels.names.model+' · '+item.title;
        $('clear-text-model').hidden = false;
        activeAxis = materialAxes(item)[0];
      } else {
        sourceNotice = '这位文字模特已不可用，请重新选择。';
        for (const c of collections) c.enabled = false;
      }
      initialModel = null;
    }
    if (initialAsset) {
      const key = 'asset:' + initialAsset;
      const assets = collections.find(c => c.key === 'assets');
      const source = assets.items.find(s => s.id === key);
      for (const c of collections) c.enabled = c === assets && Boolean(source);
      if (!source) sourceNotice = '这张图没有可用的人像十维原词，可选择其他来源。';
      if (source) {
        assetFilter.flag = source.liked ? 'liked' : 'all';
        assetFilter.query = source.title;
        assets.excluded = new Set(assets.items.filter(s => s.id !== key).map(s => s.id));
        openKey = 'assets';
      }
      initialAsset = null;
      if (matchMedia('(max-width: 740px)').matches) toggleSources(true);
    } else if (initialDescription) {
      for (const c of collections) c.enabled = false;
      let raw;
      try { raw = JSON.parse(sessionStorage.getItem('image-studio.mix-description')); } catch {}
      const items = raw?.id === initialDescription ? await projectLocalSources([raw]) : [];
      if (items.length) {
        const key = 'local-description';
        collections.push({key, name:'本次识图', note:raw.title, items, rawItems:[raw], enabled:true, excluded:new Set()});
        openKey = key;
      } else {
        sourceNotice = '本次识图结果已失效或没有可用片段，请从创作台重新选择。';
      }
      initialDescription = null;
      if (matchMedia('(max-width: 740px)').matches) toggleSources(true);
    }
    await loadAssetFilter();
    loadingCatalog = false;
    rebuild();
    if (sourceNotice) $('empty').textContent = sourceNotice;
  } catch (e) {
    clearPreview(e.message + '。请点「刷新来源」重试。');
  } finally {
    loadingCatalog = false;
    $('reload').disabled = false;
    if (catalogRefreshPending) {
      catalogRefreshPending = false;
      loadCatalog();
    }
  }
}
async function roll(focusKind) {
  if (loadingCatalog || assetFilterRequest) return;
  if (assetCollection.enabled && assetFilterError) {
    clearPreview(assetFilterError + '。请点「刷新」重试。');
    $('scope').textContent = '';
    $('reroll').disabled = true;
    return;
  }
  request?.abort();
  const controller = new AbortController();
  request = controller;
  const records = {},
    local = [],
    lookup = new Map(),
    enabled = collections.filter((c) => c.enabled);
  for (const c of enabled) {
    for (const s of entries(c)) {
      lookup.set(s.id, { ...s, collection: c });
      if (s.raw) local.push(s.raw);
      else records[s.id] = s.revision;
    }
  }
  const fixed = pinned;
  const pool = new Map();
  for (const row of lookup.values()) {
    for (const axis of Object.keys(row.parts)) pool.set(axis,(pool.get(axis) || 0)+1);
  }
  for (const item of Object.values(fixed))
    for (const axis of materialAxes(item)) pool.set(axis, 1);
  const orderedAxes = Object.keys(portraitDimensions).filter(axis => pool.has(axis) && (!selectedAxes || selectedAxes.has(axis)));
  for (const [axis, owner] of axisOwners) {
    if (!orderedAxes.includes(axis) || !Object.hasOwn(lookup.get(owner)?.parts ?? {}, axis)) axisOwners.delete(axis);
  }
  for (const button of $('collections').querySelectorAll('.record-axes button[data-axis]'))
    button.setAttribute('aria-pressed', String(axisOwners.get(button.dataset.axis) === button.dataset.source));
  drawAxisPicker(pool, lookup, orderedAxes);
  const n = lookup.size + Object.keys(fixed).length;
  $('scope').textContent = n + ' 条已选';
  clearPreview(!pool.size ? '请选择有提示词的来源。' : !orderedAxes.length ? '勾选想混搭的维度，即可预览。' : '正在组合所选维度…');
  $('reroll').disabled = !orderedAxes.length;
  if (!orderedAxes.length) return;
  try {
    const input = {profile:'portrait', axes:orderedAxes, records, local, count:1, textModelId:fixed.model?.id,
      textSceneId:fixed.scene?.id, textPoseId:fixed.pose?.id, textStyleId:fixed.style?.id};
    const data = await api('/api/mix/preview', {...input, owners:Object.fromEntries(axisOwners)}, controller.signal);
    if (request !== controller || controller.signal.aborted) return;
    for (const [kind,row] of Object.entries(data.pinnedRecords)) {
      lookup.set(row.id,{...row,collection:{key:row.kind,name:TextModels.names[kind]}});
      if (kind === focusKind) activeAxis = orderedAxes.find(k => Object.hasOwn(row.parts, k)) || activeAxis;
    }
    localAliases = data.aliases;
    for (const record of data.localRecords) {
      const origin = Object.keys(data.aliases).find((k) => data.aliases[k] === record.id);
      lookup.set(record.id, { ...record, collection: lookup.get(origin).collection });
    }
    const winners = (id) => {
      const row = lookup.get(id);
      if (!row) throw Error('来源已更新，请刷新来源');
      return row;
    };
    choices = Object.fromEntries(
      Object.entries(data.choices).map(([k, groups]) => [k, groups.map((owners) => owners.map(winners))]),
    );
    previewInput = {input, pool, lookup};
    currentPlan = data.plans[0];
    axes = currentPlan.dimensions.map(d => d.key);
    if (!axes.includes(activeAxis)) activeAxis = axes[0];
    groupId = data.groupId;
    donors = Object.fromEntries(currentPlan.dimensions.map((dim) => [dim.key, winners(dim.recordId)]));
    $('previewScroll').scrollTop = 0;
    $('empty').hidden = true;
    $('preview').hidden = false;
    draw();
  } catch (e) {
    if (request === controller && !controller.signal.aborted) clearPreview(e.message);
  }
}
function draw() {
  const plan = currentPlan;
  if (!plan) return;
  const p = donors;
  const title = plan.title.replace(/^文生图混搭 · /, '');
  const heading = el('h2', title);
  heading.title = title;
  $('feature').replaceChildren(heading);
  const full = view === 'text';
  $('logic').hidden = view !== 'logic';
  $('logicTab').setAttribute('aria-pressed', view === 'logic');
  if (view === 'logic') drawLogic(p);
  $('full').hidden = !full;
  const body = $('full').querySelector('pre');
  const outfit = plan.dimensions.find(d => d.key === 'outfit');
  const section = outfit && '## ' + outfit.label + '：' + outfit.text;
  const start = section && previousLook ? plan.prompt.indexOf(section) : -1;
  if (start >= 0) {
    body.replaceChildren(plan.prompt.slice(0, start), el('mark', section), plan.prompt.slice(start + section.length));
  } else body.textContent = plan.prompt;
  $('textTab').setAttribute('aria-pressed', full);
  const added = Boolean(plan.savedPromptId);
  const busy = swapping || saving.has(plan.versionId);
  $('save').disabled = added || busy || Boolean(plan.archived);
  const saveLabel = plan.receipt ? '重查待拍' : '加入待拍';
  $('save').textContent = added ? '已加入待拍' : plan.archived || (saving.has(plan.versionId) ? '正在核对…' : saveLabel);
  $('queueLink').href = added ? '/?promptId=' + encodeURIComponent(plan.savedPromptId) + '#prompts' : '/#prompts';
  const total = choices.outfit?.length || 0;
  const hint = total > 1 ? '可选 ' + total + ' 套服装' : total ? '只有一套服装，请增加来源' : '勾选「服装」后可单独更换';
  $('swap-outfit').disabled = busy || total < 2;
  $('swap-outfit').textContent = swapping ? '更换中…' : '只换服装';
  $('undo-outfit').hidden = !previousLook;
  $('undo-outfit').disabled = busy;
  $('feedback').textContent = swapping ? '正在抽取其他服装原词…' : plan.message || hint;
}
const svgNamespace = 'http://www.w3.org/2000/svg';
const colors = ['#24644e', '#976134', '#546a9b', '#825477', '#45777b', '#795c4c'];
function sourceColor(c) {
  return c.key.startsWith("text-") ? "#795c4c" : colors[collections.indexOf(c) % colors.length];
}
function originKey(s) {
  return s.collection.key === 'assets' ? 'assets/' + s.categories.join('、') : s.collection.key;
}
function isFixed(source) {
  return source.collection.key.startsWith('text-');
}
function originColor(s) {
  return s.collection.key === 'assets'
    ? colors[(categoryNames.indexOf(s.categories[0]) + 2) % colors.length]
    : sourceColor(s.collection);
}
function sourceTitle(s) {
  return s.collection.key === 'assets' ? s.categories.join('、') + ' / ' + s.title : s.title;
}
function plotEdges() {
  const chart = $('flowChart'),
    svg = $('wires');
  if (!chart.isConnected || !chart.offsetWidth || !donors) return;
  const b = chart.getBoundingClientRect(),
    p = donors,
    nodes = [...chart.querySelectorAll('.origin')];
  svg.replaceChildren();
  svg.setAttribute('viewBox', '0 0 ' + b.width + ' ' + b.height);
  const ordered = axes.filter((k) => k !== activeAxis).concat(activeAxis);
  for (const k of ordered) {
    const from = nodes.find((n) => n.dataset.key === originKey(p[k])),
      to = $('route-' + k);
    if (!from || !to) continue;
    const a = from.getBoundingClientRect(),
      z = to.getBoundingClientRect();
    const x = a.right - b.left,
      y = a.top + a.height / 2 - b.top,
      x2 = z.left - b.left,
      y2 = z.top + z.height / 2 - b.top;
    const mid = (x + x2) / 2,
      line = document.createElementNS(svgNamespace, 'path');
    line.setAttribute(
      'd',
      'M' + x + ' ' + y + ' C' + mid + ' ' + y + ' ' + mid + ' ' + y2 + ' ' + x2 + ' ' + y2,
    );
    line.setAttribute('stroke', originColor(p[k]));
    line.setAttribute('fill', 'none');
    line.setAttribute('stroke-width', k === activeAxis || isFixed(p[k]) ? '3.5' : '1.5');
    line.setAttribute('opacity', k === activeAxis || isFixed(p[k]) ? '1' : '.45');
    svg.append(line);
  }
}
function drawLogic(p) {
  const holders = $('origins'),
    routes = $('routes');
  holders.replaceChildren();
  routes.replaceChildren();
  const unique = new Set(Object.values(choices).flat(2));
  const buckets = new Map();
  for (const source of unique) {
    const key = originKey(source);
    if (!buckets.has(key)) buckets.set(key, []);
    buckets.get(key).push(source);
  }
  for (const [key, records] of buckets) {
    const sample = records[0],
      c = sample.collection;
    const n = el('div', '', 'origin');
    n.dataset.key = key;
    n.style.setProperty('--node', originColor(sample));
    const landed = axes.filter((k) => originKey(p[k]) === key).length;
    n.append(
      el('strong', isFixed(sample) ? sample.title : c.key === 'assets' ? sample.categories.join('、') : c.name),
      el(
        'small',
        isFixed(sample) ? c.name + ' · 固定 ' + landed + ' 维' :
          (c.key === 'assets' ? '资产库 · ' : '') + records.length + ' 条入池 · ' + landed + ' 维选用',
      ),
    );
    holders.append(n);
  }
  for (const k of axes) {
    const b = el('button', '', 'route');
    b.id = 'route-' + k;
    b.style.setProperty('--node', originColor(p[k]));
    b.setAttribute('aria-pressed', k === activeAxis);
    b.classList.toggle('fixed', isFixed(p[k]));
    const state = isFixed(p[k]) ? '已固定' : choices[k].length + ' 个候选';
    b.append(el('strong', portraitDimensions[k]), el('small', state));
    b.onclick = () => {
      activeAxis = k;
      drawLogic(p);
      $('route-' + k).focus({ preventScroll: true });
    };
    routes.append(b);
  }
  const k = activeAxis,
    winner = p[k],
    groups = choices[k],
    original = winner.parts[k];
  const d = $('trace');
  d.replaceChildren();
  d.append(
    el('div', portraitDimensions[k] + (isFixed(winner) ? ' · 已固定' : '原词'), 'trace-label'),
    el('h3', winner.title),
    el('small', winner.collection.name + (winner.categories ? ' / ' + winner.categories.join('、') : '')),
    el('p', original),
  );
  const inspect = el('details'),
    owners = groups.reduce((n, g) => n + g.length, 0);
  inspect.append(el('summary', '查看抽取范围 · ' + owners + ' 条来源，去重后 ' + groups.length + ' 个片段'));
  inspect.addEventListener('toggle', () => {
    if (!inspect.open || inspect.querySelector('ul')) return;
    const ul = el('ul');
    for (const g of groups) {
      const li = el('li');
      if (g.includes(winner)) li.append(el('strong', '已选 · '));
      li.append(document.createTextNode(g.map(sourceTitle).join(' / ')), el('small', g[0].parts[k]));
      const owner = g[0];
      const use = el('button','使用此原词','text');
      use.disabled = k === 'outfit' && g.includes(winner);
      use.onclick = () => {
        const sourceId = Object.keys(localAliases).find(id => localAliases[id] === owner.id) ?? owner.id;
        if (k === 'outfit') return swapOutfit(sourceId);
        axisOwners.set(k, sourceId);
        roll();
      };
      li.append(use);
      ul.append(li);
    }
    inspect.append(ul);
  });
  if (!isFixed(winner)) {
    d.append(inspect);
    if (axisOwners.has(k)) {
      const unlock = el('button','恢复随机抽取','text');
      unlock.onclick = () => { axisOwners.delete(k); roll(); };
      d.append(unlock);
    }
  }
  requestAnimationFrame(plotEdges);
}
new ResizeObserver(plotEdges).observe($('flowChart'));

function rebuild(focusId) {
  drawCollections(focusId);
  roll();
}
function drawAxisPicker(pool, lookup, orderedAxes) {
  const box = $('axis-picker');
  box.replaceChildren();
  for (const [axis, name] of Object.entries(portraitDimensions)) {
    const count = pool.get(axis) || 0;
    const label = el('label'), check = el('input');
    check.type = 'checkbox'; check.checked = orderedAxes.includes(axis);
    const owner = lookup.get(axisOwners.get(axis));
    check.disabled = !count;
    check.setAttribute('aria-label',name);
    check.onchange = () => {
      selectedAxes ??= new Set(orderedAxes);
      if (check.checked) selectedAxes.add(axis);
      else { selectedAxes.delete(axis); axisOwners.delete(axis); }
      roll();
      document.getElementById(check.id)?.focus({preventScroll:true});
    };
    check.id = 'pick-axis-' + axis;
    label.append(check,document.createTextNode(name),el('small',owner ? owner.title : String(count)));
    label.title = owner ? owner.title : count + ' 条来源';
    box.append(label);
  }
  $('axis-count').textContent = '已选 ' + orderedAxes.length + ' / ' + Object.keys(portraitDimensions).length;
  $('clear-axes').disabled = !orderedAxes.length;
}
$('clear-axes').onclick = () => { selectedAxes = new Set(); axisOwners.clear(); roll(); };
async function projectLocalSources(rawItems) {
  const originals = new Map(rawItems.map(item => [item.id, item]));
  const {items} = await api('/api/mix/local-catalog', {profile: 'portrait', items: rawItems});
  return items.map(item => ({...item, raw: originals.get(item.id)}));
}
$('file').onchange = async (e) => {
  const f = e.target.files[0];
  if (!f) return;
  try {
    const data = JSON.parse(await f.text());
    if (!Array.isArray(data.items) || typeof data.name !== 'string' || !data.name.trim())
      throw Error('文件需包含词库名称 name 和条目列表 items。');
    const key = 'local' + ++imports;
    const rawItems = data.items.map((row, index) => ({
      ...row, id: 'local:' + crypto.randomUUID(), title: String(row?.title || '条目 ' + (index + 1)),
    }));
    const items = await projectLocalSources(rawItems);
    const skipped = data.items.length - items.length;
    if (!items.length) throw Error('此文件没有可用于独立文生图的人像十维原词。');
    collections.push({
      key,
      name: data.name.trim(),
      note: '本地词库 · ' + items.length + ' 条可用' + (skipped ? '，已跳过 ' + skipped + ' 条' : ''),
      items,
      rawItems,
      enabled: true,
      excluded: new Set(),
    });
    $('importStatus').textContent =
      '已启用「' +
      data.name +
      '」，纳入 ' +
      items.length +
      ' 条' +
      (skipped ? '，跳过 ' + skipped + ' 条' : '') +
      '。';
    rebuild();
  } catch (err) {
    $('importStatus').textContent = err instanceof SyntaxError ? '无法读取，请检查 JSON 格式。' : err.message;
  } finally {
    e.target.value = '';
  }
};
$('reroll').onclick = () => roll();
for (const [id, mode] of [
  ['logicTab', 'logic'],
  ['textTab', 'text'],
])
  $(id).onclick = () => {
    view = mode;
    $('previewScroll').scrollTop = 0;
    draw();
  };
async function checkSavedPlan(plan, id) {
  // The original intake receipt is stable even after a job consumes its queue item.
  const group = await api('/api/mix/groups?id=' + encodeURIComponent(id));
  const current = group.items.find(item => item.versionId === plan.versionId);
  if (!current || !Object.hasOwn(current, 'currentPromptId')) throw Error('未能核对当前待拍状态');
  plan.savedPromptId = current.currentPromptId;
  if (plan.savedPromptId) {
    plan.archived = '';
    plan.message = plan.receipt.created ? '已加入待拍。' : '这份提示词已在待拍中。';
  } else {
    plan.archived = current.status === 'completed' ? '已生成' : '已移出待拍';
    plan.message = plan.archived + '，本次未重复收录。';
  }
}

async function savePlan() {
  const plan = currentPlan,
    id = groupId;
  if (!plan || saving.has(plan.versionId)) return;
  saving.add(plan.versionId);
  draw();
  try {
    if (!plan.receipt) {
      const { versionId, lineageToken, title, prompt } = plan;
      const receipt = await api('/api/portrait-remix/intake', {
        sourceKind: 'unified',
        groupId: id,
        items: [{ versionId, lineageToken, title, prompt }],
      });
      plan.receipt = receipt.items.find(item => item.versionId === versionId);
      if (!plan.receipt) throw Error('该组合已停止使用，请换一个。');
    }
    await checkSavedPlan(plan, id);
  } catch (e) {
    plan.savedPromptId = null;
    plan.message = plan.receipt ? '已收录，暂未查到待拍状态。可点击重查。' : e.message;
  } finally {
    saving.delete(plan.versionId);
    draw();
  }
}
$('save').onclick = savePlan;
window.addEventListener('focus', () => {
  if (currentPlan?.receipt && !swapping) savePlan();
});
// Only this request pins random donors. A full reroll still uses the user's own selections.
function useLook(look) {
  currentPlan = look.plan;
  groupId = look.group;
  donors.outfit = look.source;
  if (look.owner) axisOwners.set('outfit', look.owner);
  else axisOwners.delete('outfit');
  const {pool, lookup} = previewInput;
  drawAxisPicker(pool, lookup, axes);
  for (const b of $('collections').querySelectorAll('button[data-axis="outfit"]'))
    b.setAttribute('aria-pressed', String(b.dataset.source === look.owner));
  activeAxis = 'outfit';
  draw();
  const detail = view === 'logic' ? $('trace') : $('full').querySelector('mark');
  detail?.scrollIntoView({block:'nearest'});
}

async function swapOutfit(owner) {
  const plan = currentPlan;
  if (!plan || swapping || saving.has(plan.versionId) || !choices.outfit) return;
  const outfit = plan.dimensions.find(d => d.key === 'outfit');
  if (owner && (localAliases[owner] || owner) === outfit.recordId) {
    useLook({plan, group:groupId, source:donors.outfit, owner});
    return;
  }
  const fixed = plan.dimensions.filter(d => d.key !== 'outfit');
  const owners = Object.fromEntries(fixed.map(d => [d.key, d.recordId]));
  if (owner) owners.outfit = owner;
  const controller = new AbortController();
  request = controller;
  swapping = true;
  draw();
  try {
    const data = await api('/api/mix/preview', {...previewInput.input, owners, excludeOutfit:outfit.fragmentId,
      fixedRevision:plan.fixedRevision}, controller.signal);
    if (request !== controller || currentPlan !== plan) return;
    const next = data.plans[0];
    const garment = next.dimensions.find(d => d.key === 'outfit');
    const source = choices.outfit.flat().find(r => r.id === garment?.recordId);
    if (!source || garment.fragmentId === outfit.fragmentId || garment.text !== source.parts.outfit ||
        next.dimensions.length !== plan.dimensions.length || fixed.some(before => {
          const after = next.dimensions.find(d => d.key === before.key);
          return after?.recordId !== before.recordId || after.text !== before.text || after.sourceHash !== before.sourceHash;
        })) throw Error('来源有变化，已保留当前预览。请刷新来源。');
    previousLook = {plan, group:groupId, source:donors.outfit, owner:axisOwners.get('outfit')};
    next.message = fixed.length ? '已换服装，其余 ' + fixed.length + ' 维不变' : '已换服装';
    swapping = false;
    useLook({plan:next, group:data.groupId, source, owner});
  } catch (e) {
    if (request !== controller || controller.signal.aborted || currentPlan !== plan) return;
    swapping = false;
    plan.message = e.message;
    draw();
  }
}
$('swap-outfit').onclick = () => swapOutfit();
$('undo-outfit').onclick = () => {
  if (!previousLook || swapping) return;
  const look = previousLook;
  previousLook = null;
  useLook(look);
  if (look.plan.receipt) savePlan();
};
function toggleSources(open) {
  document.body.classList.toggle('choosing-sources', open);
  $('sourceToggle').textContent = open ? '返回预览' : '选择来源';
  $('sourceToggle').setAttribute('aria-expanded', String(open));
}
$('sourceToggle').onclick = () => toggleSources(!document.body.classList.contains('choosing-sources'));
matchMedia('(max-width: 740px)').addEventListener('change', () => toggleSources(false));
$('reload').onclick = loadCatalog;
loadCatalog();
